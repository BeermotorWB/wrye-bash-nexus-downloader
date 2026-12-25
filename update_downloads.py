"""Downloads that Wrye Bash asks for: the updates of packages in its Bash
Installers folder, saved straight into that folder.

Wrye Bash runs --download-list with the request as JSON on standard input
and does not wait. The copy it starts becomes the window, or passes the
request to the copy that already is one, over the single-instance socket,
as one line of JSON. Downloading without the website's key needs a Nexus
Premium account.

A package whose file was marked as replaced by several comes as a Choice:
the window stops its queue and asks which of them to download."""
import json
import re
from dataclasses import dataclass

# Nexus's game names in its addresses, e.g. skyrimspecialedition: they go
# into API paths, so nothing else is taken
_GAME = re.compile(r"[a-z0-9]+", re.I)

# Limits for the text of a choice, which is only shown
MAX_TEXT = 1024
MAX_OPTIONS = 50


@dataclass(frozen=True)
class Option:
    """One of the files a package's user can pick."""
    file_id: int
    file_name: str
    version: str


@dataclass(frozen=True)
class Choice:
    """A package with more than one update: the user picks which."""
    mod_id: int
    package: str  # its archive's name in Bash Installers
    options: tuple[Option, ...]

    def file_ids(self) -> tuple[int, ...]:
        return tuple(o.file_id for o in self.options)


@dataclass(frozen=True)
class DownloadRequest:
    folder: str
    game: str
    files: tuple[tuple[int, int] | Choice, ...]  # (mod ID, file ID) or a Choice, each once

    def line(self) -> str:
        """The request as one line of JSON, as the socket carries it."""
        def item(f) -> dict:
            if isinstance(f, Choice):
                return {"mod_id": f.mod_id, "package": f.package, "choices": [
                    {"file_id": o.file_id, "file_name": o.file_name, "version": o.version}
                    for o in f.options]}
            return {"mod_id": f[0], "file_id": f[1]}
        return json.dumps({"folder": self.folder, "game": self.game,
                           "files": [item(f) for f in self.files]})


def _is_id(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _is_text(value, empty_ok=False) -> bool:
    return isinstance(value, str) and (empty_ok or value) and len(value) <= MAX_TEXT


def _choice(f: dict) -> Choice:
    """{"mod_id": number, "package": archive name, "choices": [{"file_id":
    number, "file_name": text, "version": text}, ...]}, two or more."""
    options = f.get("choices")
    if not _is_text(f.get("package")) or not isinstance(options, list) or not (
            2 <= len(options) <= MAX_OPTIONS):
        raise ValueError(f"bad choice: {f!r}")
    picked = []
    for o in options:
        if not isinstance(o, dict) or not _is_id(o.get("file_id")) or not _is_text(
                o.get("file_name")) or not _is_text(o.get("version", ""), empty_ok=True):
            raise ValueError(f"bad choice: {f!r}")
        if o["file_id"] in (p.file_id for p in picked):
            raise ValueError(f"bad choice: {f!r}")
        picked.append(Option(o["file_id"], o["file_name"], o.get("version", "")))
    return Choice(f["mod_id"], f["package"], tuple(picked))


def parse_download_request(data: bytes | str) -> DownloadRequest:
    """Read a --download-list request: {"folder": ..., "game": ..., "files":
    [{"mod_id": number, "file_id": number}, ...]}; a file can also be a
    choice (_choice). Raises ValueError if it is not one."""
    if isinstance(data, bytes):
        data = data.decode("utf-8")  # UnicodeDecodeError is a ValueError
    req = json.loads(data)
    if not isinstance(req, dict):
        raise ValueError("not a JSON object")
    folder, game, files = req.get("folder"), req.get("game"), req.get("files")
    if not isinstance(folder, str) or not folder:
        raise ValueError("folder must be text")
    if not isinstance(game, str) or not _GAME.fullmatch(game):
        raise ValueError(f"bad game: {game!r}")
    if not isinstance(files, list) or not files:
        raise ValueError("files must be a list of files")
    wanted = []
    seen = set()
    for f in files:
        if not isinstance(f, dict) or not _is_id(f.get("mod_id")):
            raise ValueError(f"bad file: {f!r}")
        if "choices" in f:
            item = _choice(f)
            key = (item.mod_id, item.file_ids())
        elif _is_id(f.get("file_id")):
            item = key = (f["mod_id"], f["file_id"])
        else:
            raise ValueError(f"bad file: {f!r}")
        if key not in seen:
            seen.add(key)
            wanted.append(item)
    return DownloadRequest(folder, game, tuple(wanted))
