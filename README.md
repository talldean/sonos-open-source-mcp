# Sonos Open Source MCP

An MCP server that wraps [SoCo](https://github.com/SoCo/SoCo), the open source
Python Sonos controller. It gives an MCP client (Claude Code, Claude Desktop,
and others) what open source Sonos controllers have, which is often more than
the official Sonos MCP: the queue, EQ, alarms, sleep timers, line-in, the local
music library and direct URL playback.

Everything goes over your local network. There is no Sonos account, API key or
cloud service involved. The machine running the server must be on the same
network as the speakers.

## Tools

| Area | Tools |
| --- | --- |
| Speakers | `list_speakers`, `speaker_info`, `now_playing` |
| Playback | `playback` (play, pause, stop, next, previous), `seek`, `set_play_mode` (shuffle, repeat, crossfade), `play_uri`, `switch_source` (TV, line-in) |
| Volume and sound | `set_volume`, `adjust_volume`, `set_mute`, `set_sound` (bass, treble, loudness, night mode, speech enhancement) |
| Grouping | `group_speakers`, `ungroup_speaker`, `group_all` |
| Queue | `get_queue`, `play_from_queue`, `remove_from_queue`, `clear_queue` |
| Music | `list_favorites`, `play_favorite`, `list_sonos_playlists`, `play_sonos_playlist`, `search_library`, `play_library_item` |
| Editing Sonos Playlists | `get_sonos_playlist`, `create_sonos_playlist` (empty or from a queue), `add_to_sonos_playlist` (from a speaker's queue), `remove_from_sonos_playlist`, `move_in_sonos_playlist`, `clear_sonos_playlist`, `delete_sonos_playlist` |
| Timers and alarms | `set_sleep_timer`, `list_alarms`, `set_alarm_enabled`, `set_status_light` |

Speakers are named by room. Names are case-insensitive, and a partial name
works when it matches only one room. Playback commands sent to a grouped
speaker apply to the whole group.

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
- **Streaming services.** Favorites from most services play. Some services
  (YouTube Music is one) refuse to start over the local protocol and return a
  UPnP error; those need the Sonos app or the official cloud API.
- **Adding to a Sonos Playlist** takes tracks from a speaker's queue: play or
  queue the music first, then add the current track or chosen queue positions.
  There is no search of streaming services.
- `search_library` searches a music share you have added to Sonos (a NAS or a
  computer). It does not search streaming services.

## License

MIT
