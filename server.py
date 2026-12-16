#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "mcp>=2,<3",
#     "soco>=0.30",
# ]
# ///
"""Sonos Open Source MCP — an MCP server wrapping SoCo (Python Sonos Controller).

Everything goes over the local network (UPnP), so there is no Sonos account,
API key or cloud involved. The machine running this server must be on the same
network as the speakers.

Run over stdio (for a local MCP client):
    uv run --script server.py

Run over HTTP (so other machines on the LAN can connect):
    uv run --script server.py --http [--host 0.0.0.0] [--port 8765]
"""

from __future__ import annotations

import argparse
import functools
import os
import threading
import time
from typing import Any, Literal

import soco
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from soco import SoCo
from soco.alarms import get_alarms

mcp = MCPServer(
    "Sonos Open Source MCP",
    instructions=(
        "Controls Sonos speakers on the local network through SoCo. Call "
        "list_speakers first to learn the room names; every other tool takes a "
        "room name (case-insensitive, unique partial names work). Playback "
        "commands sent to a grouped speaker apply to its whole group."
    ),
)

READ = ToolAnnotations(readOnlyHint=True)


def tool(**options: Any):
    """Register an MCP tool whose errors reach the client with their message.

    The MCP library hides the text of unexpected exceptions; Sonos errors
    ("no speaker matches...", UPnP error codes) are exactly what the caller
    needs to see, so re-raise them as ToolError.
    """

    def decorate(fn):
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any):
            try:
                return fn(*args, **kwargs)
            except ToolError:
                raise
            except Exception as exc:
                raise ToolError(f"{type(exc).__name__}: {exc}") from exc

        return mcp.tool(**options)(wrapper)

    return decorate

# --------------------------------------------------------------------------- #
# Discovery
# --------------------------------------------------------------------------- #

_CACHE_SECONDS = 60
_cache: dict[str, Any] = {"at": 0.0, "zones": []}
_lock = threading.Lock()


def _discover() -> list[SoCo]:
    """Find speakers by SSDP, or from SONOS_SPEAKER_IPS (comma-separated)."""
    ips = [ip.strip() for ip in os.environ.get("SONOS_SPEAKER_IPS", "").split(",") if ip.strip()]
    if ips:
        zones: set[SoCo] = set()
        for ip in ips:
            try:
                zones |= set(SoCo(ip).visible_zones)
            except Exception:
                continue
        return list(zones)
    return list(soco.discover(timeout=5) or [])


def _zones(refresh: bool = False) -> list[SoCo]:
    with _lock:
        stale = time.time() - _cache["at"] > _CACHE_SECONDS
        if refresh or stale or not _cache["zones"]:
            _cache["zones"] = sorted(_discover(), key=lambda z: z.player_name.lower())
            _cache["at"] = time.time()
        zones = _cache["zones"]
    if not zones:
        raise RuntimeError(
            "No Sonos speakers found. This server must be on the same network as "
            "the speakers; if multicast discovery is blocked, set SONOS_SPEAKER_IPS."
        )
    return zones


def _norm(text: str) -> str:
    """Lower-case and straighten curly apostrophes ("Nora\u2019s Room" == "nora's room")."""
    return text.strip().lower().replace("\u2019", "'").replace("\u2018", "'")


def _find(name: str) -> SoCo:
    """Look a speaker up by room name: exact first, then unique partial match."""
    for attempt in (False, True):
        zones = _zones(refresh=attempt)
        wanted = _norm(name)
        exact = [z for z in zones if _norm(z.player_name) == wanted]
        if exact:
            return exact[0]
        partial = [z for z in zones if wanted in _norm(z.player_name)]
        if len(partial) == 1:
            return partial[0]
        if len(partial) > 1:
            break
    names = ", ".join(z.player_name for z in zones)
    raise ValueError(f"No single speaker matches {name!r}. Speakers: {names}")


def _coord(speaker: str) -> SoCo:
    """The group coordinator for a speaker (transport commands must go there)."""
    sp = _find(speaker)
    return sp.group.coordinator if sp.group and sp.group.coordinator else sp


