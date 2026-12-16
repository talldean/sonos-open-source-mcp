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
import contextlib
import functools
import os
import sys
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Literal

import anyio
import soco
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from soco import SoCo
from soco.alarms import Alarm, Alarms, get_alarms, is_valid_recurrence
from soco.music_services import MusicService
from soco.plugins.sharelink import ShareLinkPlugin
from soco.snapshot import Snapshot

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
        async def wrapper(*args: Any, **kwargs: Any):
            # SoCo calls block, so run them off the event loop.
            try:
                return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs))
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
        ("balance", lambda: _balance_out(sp.balance)),
        ("buttons_enabled", lambda: sp.buttons_enabled),
        ("trueplay", lambda: sp.trueplay),
        ("fixed_volume", lambda: sp.fixed_volume if sp.supports_fixed_volume else None),
        ("microphone_enabled", lambda: sp.mic_enabled),
        ("home_theater", lambda: _home_theater(sp)),
    ):
        try:
            value = getter()
            if value is not None:
                out[key] = value
        except Exception:
            pass  # not supported on this model
    return out


def _balance_out(pair: tuple[int, int]) -> int:
    """SoCo's (left, right) volumes as one number: -100 full left, 0 centre, 100 full right."""
    left, right = pair
    return right - left


def _home_theater(sp: SoCo) -> dict[str, Any] | None:
    if not sp.is_soundbar:
        return None
    out: dict[str, Any] = {}
    for key, getter in (
        ("audio_input_format", lambda: sp.soundbar_audio_input_format),
        ("has_subwoofer", lambda: sp.has_subwoofer),
        ("sub_enabled", lambda: sp.sub_enabled),
        ("sub_gain", lambda: sp.sub_gain),
        ("has_surrounds", lambda: sp.has_satellites),
        ("surround_enabled", lambda: sp.surround_enabled),
        ("surround_level_tv", lambda: sp.surround_volume_tv),
        ("surround_level_music", lambda: sp.surround_volume_music),
        ("surround_music_full_volume", lambda: bool(sp.surround_full_volume_enabled)),
        ("audio_delay", lambda: sp.audio_delay),
        ("speech_enhancement_level", lambda: sp.speech_enhance_level),
    ):
        try:
            value = getter()
            if value is not None:
                out[key] = value
        except Exception:
            pass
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
    """Jump to a position in the current track, given as H:MM:SS or M:SS (e.g. 0:01:30 or 1:30)."""
    coord = _coord(speaker)
    try:
        parts = [int(p) for p in position.strip().split(":")]
    except ValueError:
        parts = []
    if not 1 <= len(parts) <= 3:
        raise ValueError("position must look like H:MM:SS or M:SS")
    hours, minutes, seconds = [0] * (3 - len(parts)) + parts
    coord.seek(f"{hours}:{minutes:02d}:{seconds:02d}")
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


@tool()
def ramp_volume(
    speaker: str, volume: int, ramp: Literal["slow", "alarm", "fast"] = "slow"
) -> dict[str, Any]:
    """Fade one speaker's volume to a new level (0-100) instead of jumping.

    slow: glides from the current level at about 1.25 steps a second.
    alarm: drops to silence, waits about 30 seconds, then rises.
    fast: drops to silence, then rises quickly.
    Returns at once; the speaker carries on the fade by itself.
    """
    if not 0 <= volume <= 100:
        raise ValueError("volume must be between 0 and 100")
    sp = _find(speaker)
    kind = {"slow": "SLEEP_TIMER_RAMP_TYPE", "alarm": "ALARM_RAMP_TYPE", "fast": "AUTOPLAY_RAMP_TYPE"}
    seconds = sp.ramp_to_volume(volume, ramp_type=kind[ramp])
    return {"speaker": sp.player_name, "target_volume": volume, "ramp_seconds": seconds}


