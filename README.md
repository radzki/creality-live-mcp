# creality-live-mcp

An MCP server that lets an AI assistant drive a **running** Creality Print window: import and arrange
models, change settings, slice, and look at the result, while you watch it happen.

Tested with Creality Print 7.3.1 on Linux (X11, WebKitGTK 2.50).

## How it works

Creality Print 7.x has an "AI Chat Assistant" panel. It is a web view whose page calls native code
through a script-message bridge (`window.wx.postMessage`) and receives replies through
`window.handleSlicerEvent`. The native side exposes about 50 slicer actions that run on the GUI thread.

This server reaches that bridge through WebKitGTK's remote inspector, which lets a local process
evaluate JavaScript inside the app's web views. Nothing in Creality Print is patched or rebuilt.

On attach the server:

1. tells the app to disconnect from Creality's cloud agent,
2. replaces the cloud chat page with a local blank page,
3. installs a small collector and an on-screen action log.

Scene data then stays on the machine. `live_release` gives the panel back to Creality's assistant.

## Setup

```sh
uv venv .venv
uv pip install --python .venv/bin/python -e .
claude mcp add --scope user creality-live -- "$PWD/.venv/bin/python" "$PWD/server.py"
```

Also needed on the system: `xdotool` and ImageMagick (`import`) for window listing and screenshots.

## Use

1. Start the app through the `live_launch` tool, or yourself with
   `WEBKIT_INSPECTOR_HTTP_SERVER=127.0.0.1:9230 crealityprint`. An instance started without that
   variable cannot be controlled.
2. Click the green mascot button at the bottom-right of the 3D view once per app launch. This creates
   the AI panel. You do not need to accept the AI terms.

| Tool | Purpose |
|---|---|
| `live_status` | Whether the app is running, controllable and attached; lists its windows and dialogs |
| `live_launch` | Start the app with control enabled, optionally opening a file |
| `live_actions` | The app's own action catalogue, with parameters |
| `live_call` | Run one action and return the app's reply |
| `live_state` | Scene summary: presets, objects, sizes, positions, slice result |
| `live_screenshot` | Capture an app window, even when it is covered |
| `live_camera` | Grab one frame from the printer camera through the app's video proxy |
| `live_release` | Hand the AI panel back to Creality's assistant |

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `CREALITY_LIVE_INSPECTOR_PORT` | `9230` | Inspector port |
| `CREALITY_LIVE_APP` | `crealityprint` on `PATH` | Command that starts Creality Print |
| `CREALITY_LIVE_ALLOW_PRINTER` | unset | Set to `1` to allow actions that reach the physical printer |
| `CREALITY_LIVE_CACHE` | `~/.cache/creality-live-mcp` | App log, captured images, saved panel URL |

## Safety and privacy

- Actions that reach the physical printer (send print, pause/stop, move print head) are refused
  unless `CREALITY_LIVE_ALLOW_PRINTER=1`.
- Commands that talk to Creality's cloud agent or account are always refused.
- Opening the AI panel makes the app contact Creality's cloud before this server attaches, so there
  is a short window in which the cloud agent can see the scene.
- The app pushes the account token and device list to the panel page. The collector discards both.
- The inspector port accepts connections from any local process while the app runs this way.
- The server depends on undocumented internals of Creality Print and may break with a new release.