def _any() -> SoCo:
    return _zones()[0]


def _group_names(sp: SoCo) -> list[str]:
    if not sp.group:
        return [sp.player_name]
    return sorted(m.player_name for m in sp.group.members if m.is_visible)


def _item(item: Any) -> dict[str, Any]:
    """A music item (queue entry, favorite, library result) as plain data."""
    out: dict[str, Any] = {"title": getattr(item, "title", None)}
    for attr in ("creator", "album", "description"):
        value = getattr(item, attr, None)
        if value:
            out["artist" if attr == "creator" else attr] = value
    return out


def _now_playing(sp: SoCo) -> dict[str, Any]:
    coord = sp.group.coordinator if sp.group and sp.group.coordinator else sp
    track = coord.get_current_track_info()
    state = coord.get_current_transport_info().get("current_transport_state")
    out: dict[str, Any] = {
        "state": state,
        "title": track.get("title") or None,
        "artist": track.get("artist") or None,
        "album": track.get("album") or None,
        "position": track.get("position"),
        "duration": track.get("duration"),
        "queue_position": track.get("playlist_position"),
        "uri": track.get("uri") or None,
    }
    if coord.is_playing_tv:
        out["source"] = "tv"
    elif coord.is_playing_line_in:
        out["source"] = "line-in"
    elif coord.is_playing_radio:
        out["source"] = "radio"
        channel = coord.get_current_media_info().get("channel")
        if channel:
            out["station"] = channel
    else:
        out["source"] = "queue"
    return out


# --------------------------------------------------------------------------- #
# Speakers and status
# --------------------------------------------------------------------------- #


@tool(annotations=READ)
def list_speakers(refresh: bool = False) -> list[dict[str, Any]]:
    """List every Sonos room with its group, volume and what it is playing.

    Set refresh=true to re-scan the network (speakers are otherwise cached for a minute).
    """
    out = []
    for z in _zones(refresh=refresh):
        entry: dict[str, Any] = {"name": z.player_name, "ip": z.ip_address}
        try:
            coord = z.group.coordinator if z.group else z
            entry.update(
                volume=z.volume,
                muted=z.mute,
                group=_group_names(z),
                coordinator=coord.player_name,
                state=coord.get_current_transport_info().get("current_transport_state"),
            )
            title = coord.get_current_track_info().get("title")
            if title:
                entry["title"] = title
        except Exception as exc:  # one unreachable speaker shouldn't sink the list
            entry["error"] = str(exc)
        out.append(entry)
    return out


@tool(annotations=READ)
def speaker_info(speaker: str) -> dict[str, Any]:
    """Hardware and sound details for one speaker: model, software, EQ, battery, sleep timer."""
    sp = _find(speaker)
    info = sp.get_speaker_info()
    out: dict[str, Any] = {
        "name": sp.player_name,
        "ip": sp.ip_address,
        "model": info.get("model_name"),
        "model_number": info.get("model_number"),
        "software_version": info.get("software_version"),
        "mac_address": info.get("mac_address"),
        "serial_number": info.get("serial_number"),
        "group": _group_names(sp),
        "is_coordinator": sp.is_coordinator,
        "volume": sp.volume,
        "muted": sp.mute,
        "bass": sp.bass,
        "treble": sp.treble,
        "loudness": sp.loudness,
        "status_light": sp.status_light,
    }
    for key, getter in (
        ("night_mode", lambda: sp.night_mode),
        ("speech_enhancement", lambda: sp.dialog_mode),
        ("sleep_timer_seconds", sp.get_sleep_timer),
        ("battery", sp.get_battery_info),
    ):
        try:
            value = getter()
            if value is not None:
                out[key] = value
        except Exception:
            pass  # not supported on this model
    return out