@tool()
def set_home_theater(
    speaker: str,
    sub_enabled: bool | None = None,
    sub_gain: int | None = None,
    surround_enabled: bool | None = None,
    surround_level_tv: int | None = None,
    surround_level_music: int | None = None,
    surround_music_full_volume: bool | None = None,
    audio_delay: int | None = None,
    speech_enhancement_level: int | None = None,
) -> dict[str, Any]:
    """Adjust a soundbar's home theater setup. Leave a setting out to keep it.

    sub_gain and the surround levels run -15 to 15. surround_music_full_volume
    chooses full (true) or ambient (false) surrounds for music. audio_delay is
    the TV lip-sync delay, 0 to 5. speech_enhancement_level is 0 (off) to 4 and
    only exists on the newest soundbars.
    """
    sp = _find(speaker)
    if not sp.is_soundbar:
        raise ValueError(f"{sp.player_name} is not a soundbar")
    for name, value in (("sub_gain", sub_gain), ("surround_level_tv", surround_level_tv),
                        ("surround_level_music", surround_level_music)):
        if value is not None and not -15 <= value <= 15:
            raise ValueError(f"{name} must be between -15 and 15")
    if audio_delay is not None and not 0 <= audio_delay <= 5:
        raise ValueError("audio_delay must be between 0 and 5")
    if sub_enabled is not None:
        sp.sub_enabled = sub_enabled
    if sub_gain is not None:
        sp.sub_gain = sub_gain
    if surround_enabled is not None:
        sp.surround_enabled = surround_enabled
    if surround_level_tv is not None:
        sp.surround_volume_tv = surround_level_tv
    if surround_level_music is not None:
        sp.surround_volume_music = surround_level_music
    if surround_music_full_volume is not None:
        sp.surround_full_volume_enabled = surround_music_full_volume
    if audio_delay is not None:
        sp.audio_delay = audio_delay
    if speech_enhancement_level is not None:
        sp.speech_enhance_level = speech_enhancement_level
    return _home_theater(sp) or {}


# --------------------------------------------------------------------------- #
# Speaker setup
# --------------------------------------------------------------------------- #


@tool()
def set_speaker_options(
    speaker: str,
    balance: int | None = None,
    buttons_enabled: bool | None = None,
    trueplay: bool | None = None,
    fixed_volume: bool | None = None,
) -> dict[str, Any]:
    """Change a speaker's setup options. Leave a setting out to keep it.

    balance runs from -100 (all left) through 0 (centre) to 100 (all right)
    and matters for stereo pairs and amps. buttons_enabled locks or unlocks
    the touch controls. trueplay turns an existing Trueplay tuning on or off.
    fixed_volume applies only to Port and Connect.
    """
    sp = _find(speaker)
    if balance is not None:
        if not -100 <= balance <= 100:
            raise ValueError("balance must be between -100 and 100")
        sp.balance = (100 - max(balance, 0), 100 + min(balance, 0))
    if buttons_enabled is not None:
        sp.buttons_enabled = buttons_enabled
    if trueplay is not None:
        if sp.trueplay is None:
            raise ValueError(f"{sp.player_name} has no Trueplay tuning to switch on or off")
        sp.trueplay = trueplay
    if fixed_volume is not None:
        if not sp.supports_fixed_volume:
            raise ValueError(f"{sp.player_name} does not support fixed volume (only Port and Connect do)")
        sp.fixed_volume = fixed_volume
    out: dict[str, Any] = {"speaker": sp.player_name}
    for key, getter in (
        ("balance", lambda: _balance_out(sp.balance)),
        ("buttons_enabled", lambda: sp.buttons_enabled),
        ("trueplay", lambda: sp.trueplay),
        ("fixed_volume", lambda: sp.fixed_volume if sp.supports_fixed_volume else None),
    ):
        try:
            value = getter()
            if value is not None:
                out[key] = value
        except Exception:
            pass
    return out


@tool()
def rename_speaker(speaker: str, new_name: str) -> dict[str, Any]:
    """Rename a room. Every Sonos app and controller will show the new name."""
    sp = _find(speaker)
    old = sp.player_name
    new_name = new_name.strip()
    if not new_name:
        raise ValueError("new_name is empty")
    sp.player_name = new_name
    with _lock:
        _cache["at"] = 0.0  # force rediscovery so the new name is found
    return {"old_name": old, "new_name": new_name}


@tool()
def create_stereo_pair(left_speaker: str, right_speaker: str) -> list[dict[str, Any]]:
    """Bond two speakers of the same model into a stereo pair.

    The pair takes the left speaker's room name and the right speaker
    disappears from the room list until the pair is separated.
    """
    left, right = _find(left_speaker), _find(right_speaker)
    if left.uid == right.uid:
        raise ValueError("A stereo pair needs two different speakers")
    left.create_stereo_pair(right)
    time.sleep(2)
    return _groups()


