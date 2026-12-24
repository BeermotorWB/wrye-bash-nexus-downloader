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

# The same, using mod IDs saved by Wrye Bash before the ones in the names
# (ids.json: {"archive name.7z": 1234, ...})
"Wrye Bash Nexus Downloader.exe" --check-updates "C:/path/to/Bash Installers" skyrimspecialedition --ids ids.json

# Check only some archives; one without a mod ID is looked up by its MD5
"Wrye Bash Nexus Downloader.exe" --check-updates "C:/path/to/Bash Installers" skyrimspecialedition --only "Some Mod.7z"

# Handle an NXM link (browser invocation)
"Wrye Bash Nexus Downloader.exe" "nxm://skyrimspecialedition/mods/12604/files/12345?key=xxx&expires=yyy"

# Handle a collection link (needs a Nexus Premium account)
"Wrye Bash Nexus Downloader.exe" "nxm://skyrimspecialedition/collections/xk05aw/revisions/325"

# Handle a MODL link (MO2 direct download, no API key needed)
"Wrye Bash Nexus Downloader.exe" "modl://skyrimspecialedition/?url=https://..."
```

When launched without arguments, the app opens the main GUI window. It runs as a single instance — subsequent launches with an NXM link forward the link to the running instance through a named pipe. The pipe refuses connections from other computers and takes only one `nxm://` or `modl://` link at a time; the app opens no network port.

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