@tool(annotations=READ)
def now_playing(speaker: str) -> dict[str, Any]:
    """What a speaker (or its group) is playing: track, position, source, shuffle/repeat."""
    sp = _find(speaker)
    coord = _coord(speaker)
    out = _now_playing(sp)
    out.update(
        speaker=sp.player_name,
        group=_group_names(sp),
        volume=sp.volume,
        shuffle=coord.shuffle,
        repeat={False: "off", True: "all", "ONE": "one"}.get(coord.repeat, "off"),
        crossfade=coord.cross_fade,
    )
    return out


# --------------------------------------------------------------------------- #
# Playback
# --------------------------------------------------------------------------- #


@tool()
def playback(
    speaker: str, action: Literal["play", "pause", "stop", "next", "previous"]
) -> dict[str, Any]:
    """Play, pause, stop, or skip to the next/previous track on a speaker's group."""
    coord = _coord(speaker)
    getattr(coord, action)()
    time.sleep(0.5)
    return _now_playing(coord)


@tool()
def seek(speaker: str, position: str) -> dict[str, Any]:
    """Jump to a position in the current track, given as H:MM:SS (e.g. 0:01:30)."""
    coord = _coord(speaker)
    parts = position.split(":")
    if len(parts) == 2:
        position = "0:" + position
    coord.seek(position)
    return _now_playing(coord)


@tool()
def set_play_mode(
    speaker: str,
    shuffle: bool | None = None,
    repeat: Literal["off", "all", "one"] | None = None,
    crossfade: bool | None = None,
) -> dict[str, Any]:
    """Change shuffle, repeat and/or crossfade. Leave a setting out to keep it as it is."""
    coord = _coord(speaker)
    if shuffle is not None:
        coord.shuffle = shuffle
    if repeat is not None:
        coord.repeat = {"off": False, "all": True, "one": "ONE"}[repeat]
    if crossfade is not None:
        coord.cross_fade = crossfade
    return {
        "shuffle": coord.shuffle,
        "repeat": {False: "off", True: "all", "ONE": "one"}.get(coord.repeat, "off"),
        "crossfade": coord.cross_fade,
    }


@tool()
def play_uri(speaker: str, uri: str, title: str = "") -> dict[str, Any]:
    """Play an audio URL (an MP3/AAC file or internet radio stream) on a speaker's group.

    Set title to label a radio stream in the Sonos app.
    """
    coord = _coord(speaker)
    is_stream = uri.startswith(("http://", "https://")) and bool(title)
    coord.play_uri(uri, title=title, force_radio=is_stream)
    time.sleep(1)
    return _now_playing(coord)


@tool()
def switch_source(
    speaker: str, source: Literal["tv", "line-in"], line_in_speaker: str | None = None
) -> dict[str, Any]:
    """Switch a speaker to its TV input, or to line-in.

    For line-in, line_in_speaker names the speaker whose line-in jack to use
    (defaults to the speaker itself).
    """
    coord = _coord(speaker)
    if source == "tv":
        coord.switch_to_tv()
    else:
        coord.switch_to_line_in(source=_find(line_in_speaker) if line_in_speaker else None)
        coord.play()
    time.sleep(0.5)
    return _now_playing(coord)


# --------------------------------------------------------------------------- #
# Volume and sound
# --------------------------------------------------------------------------- #


def _volumes(sp: SoCo) -> dict[str, Any]:
    members = [m for m in sp.group.members if m.is_visible] if sp.group else [sp]
    return {m.player_name: {"volume": m.volume, "muted": m.mute} for m in members}


@tool()
def set_volume(speaker: str, volume: int, whole_group: bool = False) -> dict[str, Any]:
    """Set volume (0-100) for one speaker, or for its whole group (keeps the balance between rooms)."""
    if not 0 <= volume <= 100:
        raise ValueError("volume must be between 0 and 100")
    sp = _find(speaker)
    if whole_group and sp.group:
        sp.group.volume = volume
    else:
        sp.volume = volume
    return _volumes(sp)


@tool()
def adjust_volume(speaker: str, delta: int, whole_group: bool = False) -> dict[str, Any]:
    """Turn volume up or down by delta (e.g. +5 or -10) for one speaker or its whole group."""
    sp = _find(speaker)
    if whole_group and sp.group:
        sp.group.set_relative_volume(delta)
    else:
        sp.set_relative_volume(delta)
    return _volumes(sp)