@tool()
def separate_stereo_pair(speaker: str) -> list[dict[str, Any]]:
    """Split a stereo pair back into two separate rooms."""
    _find(speaker).separate_stereo_pair()
    time.sleep(2)
    return _groups()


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


def _next_slot(coord: SoCo) -> int:
    """Queue position (1-based) right after the current track, or 0 for the end."""
    try:
        current = int(coord.get_current_track_info().get("playlist_position") or 0)
    except (TypeError, ValueError):
        current = 0
    return current + 1 if 0 < current < coord.queue_size else 0


def _after_add(coord: SoCo, first: int, play_now: bool) -> dict[str, Any]:
    if play_now:
        coord.play_from_queue(max(int(first) - 1, 0))
        time.sleep(1)
    return {"added_at_position": int(first), "queue_total": coord.queue_size, **_now_playing(coord)}


@tool()
def add_share_link(
    speaker: str, link: str, play_next: bool = False, play_now: bool = False
) -> dict[str, Any]:
    """Add a track, album or playlist to the queue from a streaming service share link.

    Works with Spotify, Apple Music, TIDAL and Deezer links (the "Share > Copy
    link" URL), for services that are linked in the Sonos app. YouTube Music
    links are not supported; use play_favorite for YouTube Music. By default it
    goes at the end of the queue; play_next puts it after the current track,
    and play_now starts it straight away.
    """
    coord = _coord(speaker)
    with contextlib.redirect_stdout(sys.stderr):  # SoCo prints on plugin load; stdout is the stdio transport
        plugin = ShareLinkPlugin(coord)
    if not plugin.is_share_link(link):
        if any(host in link for host in ("music.youtube.com", "youtube.com/", "youtu.be/")):
            raise ValueError(
                "YouTube Music links cannot be queued. Sonos plays YouTube Music through "
                "private IDs that only the Sonos app can look up, not the video ID in the "
                "link. Save the item as a Sonos Favorite or into a playlist that is one, "
                "then use play_favorite."
            )
        raise ValueError("Not a Spotify, Apple Music, TIDAL or Deezer share link")
    try:
        first = plugin.add_share_link_to_queue(link, position=_next_slot(coord) if play_next else 0)
    except soco.exceptions.SoCoUPnPException as exc:
        raise ValueError(
            f"Sonos refused that link (UPnP error {exc.error_code}). The service has to be "
            "linked in the Sonos app, and the item available in your region and plan."
        ) from exc
    return _after_add(coord, first, play_now)


@tool()
def add_uri_to_queue(
    speaker: str, uri: str, title: str = "", play_next: bool = False, play_now: bool = False
) -> dict[str, Any]:
    """Add an audio file URL to the queue (use play_uri for radio streams).

    By default it goes at the end; play_next puts it after the current track,
    and play_now starts it straight away.
    """
    coord = _coord(speaker)
    first = coord.add_uri_to_queue(uri, position=_next_slot(coord) if play_next else 0, title=title)
    return _after_add(coord, first, play_now)


@tool()
def move_in_queue(speaker: str, from_position: int, to_position: int) -> dict[str, Any]:
    """Move one track to a new position in the queue (positions numbered from 1)."""
    coord = _coord(speaker)
    size = coord.queue_size
    for pos in (from_position, to_position):
        if not 1 <= pos <= size:
            raise ValueError(f"Position {pos} is out of range (queue has {size} tracks)")
    coord.move_in_queue(from_position - 1, to_position - 1)
    lo = min(from_position, to_position)
    items = coord.get_queue(start=lo - 1, max_items=abs(from_position - to_position) + 1)
    return {"total": size, "tracks": [{"position": lo + i, **_item(it)} for i, it in enumerate(items)]}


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
    time.sleep(2)
    out = _now_playing(coord)
    if out["state"] == "STOPPED":
        out["note"] = (
            "Loaded into the queue but playback did not start. The tracks may come "
            "from a streaming service that is no longer linked or available."
        )
    return out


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
# Streaming services
# --------------------------------------------------------------------------- #

_services: dict[str, MusicService] = {}


def _service(name: str) -> MusicService:
    names = MusicService.get_all_music_services_names()
    exact = [n for n in names if _norm(n) == _norm(name)]
    if not exact:
        close = [n for n in names if _norm(name) in _norm(n)]
        hint = ", ".join(close) if close else "call list_music_services to see the names"
        raise ValueError(f"No music service is named {name!r} ({hint})")
    if exact[0] not in _services:
        _services[exact[0]] = MusicService(exact[0], device=_any())
    return _services[exact[0]]


