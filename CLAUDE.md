# sonos-open-source-mcp

An MCP server that wraps SoCo to control Sonos speakers over the local
network. Sibling project: `youtube-helper-mcp`
(github.com/talldean/youtube-helper-mcp), a YouTube MCP.

## Which MCP does a feature go in?

- **Involves Sonos and YouTube together → this repo.** Example: playing a
  YouTube Music link on a speaker.
- **Involves YouTube but not Sonos → `youtube-helper-mcp`.** Example: adding a
  song to a YouTube playlist, reading a transcript.
- Involves Sonos only → this repo.

Decide this before writing code, and say which repo you chose and why.

## Working in this repo

- One file, `server.py`, run by uv with inline (PEP 723) dependencies. No
  virtual environment. Uses `mcp` 2.x (`MCPServer`, not `FastMCP`).
- Register tools with the local `tool()` wrapper, not `mcp.tool()` directly.
  It runs the blocking SoCo call in a worker thread and turns exceptions into
  `ToolError`, the only kind whose message mcp 2.x shows the client.
- Nothing may print to stdout: it is the stdio transport. SoCo prints when it
  loads a plugin, so wrap such calls in `contextlib.redirect_stdout(sys.stderr)`.
- Sonos copies playlists and alarms between speakers with a delay. Route
  related calls through one speaker (`_any()`), and wait for a change to show
  up before answering (see `_settle`, `_playlist(wait=True)`).
- Positions shown to the client are numbered from 1; SoCo's are from 0.
- Speaker discovery (SSDP multicast) fails inside a sandboxed shell.
- Testing: read-only calls are safe anywhere. For anything that plays sound or
  changes a queue, pick a speaker whose queue is empty and that is not
  playing, note its volume and state first, and restore them afterwards. Never
  test on a speaker that has a queue you did not create. Clean up test alarms
  and test playlists.
- After changing `server.py`, a long-running HTTP copy (for example a launchd
  agent) must be restarted, and a Claude app keeps its own stdio copy on the
  old code until it restarts. Verify changes by connecting a client to the
  freshly started server.
- Keep the README's Tools table and tool count in step with the code.

## Known limits (do not retry these)

- YouTube Music share links cannot be queued. Sonos addresses YouTube Music by
  opaque IDs, a raw video ID is refused (UPnP error 800), and Google's Sonos
  endpoint returns 403 to SoCo's sign-in. YouTube Music items saved as Sonos
  Favorites do play, through `play_favorite`.