@tool()
def set_mute(speaker: str, muted: bool, whole_group: bool = False) -> dict[str, Any]:
    """Mute or unmute one speaker, or its whole group."""
    sp = _find(speaker)
    if whole_group and sp.group:
        sp.group.mute = muted
    else:
        sp.mute = muted
    return _volumes(sp)


@tool()
def set_sound(
    speaker: str,
    bass: int | None = None,
    treble: int | None = None,
    loudness: bool | None = None,
    night_mode: bool | None = None,
    speech_enhancement: bool | None = None,
) -> dict[str, Any]:
    """Adjust a speaker's EQ: bass and treble (-10 to 10), loudness, and on
    soundbars night mode and speech enhancement. Leave a setting out to keep it."""
    sp = _find(speaker)
    if bass is not None:
        sp.bass = bass
    if treble is not None:
        sp.treble = treble
    if loudness is not None:
        sp.loudness = loudness
    if night_mode is not None:
        sp.night_mode = night_mode
    if speech_enhancement is not None:
        sp.dialog_mode = speech_enhancement
    out: dict[str, Any] = {"bass": sp.bass, "treble": sp.treble, "loudness": sp.loudness}
    try:
        out["night_mode"] = sp.night_mode
        out["speech_enhancement"] = sp.dialog_mode
    except Exception:
        pass
    return out


# --------------------------------------------------------------------------- #
# Grouping
# --------------------------------------------------------------------------- #


def _groups() -> list[dict[str, Any]]:
    seen, out = set(), []
    for z in _zones(refresh=True):
        coord = z.group.coordinator if z.group else z
        if coord.uid in seen:
            continue
        seen.add(coord.uid)
        out.append({"coordinator": coord.player_name, "members": _group_names(coord)})
    return out


@tool()
def group_speakers(coordinator: str, members: list[str]) -> list[dict[str, Any]]:
    """Add speakers to another speaker's group, so they play what it is playing."""
    lead = _coord(coordinator)
    for name in members:
        sp = _find(name)
        if sp.uid != lead.uid:
            sp.join(lead)
    time.sleep(1)
    return _groups()


@tool()
def ungroup_speaker(speaker: str) -> list[dict[str, Any]]:
    """Remove a speaker from its group so it stands alone."""
    _find(speaker).unjoin()
    time.sleep(1)
    return _groups()


@tool()
def group_all(speaker: str) -> list[dict[str, Any]]:
    """Party mode: group every speaker in the house with this one."""
    _coord(speaker).partymode()
    time.sleep(1)
    return _groups()


# --------------------------------------------------------------------------- #
# Queue
# --------------------------------------------------------------------------- #


@tool(annotations=READ)
def get_queue(speaker: str, start: int = 1, limit: int = 50) -> dict[str, Any]:
    """List the tracks in a speaker's queue. Positions are numbered from 1."""
    coord = _coord(speaker)
    items = coord.get_queue(start=max(start, 1) - 1, max_items=limit)
    return {
        "total": coord.queue_size,
        "tracks": [{"position": start + i, **_item(it)} for i, it in enumerate(items)],
    }


@tool()
def play_from_queue(speaker: str, position: int) -> dict[str, Any]:
    """Start playing the queue from a given position (numbered from 1)."""
    coord = _coord(speaker)
    coord.play_from_queue(position - 1)
    time.sleep(0.5)
    return _now_playing(coord)


@tool()
def remove_from_queue(speaker: str, position: int) -> dict[str, Any]:
    """Remove one track from the queue by position (numbered from 1)."""
    coord = _coord(speaker)
    coord.remove_from_queue(position - 1)
    return {"total": coord.queue_size}


@tool()
def clear_queue(speaker: str) -> dict[str, Any]:
    """Empty a speaker's queue."""
    coord = _coord(speaker)
    coord.clear_queue()
    return {"total": coord.queue_size}


# --------------------------------------------------------------------------- #
# Favorites, playlists and the local music library
# --------------------------------------------------------------------------- #