def _signed_in(service: MusicService) -> bool:
    if service.auth_type == "Anonymous":
        return True
    try:
        return bool(service.token_store.has_token(service.service_id, _any().household_id))
    except Exception:
        return False


def _ms_item(item: Any) -> dict[str, Any]:
    meta = getattr(item, "metadata", {}) or {}
    out: dict[str, Any] = {"title": getattr(item, "title", None) or meta.get("title")}
    if meta.get("item_type"):
        out["type"] = meta["item_type"]
    for key in ("artist", "album"):
        value = meta.get(key)
        if not value:
            track = meta.get("track_metadata")
            value = getattr(track, "metadata", {}).get(key) if track else None
        if value:
            out[key] = value
    return out


@tool(annotations=READ)
def list_music_services(name_contains: str = "") -> list[dict[str, Any]]:
    """List the streaming services Sonos knows about and how each one signs in.

    This is every service Sonos offers, not just the ones you use; filter with
    name_contains. "Anonymous" services (such as TuneIn) can be searched
    without signing in; the others need music_service_sign_in once.
    """
    out = []
    for name in sorted(MusicService.get_all_music_services_names(), key=str.lower):
        if name_contains and _norm(name_contains) not in _norm(name):
            continue
        entry: dict[str, Any] = {"name": name}
        if name_contains:  # details cost a lookup each, so only when filtered
            try:
                svc = _service(name)
                entry.update(sign_in=svc.auth_type, signed_in=_signed_in(svc))
            except Exception as exc:
                entry["error"] = str(exc)
        out.append(entry)
    return out


@tool()
def music_service_sign_in(service: str, step: Literal["start", "finish"]) -> dict[str, Any]:
    """Sign this server in to a streaming service so it can be searched.

    Call with step="start" and open the returned link in a browser to approve
    access, then call again with step="finish". The sign-in is saved on the
    machine running this server and is separate from the Sonos app's own.
    """
    svc = _service(service)
    if svc.auth_type == "Anonymous":
        return {"service": svc.service_name, "signed_in": True, "note": "No sign-in needed"}
    if svc.auth_type not in ("DeviceLink", "AppLink"):
        raise ValueError(f"{svc.service_name} uses {svc.auth_type} sign-in, which is not supported")
    if step == "start":
        try:
            link = svc.begin_authentication()
        except Exception as exc:
            if "403" in str(exc) or "401" in str(exc):
                raise ValueError(
                    f"{svc.service_name} only accepts sign-ins from Sonos's own apps, "
                    "so it cannot be searched from here."
                ) from exc
            raise
        return {"service": svc.service_name, "open_this_link": link,
                "then": 'Approve access in the browser, then call again with step="finish"'}
    svc.complete_authentication()
    return {"service": svc.service_name, "signed_in": True}


def _ms_search(service: str, category: str, term: str, limit: int) -> tuple[MusicService, list[Any]]:
    svc = _service(service)
    categories = svc.available_search_categories
    if category not in categories:
        raise ValueError(f"{svc.service_name} can search: {', '.join(categories)}")
    try:
        return svc, list(svc.search(category, term, count=limit) or [])
    except Exception as exc:
        if "Auth" in type(exc).__name__:
            raise ValueError(
                f"Not signed in to {svc.service_name}. Call music_service_sign_in first."
            ) from exc
        raise


@tool(annotations=READ)
def search_music_service(service: str, category: str, term: str, limit: int = 10) -> dict[str, Any]:
    """Search a streaming service (e.g. "TuneIn", "Spotify") for stations, tracks, albums and so on.

    The categories differ by service; an unsupported one returns the list of
    valid ones. Results are numbered for use with play_music_service_item.
    """
    svc, results = _ms_search(service, category, term, limit)
    return {"service": svc.service_name, "category": category,
            "results": [{"number": i + 1, **_ms_item(r)} for i, r in enumerate(results)]}


