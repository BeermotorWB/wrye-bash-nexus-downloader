# Wrye Bash Nexus Downloader

A standalone Windows GUI application that handles `nxm://` and `modl://` (MO2) protocol links from the browser and downloads mod files from Nexus Mods under Nexus's own file names, which Wrye Bash reads the mod ID from. Built with [pywebview](https://pywebview.flowrl.com/) (Python + WebView2) with system tray support.

This is the preview of the NXM download handler for Wrye Bash >316 NexusMods integrations. 

Windows requires that protocol handlers called from web browsers be executables, et voila.

## Prerequisites

- Python 3.11+
- Windows 10 1809+ / Windows 11

## Build

```bash
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\pyinstaller build.spec --noconfirm
```

Output: `dist/Wrye Bash Nexus Downloader.exe`

## Test

```bash
.venv\Scripts\pip install -r requirements-dev.txt
.venv\Scripts\python -m pytest -q
```

The tests use a local HTTP server and never contact Nexus. The release workflow runs them before building.

## Usage

```
# Register as nxm:// handler (per-user, no admin)
"Wrye Bash Nexus Downloader.exe" --register

# Deregister
"Wrye Bash Nexus Downloader.exe" --deregister

# Register as modl:// handler (MO2 direct downloads)
"Wrye Bash Nexus Downloader.exe" --register-modl

# Deregister modl://
"Wrye Bash Nexus Downloader.exe" --deregister-modl

# Check the archives in a folder for newer files on Nexus. Downloads nothing;
# writes what it finds to wbnexus.json in that folder
"Wrye Bash Nexus Downloader.exe" --check-updates "C:/path/to/Bash Installers" skyrimspecialedition

# Check the archives Wrye Bash lists, given as JSON on standard input:
# {"folder": "...", "game": "skyrimspecialedition",
#  "packages": [{"name": "Some Mod.7z", "mod_id": 1234}, {"name": "Other.7z"}]}
# One without a mod ID is looked up by its MD5. Answers with one JSON object
# per line on standard output: progress, then the result
"Wrye Bash Nexus Downloader.exe" --check-list < request.json

# Download the updates Wrye Bash lists, given as JSON on standard input, in
# the window (needs a Nexus Premium account):
# {"folder": "...", "game": "skyrimspecialedition",
#  "files": [{"mod_id": 1234, "file_id": 5678}]}
# Each file is saved in that folder under Nexus's file name. If a file of
# that name is there already, the Replace File pop-up asks first.
# A package whose file was marked as replaced by more than one comes as
#   {"mod_id": 1234, "package": "Some Mod.7z", "choices":
#    [{"file_id": 5679, "file_name": "...", "version": "..."}, ...]}
# and the queue stops while the Select Files pop-up asks which to download:
# Download gets the checked files, Skip none.
# If the window is already open, the request goes to it and this copy exits
"Wrye Bash Nexus Downloader.exe" --download-list < request.json

# Handle an NXM link (browser invocation)
"Wrye Bash Nexus Downloader.exe" "nxm://skyrimspecialedition/mods/12604/files/12345?key=xxx&expires=yyy"

# Handle a collection link (needs a Nexus Premium account)
"Wrye Bash Nexus Downloader.exe" "nxm://skyrimspecialedition/collections/xk05aw/revisions/325"

# Handle a MODL link (MO2 direct download, no API key needed)
"Wrye Bash Nexus Downloader.exe" "modl://skyrimspecialedition/?url=https://..."
```

When launched without arguments, the app opens the main GUI window. It runs as one instance per install folder — subsequent launches of the same copy with an NXM link or a download request forward it to the running instance through a socket on `127.0.0.1`. Copies in different folders (for example one Wrye Bash per game install) each have their own window, settings and download folder, and never forward to each other. The socket takes connections from this computer only, on a port the system picks; the port and a random key are kept in `%LOCALAPPDATA%\Wrye Bash Nexus Downloader` (on Linux, `$XDG_RUNTIME_DIR`), which only your account can read. Both ends prove that they hold the key before anything is sent, so other accounts, web pages and any program that takes the port can neither send a link nor receive one. A connection carries one line: an `nxm://` or `modl://` link or a JSON download request.

## Config

Stored in `wb_nxm_downloader.json` next to the executable (compatible with the Go version):

```json
{
  "api_key": "your-nexus-api-key",
  "download_dir": "C:\\path\\to\\downloads",
  "minimize_to_tray": true,
  "seven_zip_path": "",
  "max_parallel_downloads": 1
}
```

`seven_zip_path` is optional — leave blank to auto-detect `7z.exe` from PATH or the Wrye Bash installation.

`max_parallel_downloads` (1-10, default 1) applies to Premium accounts only; without Premium, downloads run one at a time, as in Vortex.

## License

[GNU General Public License v3.0](LICENSE)