_STREAM_PREFIXES = (
    "x-sonosapi-stream:",
    "x-sonosapi-radio:",
    "x-sonosapi-hls:",
    "x-rincon-mp3radio:",
    "hls-radio:",
    "aac:",
)


def _match(items: list[Any], name: str, kind: str) -> Any:
    wanted = _norm(name)
    exact = [i for i in items if _norm(i.title or "") == wanted]
    if exact:
        return exact[0]
    partial = [i for i in items if wanted in _norm(i.title or "")]
    if len(partial) == 1:
        return partial[0]
    titles = ", ".join(i.title or "?" for i in (partial or items))
    raise ValueError(f"No single {kind} matches {name!r}. Choices: {titles}")


def _enqueue_and_play(coord: SoCo, item: Any, replace_queue: bool) -> dict[str, Any]:
    if replace_queue:
        coord.clear_queue()
    first = coord.add_to_queue(item)
    coord.play_from_queue(max(int(first) - 1, 0))
    time.sleep(1)
    return _now_playing(coord)


@tool(annotations=READ)
def list_favorites() -> list[dict[str, Any]]:
    """List the Sonos Favorites saved in the Sonos app."""
    favs = _any().music_library.get_sonos_favorites(complete_result=True)
    return [_item(f) for f in favs]


@tool()
def play_favorite(speaker: str, name: str, replace_queue: bool = True) -> dict[str, Any]:
    """Play a Sonos Favorite by name on a speaker's group.

    Stations start directly; albums and playlists are loaded into the queue
    (replacing it unless replace_queue is false).
    """
    coord = _coord(speaker)
    favs = list(coord.music_library.get_sonos_favorites(complete_result=True))
    fav = _match(favs, name, "favorite")
    target = getattr(fav, "reference", None) or fav
    uri = target.get_uri()
    meta = getattr(fav, "resource_meta_data", "") or ""
    if uri.startswith(_STREAM_PREFIXES):
        coord.avTransport.SetAVTransportURI(
            [("InstanceID", 0), ("CurrentURI", uri), ("CurrentURIMetaData", meta)]
        )
        coord.play()
    else:
        if replace_queue:
            coord.clear_queue()
        response = coord.avTransport.AddURIToQueue(
            [
                ("InstanceID", 0),
                ("EnqueuedURI", uri),
                ("EnqueuedURIMetaData", meta),
                ("DesiredFirstTrackNumberEnqueued", 0),
                ("EnqueueAsNext", 0),
            ]
        )
        coord.play_from_queue(max(int(response["FirstTrackNumberEnqueued"]) - 1, 0))
    time.sleep(1)
    return _now_playing(coord)


@tool(annotations=READ)
def list_sonos_playlists() -> list[dict[str, Any]]:
    """List the Sonos Playlists saved in the Sonos app."""
    return [_item(p) for p in _any().get_sonos_playlists(complete_result=True)]


@tool()
def play_sonos_playlist(speaker: str, name: str, replace_queue: bool = True) -> dict[str, Any]:
    """Play a Sonos Playlist by name on a speaker's group."""
    coord = _coord(speaker)
    playlist = _match(list(coord.get_sonos_playlists(complete_result=True)), name, "playlist")
    return _enqueue_and_play(coord, playlist, replace_queue)



def _playlist(sp: SoCo, name: str, wait: bool = False) -> Any:
    """Find a Sonos Playlist by name. With wait, allow a few seconds for a
    playlist just created on another speaker to show up on this one."""
    for _ in range(10 if wait else 1):
        try:
            return _match(list(sp.get_sonos_playlists(complete_result=True)), name, "playlist")
        except ValueError:
            if not wait:
                raise
            time.sleep(0.5)
    return _match(list(sp.get_sonos_playlists(complete_result=True)), name, "playlist")


def _playlist_tracks(sp: SoCo, playlist: Any) -> list[Any]:
    return list(sp.music_library.browse(ml_item=playlist, max_items=1000))