@tool()
def play_music_service_item(
    speaker: str, service: str, category: str, term: str,
    result_number: int = 1, replace_queue: bool = True,
) -> dict[str, Any]:
    """Search a streaming service and play one of the results on a speaker's group.

    Plays the first result unless result_number says otherwise (numbers as
    shown by search_music_service for the same search). Stations start
    directly; tracks, albums and playlists are loaded into the queue.
    """
    coord = _coord(speaker)
    svc, results = _ms_search(service, category, term, max(result_number, 10))
    if not 1 <= result_number <= len(results):
        raise ValueError(f"The search returned {len(results)} results")
    item = results[result_number - 1]
    meta = getattr(item, "metadata", {}) or {}
    if meta.get("item_type") in ("stream", "program", "show"):
        from xml.sax.saxutils import escape

        raw_id = meta["id"]
        uri = f"x-sonosapi-stream:{raw_id}?sid={svc.service_id}&flags=8224&sn=0"
        didl = (
            '<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
            'xmlns:r="urn:schemas-rinconnetworks-com:metadata-1-0/" '
            'xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
            f'<item id="F00092020{escape(raw_id)}" parentID="L" restricted="true">'
            f"<dc:title>{escape(item.title or '')}</dc:title>"
            "<upnp:class>object.item.audioItem.audioBroadcast</upnp:class>"
            '<desc id="cdudn" nameSpace="urn:schemas-rinconnetworks-com:metadata-1-0/">'
            f"{escape(svc.desc)}</desc></item></DIDL-Lite>"
        )
        coord.avTransport.SetAVTransportURI(
            [("InstanceID", 0), ("CurrentURI", uri), ("CurrentURIMetaData", didl)]
        )
        coord.play()
        time.sleep(1)
        return _now_playing(coord)
    return _enqueue_and_play(coord, item, replace_queue)


@tool()
def update_music_library() -> dict[str, Any]:
    """Re-scan the local music share so new files show up in the Sonos library."""
    library = _any().music_library
    if not library.library_updating:
        library.start_library_update()
    return {"updating": library.library_updating}


# --------------------------------------------------------------------------- #
# Announcements
# --------------------------------------------------------------------------- #


@tool()
def announce(
    speaker: str, uri: str, volume: int | None = None, max_seconds: int = 30
) -> dict[str, Any]:
    """Interrupt a speaker with a short audio clip, then put back what was playing.

    uri is an audio file URL the speaker can reach (a chime, a spoken
    message). volume sets the level for the clip only. A speaker that is part
    of a group leaves it for the clip and rejoins afterwards. The call waits
    for the clip to finish, up to max_seconds.
    """
    if volume is not None and not 0 <= volume <= 100:
        raise ValueError("volume must be between 0 and 100")
    sp = _find(speaker)
    snapshot = Snapshot(sp)
    snapshot.snapshot()
    played = False
    try:
        if not sp.is_coordinator:
            sp.unjoin()
            time.sleep(1)
        if volume is not None:
            sp.volume = volume
        sp.play_uri(uri, title="Announcement")
        deadline = time.time() + max(1, min(max_seconds, 120))
        time.sleep(1.5)
        while time.time() < deadline:
            state = sp.get_current_transport_info().get("current_transport_state")
            if state == "PLAYING":
                played = True
            elif state != "TRANSITIONING":
                break
            time.sleep(0.5)
    finally:
        snapshot.restore()
    time.sleep(1)
    return {"speaker": sp.player_name, "clip_played": played, "restored_to": _now_playing(sp)}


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
    out = [_alarm_view(alarm) for alarm in _alarms()]
    return sorted(out, key=lambda a: a["time"])


def _alarms() -> list[Alarm]:
    """All alarms, re-read from the speakers every time (SoCo's cache can go stale)."""
    cache = Alarms()
    cache._last_alarm_list_version = None  # no public reset; forces a full re-read
    cache.last_uid, cache.last_id = None, 0
    return list(get_alarms(_any()))


def _settle(check) -> None:
    """Wait (up to 10 s) for an alarm change to reach the speaker we read from.

    Alarms are saved on one speaker and copied to the rest a moment later.
    """
    for _ in range(20):
        try:
            if check():
                return
        except Exception:
            pass
        time.sleep(0.5)


def _alarm_ids() -> set[str]:
    return {str(a.alarm_id) for a in _alarms()}


