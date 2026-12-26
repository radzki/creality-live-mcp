# creality-live-mcp

An MCP server that lets an AI assistant drive a **running** Creality Print window: import and arrange
models, change settings, slice, and look at the result, while you watch it happen.

Tested with Creality Print 7.3.2 on Linux (X11, WebKitGTK 2.50) and 7.3.3 on Windows 11. On Windows,
sending to a printer and the printer camera have not been tested yet.

This is an unofficial project. It is not affiliated with or endorsed by Creality.

## How it works

Creality Print 7.x has an "AI Chat Assistant" panel. It is a web view whose page calls native code
through a script-message bridge (`window.wx.postMessage`) and receives replies through
`window.handleSlicerEvent`. The native side exposes about 50 slicer actions that run on the GUI thread.

This server reaches that bridge through the web view's remote inspector (WebKitGTK's on Linux,
WebView2's DevTools port on Windows), which lets a local process evaluate JavaScript inside the app's
web views. Nothing in Creality Print is patched or rebuilt.

On attach the server:

1. tells the app to disconnect from Creality's cloud agent,
2. replaces the cloud chat page with a local blank page,
3. installs a small collector and an on-screen action log.

Scene data then stays on the machine. `live_release` gives the panel back to Creality's assistant.

## Setup

Requirements: Creality Print 7.3.x and [`uv`](https://docs.astral.sh/uv/), on Windows or on Linux with
X11. macOS is not supported yet.

Linux also needs the `xdotool`, `xwininfo` and ImageMagick (`import`) commands, which are used for
window listing, screenshots and opening the AI panel. On Debian or Ubuntu: `sudo apt install xdotool x11-utils imagemagick`. `live_status` lists any
command that is missing.

### Windows installer

In PowerShell:

```powershell
irm https://raw.githubusercontent.com/radzki/creality-live-mcp/main/install.ps1 | iex
```

[The script](install.ps1) installs `uv` if it is missing, installs the server for the current user, and adds
it to Claude Code. For other MCP clients it prints the configuration to paste. To update, close your
MCP clients and run it again. To remove everything it added except `uv`:

```powershell
claude mcp remove --scope user creality-live
uv tool uninstall creality-live-mcp
```

### Manual setup

The commands below need `uv` and Git. For Claude Code:

```sh
claude mcp add --scope user creality-live -- uvx --from git+https://github.com/radzki/creality-live-mcp creality-live-mcp
```

For other MCP clients, add this to their server configuration:

```json
{
  "mcpServers": {
    "creality-live": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/radzki/creality-live-mcp", "creality-live-mcp"]
    }
  }
}
```

On Linux the server looks for a `crealityprint` command on `PATH`; on Windows it finds the installed
app. Set `CREALITY_LIVE_APP` if yours is somewhere else (for example the path to the AppImage).

### From a clone

```sh
git clone https://github.com/radzki/creality-live-mcp
cd creality-live-mcp
uv venv .venv
uv pip install --python .venv/bin/python -e .
claude mcp add --scope user creality-live -- "$PWD/.venv/bin/creality-live-mcp"
```

On Windows the virtual environment's programs are in `.venv\Scripts` instead of `.venv/bin`.

## Use

Start the app through the `live_launch` tool, or yourself with

```sh
WEBKIT_INSPECTOR_HTTP_SERVER=127.0.0.1:9230 GDK_CORE_DEVICE_EVENTS=1 crealityprint
```

or on Windows, in PowerShell:

```powershell
$env:WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS = "--remote-debugging-port=9230"
& "C:\Program Files\Creality\Creality Print 7.3\CrealityPrint.exe"
```

On Windows, some MCP clients close every program they started when they exit, including Creality Print.
`live_launch` warns when that applies; starting the app yourself as above avoids it.

An instance started without the inspector variable (the first one on Linux) cannot be controlled. On
Windows, the app's `webview_single_process` setting also blocks control; `live_status` says so if it is on.

The app only creates its AI panel when the green mascot button in the 3D view is pressed. The server
presses it on first use with synthetic events sent to the 3D view's own window, so the mouse pointer
does not move and can be anywhere, even with the screen locked; this needs the Prepare tab to be showing
and, on Linux, the second variable. If that fails, click the mascot yourself once. You do not need to accept the AI terms.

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
| `CREALITY_LIVE_APP` | `crealityprint` on `PATH`, or the installed app on Windows | Command that starts Creality Print |
| `CREALITY_LIVE_PRINTER` | `confirm` | Actions that reach the physical printer: `confirm` asks you first, `allow` runs them without asking, `off` refuses them |
| `CREALITY_LIVE_CACHE` | `~/.cache/creality-live-mcp`, or `%LOCALAPPDATA%\creality-live-mcp` on Windows | App log, captured images, saved panel URL |

## Safety and privacy

- Actions that reach the physical printer (send print, pause/resume/stop, move print head) first
  show a confirmation prompt in your MCP client (an MCP elicitation), with the target printer, the
  plate contents, the estimated time and the filament. Nothing is sent unless you accept. A client
  that cannot show the prompt gets a refusal. `send_to_printer` starts the print immediately once
  accepted; the app itself asks nothing.
- Commands that talk to Creality's cloud agent or account are always refused.
- Opening the AI panel makes the app contact Creality's cloud before this server attaches, so there
  is a short window in which the cloud agent can see the scene.
- The app pushes the account token and device list to the panel page. The collector discards both.
- The inspector port accepts connections from any local process while the app runs this way.
- The server depends on undocumented internals of Creality Print and may break with a new release.

## Licence

MIT. See [LICENSE](LICENSE).