def _playlist_view(sp: SoCo, playlist: Any) -> dict[str, Any]:
    tracks = _playlist_tracks(sp, playlist)
    return {
        "playlist": playlist.title,
        "total": len(tracks),
        "tracks": [{"position": i + 1, **_item(t)} for i, t in enumerate(tracks)],
    }


@tool(annotations=READ)
def get_sonos_playlist(name: str) -> dict[str, Any]:
    """List the tracks in a Sonos Playlist. Positions are numbered from 1."""
    sp = _any()
    return _playlist_view(sp, _playlist(sp, name))


@tool()
def create_sonos_playlist(name: str, from_queue_of: str | None = None) -> dict[str, Any]:
    """Create a new Sonos Playlist.

    It starts empty, or set from_queue_of to a speaker to save that speaker's
    current queue as the playlist.
    """
    # All playlist edits go through one speaker so each call sees the last one's result.
    sp = _any()
    existing = [p.title for p in sp.get_sonos_playlists(complete_result=True)]
    if any(_norm(t) == _norm(name) for t in existing):
        raise ValueError(f"A Sonos Playlist named {name!r} already exists")
    if from_queue_of:
        _coord(from_queue_of).create_sonos_playlist_from_queue(name)
    else:
        sp.create_sonos_playlist(name)
    return _playlist_view(sp, _playlist(sp, name, wait=True))


@tool()
def add_to_sonos_playlist(
    playlist: str, speaker: str, queue_positions: list[int] | None = None
) -> dict[str, Any]:
    """Add tracks from a speaker's queue to the end of a Sonos Playlist.

    With no queue_positions, adds the track that speaker is playing now.
    Otherwise adds the given queue positions (numbered from 1, see get_queue).
    Radio stations, TV and line-in cannot be added.
    """
    coord = _coord(speaker)
    home = _any()
    target = _playlist(home, playlist)
    if queue_positions is None:
        if coord.is_playing_radio or coord.is_playing_tv or coord.is_playing_line_in:
            raise ValueError("That speaker is not playing a track from its queue")
        current = int(coord.get_current_track_info().get("playlist_position") or 0)
        if current < 1:
            raise ValueError("That speaker has no current track")
        queue_positions = [current]
    size = coord.queue_size
    for pos in queue_positions:
        if not 1 <= pos <= size:
            raise ValueError(f"Queue position {pos} is out of range (queue has {size} tracks)")
    for pos in queue_positions:
        item = coord.get_queue(start=pos - 1, max_items=1)[0]
        home.add_item_to_sonos_playlist(item, target)
    return _playlist_view(home, target)


@tool()
def remove_from_sonos_playlist(playlist: str, positions: list[int]) -> dict[str, Any]:
    """Remove tracks from a Sonos Playlist by position (numbered from 1, see get_sonos_playlist)."""
    sp = _any()
    target = _playlist(sp, playlist)
    total = len(_playlist_tracks(sp, target))
    for pos in positions:
        if not 1 <= pos <= total:
            raise ValueError(f"Position {pos} is out of range (playlist has {total} tracks)")
    for pos in sorted(set(positions), reverse=True):  # highest first so positions stay valid
        sp.remove_from_sonos_playlist(target, pos - 1)
    return _playlist_view(sp, target)


@tool()
def move_in_sonos_playlist(playlist: str, from_position: int, to_position: int) -> dict[str, Any]:
    """Move one track to a new position within a Sonos Playlist (positions numbered from 1)."""
    sp = _any()
    target = _playlist(sp, playlist)
    total = len(_playlist_tracks(sp, target))
    for pos in (from_position, to_position):
        if not 1 <= pos <= total:
            raise ValueError(f"Position {pos} is out of range (playlist has {total} tracks)")
    sp.move_in_sonos_playlist(target, from_position - 1, to_position - 1)
    return _playlist_view(sp, target)


@tool()
def clear_sonos_playlist(name: str) -> dict[str, Any]:
    """Remove every track from a Sonos Playlist, keeping the empty playlist."""
    sp = _any()
    target = _playlist(sp, name)
    sp.clear_sonos_playlist(target)
    return _playlist_view(sp, target)


