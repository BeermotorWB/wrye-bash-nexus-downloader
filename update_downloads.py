"""Downloads that Wrye Bash asks for: the updates of packages in its Bash
Installers folder, saved straight into that folder.

Wrye Bash runs --download-list with the request as JSON on standard input
and does not wait. The copy it starts becomes the window, or passes the
request to the copy that already is one, over the single-instance pipe, as
one line of JSON. Downloading without the website's key needs a Nexus
Premium account."""
import json
import re
from dataclasses import dataclass

# Nexus's game names in its addresses, e.g. skyrimspecialedition: they go
# into API paths, so nothing else is taken
_GAME = re.compile(r"[a-z0-9]+", re.I)


@dataclass(frozen=True)
class DownloadRequest:
    folder: str
    game: str
    files: tuple[tuple[int, int], ...]  # (mod ID, file ID), each once

    def line(self) -> str:
        """The request as one line of JSON, as the pipe carries it."""
        return json.dumps({"folder": self.folder, "game": self.game, "files": [
            {"mod_id": m, "file_id": f} for m, f in self.files]})


def _is_id(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def parse_download_request(data: bytes | str) -> DownloadRequest:
    """Read a --download-list request: {"folder": ..., "game": ..., "files":
    [{"mod_id": number, "file_id": number}, ...]}. Raises ValueError if it is
    not one."""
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
    for f in files:
        if not isinstance(f, dict) or not _is_id(f.get("mod_id")) or not _is_id(
                f.get("file_id")):
            raise ValueError(f"bad file: {f!r}")
        if (pair := (f["mod_id"], f["file_id"])) not in wanted:
            wanted.append(pair)
    return DownloadRequest(folder, game, tuple(wanted))
