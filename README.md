# Sonos Open Source MCP

An MCP server that wraps [SoCo](https://github.com/SoCo/SoCo), the open source
Python Sonos controller. It gives an MCP client (Claude Code, Claude Desktop,
and others) what open source Sonos controllers have, which is often more than
the official Sonos MCP: queue and playlist editing, share links, EQ and home
theater settings, alarms, sleep timers, announcements, line-in, the local
music library and direct URL playback.

Everything goes over your local network. There is no Sonos account, API key or
cloud service involved. The machine running the server must be on the same
network as the speakers.

## Tools

53 tools, grouped by what they do.

| Area | Tools |
| --- | --- |
| Speakers | `list_speakers`, `speaker_info` (model, EQ, battery, home theater setup), `now_playing` |
| Playback | `playback` (play, pause, stop, next, previous), `seek`, `set_play_mode` (shuffle, repeat, crossfade), `play_uri`, `switch_source` (TV, line-in) |
| Volume and sound | `set_volume`, `adjust_volume`, `set_mute`, `ramp_volume` (fade to a level), `set_sound` (bass, treble, loudness, night mode, speech enhancement) |
| Home theater | `set_home_theater` (sub on/off and level, surrounds on/off and levels, lip-sync delay) |
| Speaker setup | `set_speaker_options` (balance, button lock, Trueplay, fixed volume), `rename_speaker`, `create_stereo_pair`, `separate_stereo_pair`, `set_status_light` |
| Grouping | `group_speakers`, `ungroup_speaker`, `group_all` |
| Queue | `get_queue`, `play_from_queue`, `add_share_link` (Spotify, Apple Music, TIDAL, Deezer links), `add_uri_to_queue`, `move_in_queue`, `remove_from_queue`, `clear_queue` |
| Favorites and playlists | `list_favorites`, `play_favorite`, `list_sonos_playlists`, `play_sonos_playlist` |
| Editing Sonos Playlists | `get_sonos_playlist`, `create_sonos_playlist` (empty or from a queue), `add_to_sonos_playlist` (from a speaker's queue), `remove_from_sonos_playlist`, `move_in_sonos_playlist`, `clear_sonos_playlist`, `delete_sonos_playlist` |
| Streaming services | `list_music_services`, `music_service_sign_in`, `search_music_service`, `play_music_service_item` |
| Local music library | `search_library`, `play_library_item`, `update_music_library` (re-scan the share) |
| Announcements | `announce` (play a clip, then put back what was playing) |
| Timers and alarms | `set_sleep_timer`, `list_alarms`, `create_alarm`, `update_alarm` (also switches one on or off), `delete_alarm` |

Speakers are named by room. Names are case-insensitive, and a partial name
works when it matches only one room. Playback commands sent to a grouped
speaker apply to the whole group. Queue, playlist and search positions are
numbered from 1.

## Requirements

- [uv](https://docs.astral.sh/uv/) (`brew install uv`). The dependencies are
  declared inside `server.py`, so uv fetches them on first run. There is no
  virtual environment to set up.

## Running it

**On the same machine as the MCP client (stdio):**

```bash
claude mcp add sonos-open-source -- uv run --script /path/to/server.py
```

For Claude Desktop, add this to `claude_desktop_config.json` (use the full path
to uv, such as `/opt/homebrew/bin/uv`):

```json
{
  "mcpServers": {
    "sonos-open-source": {
      "command": "/opt/homebrew/bin/uv",
      "args": ["run", "--script", "/path/to/server.py"]
    }
  }
}
```

**As a server for other machines on your network (HTTP):**

```bash
uv run --script server.py --http
```

This listens on port 8765 on all interfaces. From another machine:

```bash
claude mcp add --transport http sonos-open-source http://<server-host>:8765/mcp
```

Options: `--host` (default `0.0.0.0`) and `--port` (default `8765`).

> The HTTP server has no login. Anyone on your network can control the
> speakers through it, which is also true of the speakers themselves. Do not
> expose the port to the internet.

### Keeping it running on a Mac

To start the HTTP server at login and restart it if it stops, install it as a
launchd agent. Copy `launchd/sonos-open-source-mcp.plist.example` to
`~/Library/LaunchAgents/com.example.sonos-open-source-mcp.plist`, fix the three
paths inside it, then:

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.sonos-open-source-mcp.plist
```

To stop and remove it, run the same command with `bootout` in place of
`bootstrap`, then delete the file. After changing `server.py`, restart with
`launchctl kickstart -k gui/$(id -u)/com.example.sonos-open-source-mcp`.

## Notes and limits

- **Discovery** uses multicast (SSDP). If that is blocked on your network, set
  `SONOS_SPEAKER_IPS` to a comma-separated list of speaker IP addresses; one
  address is enough to find the rest.
- **Streaming services.** Favorites play whatever service they come from,
  including YouTube Music playlists, albums and mixes.
- **Share links** work for Spotify, Apple Music, TIDAL and Deezer, and only
  for a service that is linked in the Sonos app. YouTube Music links cannot
  work: Sonos addresses YouTube Music by private IDs that only the Sonos app
  can look up. Save the item as a Sonos Favorite and use `play_favorite`.
- **Searching a streaming service** needs no sign-in for TuneIn. Most others
  need `music_service_sign_in` once: it returns a link to approve in a browser.
  That sign-in is saved by SoCo on the machine running the server. Some
  services, YouTube Music among them, accept sign-ins only from Sonos's own
  apps and cannot be searched.
- **Announcements** need an audio file URL the speaker itself can fetch, such
  as a file served from a machine on your network.
- **Alarms** are saved on one speaker and copied to the others a moment later,
  so alarm tools wait briefly before they answer.
- **Adding to a Sonos Playlist** takes tracks from a speaker's queue: play or
  queue the music first, then add the current track or chosen queue positions.
  There is no search of streaming services.
- `search_library` searches a music share you have added to Sonos (a NAS or a
  computer). It does not search streaming services.

## License

MIT