@tool(annotations=ToolAnnotations(destructiveHint=True))
def delete_sonos_playlist(name: str) -> dict[str, Any]:
    """Permanently delete a Sonos Playlist. The name must match exactly. This cannot be undone."""
    sp = _any()
    matches = [p for p in sp.get_sonos_playlists(complete_result=True) if _norm(p.title) == _norm(name)]
    if len(matches) != 1:
        raise ValueError(f"No Sonos Playlist is named exactly {name!r}")
    sp.remove_sonos_playlist(matches[0])
    return {"deleted": matches[0].title}


LibraryKind = Literal["artists", "albums", "tracks", "genres", "composers", "playlists"]


@tool(annotations=READ)
def search_library(kind: LibraryKind, term: str = "", limit: int = 25) -> list[dict[str, Any]]:
    """Search the local music library shared with Sonos (a NAS or computer share).

    This does not search streaming services. Leave term empty to browse.
    """
    results = _any().music_library.get_music_library_information(
        kind, search_term=term or None, max_items=limit
    )
    return [_item(r) for r in results]


@tool()
def play_library_item(
    speaker: str, kind: LibraryKind, name: str, replace_queue: bool = True
) -> dict[str, Any]:
    """Play an artist, album, track, genre, composer or playlist from the local music library."""
    coord = _coord(speaker)
    results = coord.music_library.get_music_library_information(
        kind, search_term=name, max_items=50
    )
    return _enqueue_and_play(coord, _match(list(results), name, kind), replace_queue)


# --------------------------------------------------------------------------- #
# Timers, alarms and the status light
# --------------------------------------------------------------------------- #


@tool()
def set_sleep_timer(speaker: str, minutes: int) -> dict[str, Any]:
    """Stop playback on a speaker's group after some minutes. Use 0 to cancel the timer."""
    coord = _coord(speaker)
    coord.set_sleep_timer(minutes * 60 if minutes > 0 else None)
    return {"sleep_timer_seconds": coord.get_sleep_timer()}


@tool(annotations=READ)
def list_alarms() -> list[dict[str, Any]]:
    """List the alarms set up in the Sonos app."""
    out = []
    for alarm in get_alarms(_any()):
        out.append(
            {
                "id": alarm.alarm_id,
                "speaker": alarm.zone.player_name,
                "time": alarm.start_time.strftime("%H:%M"),
                "recurrence": alarm.recurrence,
                "enabled": alarm.enabled,
                "volume": alarm.volume,
                "duration": str(alarm.duration) if alarm.duration else None,
            }
        )
    return sorted(out, key=lambda a: a["time"])


@tool()
def set_alarm_enabled(alarm_id: str, enabled: bool) -> dict[str, Any]:
    """Turn an existing alarm on or off (get the id from list_alarms)."""
    for alarm in get_alarms(_any()):
        if str(alarm.alarm_id) == str(alarm_id):
            alarm.enabled = enabled
            alarm.save()
            return {"id": alarm.alarm_id, "enabled": alarm.enabled}
    raise ValueError(f"No alarm with id {alarm_id}")


@tool()
def set_status_light(speaker: str, on: bool) -> dict[str, Any]:
    """Turn the small white status light on a speaker on or off."""
    sp = _find(speaker)
    sp.status_light = on
    return {"speaker": sp.player_name, "status_light": sp.status_light}


# --------------------------------------------------------------------------- #


def main() -> None:
    parser = argparse.ArgumentParser(description="Sonos Open Source MCP server")
    parser.add_argument("--http", action="store_true", help="serve over HTTP instead of stdio")
    parser.add_argument("--host", default="0.0.0.0", help="HTTP bind address (default: all interfaces)")
    parser.add_argument("--port", type=int, default=8765, help="HTTP port (default: 8765)")
    args = parser.parse_args()
    if args.http:
        mcp.run("streamable-http", host=args.host, port=args.port)
    else:
        mcp.run("stdio")


if __name__ == "__main__":
    main()