def _alarm_view(alarm: Alarm) -> dict[str, Any]:
    return {
        "id": alarm.alarm_id,
        "speaker": alarm.zone.player_name,
        "time": alarm.start_time.strftime("%H:%M"),
        "recurrence": alarm.recurrence,
        "enabled": alarm.enabled,
        "volume": alarm.volume,
        "duration": str(alarm.duration) if alarm.duration else None,
        "sound": "Sonos chime" if not alarm.program_uri else "music",
        "include_grouped_speakers": alarm.include_linked_zones,
    }


def _alarm(alarm_id: str) -> Alarm:
    for alarm in _alarms():
        if str(alarm.alarm_id) == str(alarm_id):
            return alarm
    raise ValueError(f"No alarm with id {alarm_id}")


def _alarm_fields(
    alarm: Alarm,
    time_of_day: str | None,
    recurrence: str | None,
    duration_minutes: int | None,
    volume: int | None,
    favorite: str | None,
) -> None:
    if time_of_day is not None:
        alarm.start_time = datetime.strptime(time_of_day, "%H:%M").time()
    if recurrence is not None:
        recurrence = recurrence.upper()
        if not is_valid_recurrence(recurrence):
            raise ValueError("recurrence must be DAILY, ONCE, WEEKDAYS, WEEKENDS or ON_ plus day digits")
        alarm.recurrence = recurrence
    if duration_minutes is not None:
        if not 1 <= duration_minutes <= 24 * 60 - 1:
            raise ValueError("duration_minutes must be between 1 and 1439")
        alarm.duration = (datetime.min + timedelta(minutes=duration_minutes)).time()
    if volume is not None:
        if not 0 <= volume <= 100:
            raise ValueError("volume must be between 0 and 100")
        alarm.volume = volume
    if favorite is not None:
        if favorite == "":
            alarm.program_uri, alarm.program_metadata = None, ""
        else:
            favs = list(_any().music_library.get_sonos_favorites(complete_result=True))
            fav = _match(favs, favorite, "favorite")
            target = getattr(fav, "reference", None) or fav
            alarm.program_uri = target.get_uri()
            alarm.program_metadata = getattr(fav, "resource_meta_data", "") or ""


@tool()
def create_alarm(
    speaker: str,
    time_of_day: str,
    recurrence: str = "DAILY",
    duration_minutes: int = 60,
    volume: int = 20,
    favorite: str | None = None,
    enabled: bool = True,
    include_grouped_speakers: bool = False,
) -> dict[str, Any]:
    """Create a Sonos alarm on a speaker.

    time_of_day is 24-hour HH:MM. recurrence is DAILY, ONCE, WEEKDAYS,
    WEEKENDS, or ON_ followed by day digits where 0 is Sunday (ON_135 is
    Monday, Wednesday, Friday). The alarm plays the Sonos chime unless
    favorite names a Sonos Favorite (radio stations work best).
    """
    alarm = Alarm(_find(speaker), enabled=enabled, include_linked_zones=include_grouped_speakers)
    _alarm_fields(alarm, time_of_day, recurrence, duration_minutes, volume, favorite)
    alarm.save()
    view = _alarm_view(alarm)
    _settle(lambda: str(alarm.alarm_id) in _alarm_ids())
    return view


@tool()
def update_alarm(
    alarm_id: str,
    enabled: bool | None = None,
    time_of_day: str | None = None,
    recurrence: str | None = None,
    duration_minutes: int | None = None,
    volume: int | None = None,
    favorite: str | None = None,
    speaker: str | None = None,
) -> dict[str, Any]:
    """Change an existing alarm (get the id from list_alarms). Leave a setting out to keep it.

    Use this to switch an alarm on or off. Set favorite to "" to go back to the
    Sonos chime. See create_alarm for the time and recurrence formats.
    """
    alarm = _alarm(alarm_id)
    if enabled is not None:
        alarm.enabled = enabled
    if speaker is not None:
        alarm.zone = _find(speaker)
    _alarm_fields(alarm, time_of_day, recurrence, duration_minutes, volume, favorite)
    alarm.save()
    view = _alarm_view(alarm)
    _settle(lambda: _alarm_view(_alarm(alarm_id)) == view)
    return view


@tool(annotations=ToolAnnotations(destructiveHint=True))
def delete_alarm(alarm_id: str) -> dict[str, Any]:
    """Permanently delete an alarm (get the id from list_alarms)."""
    alarm = _alarm(alarm_id)
    view = _alarm_view(alarm)
    alarm.remove()
    _settle(lambda: str(alarm_id) not in _alarm_ids())
    return {"deleted": view}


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
