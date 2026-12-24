"""Finds newer Nexus files for the archives in a folder (a Bash Installers
folder) and writes what it learned to one file there, wbnexus.json.
Downloads nothing.

Usage: updates.py <folder> <game domain> [--ids FILE] [--only ARCHIVE]...
"""
import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import requests

from config import Config
from download_manager import file_md5, safe_filename
from nexus_client import ModFile, ModFiles, NexusAPIError, NexusClient, RateLimitedError

FORMAT = 1
RESULTS_NAME = "wbnexus.json"
# Starts the lines that tell which step of a check is running
PROGRESS = "@progress"
SAVE_EVERY = 30  # seconds, so that a check that gets killed keeps most results

# The archive types Wrye Bash reads (bash/archives.py readExts)
ARCHIVE_EXTS = (".7z", ".zip", ".rar", ".001")

# Wrye Bash's reTesNexus (bash/bosh/__init__.py), so that a package is looked
# up on the page Open at Nexus opens. Group 2 is the mod ID. Keep in step.
_EXTS = fr'((\.({"|".join(e[1:] for e in ARCHIVE_EXTS)}))|)$'
_NEW_TAIL = r" \S+ \d{4}-\d\d-\d\dT\d\d-\d\dZ [0-9A-Za-z]+(?:-[\w-]*)?"
_NEXUS_NAME = re.compile(
    r"(.*?)(?:-|\ (?=\d+" + _NEW_TAIL + r"(?:\.\w+)?$))"
    r"(\d+)(?:(?:-\w*)*(?:-\d+)?|" + _NEW_TAIL + r")" + _EXTS, re.I)

# What a browser adds to a name that is already taken: "name (1).7z"
_COPY_SUFFIX = re.compile(r" \(\d+\)(?=\.\w+$)")

# The part Nexus adds that belongs to one upload. People rename the start of a
# name and repack to another archive type, but leave this alone.
#  - new names: mod ID, upload time and code; the code is case sensitive
#  - old names: the upload time, 10 digits
_NEW_ENDING = re.compile(r" (\d+) \S+ (\d{4}-\d\d-\d\dT\d\d-\d\dZ) ([0-9A-Za-z]+)"
                         r"(?:-[\w-]*)?(?:\.\w+)?$")
_OLD_ENDING = re.compile(r"-(\d{10})(?:\.\w+)?$")

# Nexus file categories (MO2 nexusinterface.h FileStatus)
MAIN = 1
ACTIVE = frozenset((1, 2, 3, 5))  # main, patch, optional, miscellaneous
REMOVED = 6


def strip_copy_suffix(name: str) -> str:
    return _COPY_SUFFIX.sub("", name)


def mod_id_from_name(name: str) -> int:
    """The mod ID in an archive's name, or 0."""
    m = _NEXUS_NAME.search(strip_copy_suffix(name))
    return int(m.group(2)) if m else 0


def _name_key(name: str) -> str:
    """Names are compared as saved to disk, ignoring case."""
    return safe_filename(name).lower()


def _name_ending(name: str) -> tuple[str, ...] | None:
    """What identifies the upload at the end of a Nexus name, if there."""
    name = strip_copy_suffix(name)
    m = _NEW_ENDING.search(name) or _OLD_ENDING.search(name)
    return m.groups() if m else None


# -- Results file --
class Results:
    """The folder's wbnexus.json: what is known about each archive, by its
    file name. Starts from what earlier checks wrote, without the archives
    that are gone or have another size now."""

    def __init__(self, folder: str, game: str, sizes: dict[str, int]):
        self._path = os.path.join(folder, RESULTS_NAME)
        self._game = game
        self._saved = time.monotonic()
        self._changed = False
        self.packages: dict[str, dict] = {}
        for name, entry in self._read().items():
            if isinstance(entry, dict) and name in sizes and entry.get("size") == sizes[name]:
                self.packages[name] = entry

    def _read(self) -> dict:
        """Empty if the file is missing, broken, of an unknown format or for
        another game."""
        try:
            with open(self._path, encoding="utf-8") as f:
                data = json.load(f)
            if data["format"] == FORMAT and data["game_domain"] == self._game:
                return dict(data["packages"])
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return {}

    def put(self, name: str, entry: dict) -> None:
        self.packages[name] = entry
        self._changed = True

    def save_if_due(self) -> None:
        if time.monotonic() - self._saved >= SAVE_EVERY:
            self.save()

    def save(self) -> None:
        if not self._changed:
            return
        tmp = self._path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"format": FORMAT, "game_domain": self._game,
                       "packages": self.packages}, f, indent=2, ensure_ascii=False)
        os.replace(tmp, self._path)
        self._saved = time.monotonic()
        self._changed = False


# -- Packages --
@dataclass
class Package:
    path: str
    mod_id: int
    file_id: int = 0  # 0 = not identified
    identified_by: str = ""
    md5: str = ""
    update: ModFile | None = None
    maybe: list[ModFile] = field(default_factory=list)

    @property
    def name(self) -> str:
        return os.path.basename(self.path)


@dataclass
class Report:
    packages: list[Package] = field(default_factory=list)  # checked
    no_mod_id: list[str] = field(default_factory=list)
    not_found: list[str] = field(default_factory=list)  # MD5 lookup found no one mod
    not_checked: list[tuple[str, str]] = field(default_factory=list)  # name, why


def _file_id_from_name(name: str, page: ModFiles) -> int:
    """The one file on the page with this name, else with this name ending,
    or 0. Old files can be missing from the file list but still be in the
    update history."""
    wanted = {_name_key(name), _name_key(strip_copy_suffix(name))}
    ending = _name_ending(name)
    listed = [(f.file_name, f.file_id) for f in page.files]
    history = [pair for u in page.updates for pair in (
        (u.old_file_name, u.old_file_id), (u.new_file_name, u.new_file_id))]
    for same in (lambda n: _name_key(n) in wanted,
                 lambda n: ending is not None and _name_ending(n) == ending):
        for names in (listed, history):
            if ids := {file_id for n, file_id in names if same(n)}:
                return ids.pop() if len(ids) == 1 else 0
    return 0


def identify(client: NexusClient, game: str, pkg: Package, page: ModFiles,
             known: dict | None) -> None:
    """Set the package's file ID, if exactly one file fits. Never guesses.
    known is the package's entry from an earlier check."""
    if pkg.file_id:  # already found with its mod ID (_mod_id_by_md5)
        return
    if known and known.get("mod_id") == pkg.mod_id:
        pkg.md5 = known.get("md5", "")
        if known.get("file_id"):
            pkg.file_id = known["file_id"]
            pkg.identified_by = known.get("identified_by", "")
            return
    if file_id := _file_id_from_name(pkg.name, page):
        pkg.file_id, pkg.identified_by = file_id, "name"
        return
    pkg.md5 = pkg.md5 or file_md5(pkg.path)
    ids = {file_id for mod_id, file_id in client.md5_search(game, pkg.md5)
           if mod_id == pkg.mod_id}
    if len(ids) == 1:
        pkg.file_id, pkg.identified_by = ids.pop(), "md5"


def _mod_id_by_md5(client: NexusClient, game: str, pkg: Package) -> None:
    """For an archive with no mod ID: the mod with its MD5, if only one mod
    has it, and the file too if only one file there has it."""
    pkg.md5 = pkg.md5 or file_md5(pkg.path)
    found = client.md5_search(game, pkg.md5)
    if len({mod_id for mod_id, _ in found}) == 1:
        pkg.mod_id = found[0][0]
        if len(file_ids := {file_id for _, file_id in found}) == 1:
            pkg.file_id, pkg.identified_by = file_ids.pop(), "md5"


# -- Updates --
def find_update(file_id: int, page: ModFiles) -> ModFile | None:
    """The last file in the update chain that can still be downloaded. A file
    that is itself old may also lead to another old one, as in MO2."""
    successor = {}
    # if a file was replaced more than once, the latest upload counts
    for u in sorted(page.updates, key=lambda u: u.uploaded):
        successor[u.old_file_id] = u.new_file_id
    chain, seen = [], {file_id}
    current = file_id
    while (current := successor.get(current)) and current not in seen:
        seen.add(current)
        chain.append(current)
    by_id = {f.file_id: f for f in page.files}
    listed = [by_id[i] for i in reversed(chain) if i in by_id]
    for f in listed:
        if f.category_id in ACTIVE:
            return f
    own = by_id.get(file_id)
    if own is None or own.category_id not in ACTIVE:
        for f in listed:
            if f.category_id != REMOVED:
                return f
    return None


def find_maybe(file_id: int, page: ModFiles) -> list[ModFile]:
    """Newer files the author did not mark as replacing this one: another
    version in the same category, or in main if this one is now old."""
    own = next((f for f in page.files if f.file_id == file_id), None)
    if own is None:
        return []  # nothing to compare with
    category = own.category_id if own.category_id in ACTIVE else MAIN
    return [f for f in page.files
            if f.category_id == category and f.uploaded > own.uploaded
            and f.version != own.version]


def _entry(pkg: Package, page: ModFiles) -> dict:
    own = next((f for f in page.files if f.file_id == pkg.file_id), None)
    data = {
        "mod_id": pkg.mod_id,
        "file_id": pkg.file_id,
        "version": own.version if own else "",
        "category_id": own.category_id if own else 0,
        "size": os.path.getsize(pkg.path),
        "identified_by": pkg.identified_by,
        "checked": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if pkg.md5:
        data["md5"] = pkg.md5

    def newer(f: ModFile) -> dict:
        return {"file_id": f.file_id, "file_name": f.file_name, "version": f.version}
    if pkg.update:
        data["update"] = newer(pkg.update)
    elif pkg.maybe:
        data["maybe"] = [newer(f) for f in pkg.maybe]
    return data


def _check_page(client: NexusClient, game: str, packages: list[Package],
                names: set[str], results: Results) -> None:
    """Check all packages that come from one mod page."""
    page = client.mod_files(game, packages[0].mod_id)
    for pkg in packages:
        identify(client, game, pkg, page, results.packages.get(pkg.name))
    have = {p.file_id for p in packages if p.file_id}

    def present(f: ModFile) -> bool:
        return f.file_id in have or _name_key(f.file_name) in names
    for pkg in packages:
        if not pkg.file_id:
            continue
        pkg.update = find_update(pkg.file_id, page)
        if pkg.update is None:
            pkg.maybe = [f for f in find_maybe(pkg.file_id, page) if not present(f)]
        elif present(pkg.update):
            pkg.update = None
        results.put(pkg.name, _entry(pkg, page))


def check_folder(client: NexusClient, folder: str, game: str,
                 ids: dict[str, int] | None = None,
                 only: list[str] | None = None,
                 progress=None) -> Report:
    """Check every archive directly in the folder. A page that fails does not
    stop the others; a used-up rate limit, a refused API key or a lost
    connection does.

    ids: mod IDs saved by Wrye Bash, by archive name; used before the name.
    only: check just these archives. One of them with no mod ID is then
    looked up by its MD5 - never in a check of the whole folder.
    progress: called as progress(done, total, name) before each step: an
    MD5 lookup or a mod page, named by its first archive."""
    report = Report()
    pages: dict[int, list[Package]] = {}
    lookups: list[Package] = []
    names = set()
    saved = {_name_key(n): i for n, i in (ids or {}).items()}
    wanted = None if only is None else {_name_key(n) for n in only}
    with os.scandir(folder) as entries:
        sizes = {e.name: e.stat().st_size for e in entries if e.is_file()
                 and e.name.lower().endswith(ARCHIVE_EXTS)}
    results = Results(folder, game, sizes)
    for name in sorted(sizes, key=str.lower):
        path = os.path.join(folder, name)
        names |= {_name_key(name), _name_key(strip_copy_suffix(name))}
        if wanted is not None and _name_key(name) not in wanted:
            continue
        if mod_id := saved.get(_name_key(name)) or mod_id_from_name(name):
            pages.setdefault(mod_id, []).append(Package(path, mod_id))
        elif wanted is not None:
            known = results.packages.get(name) or {}
            lookups.append(Package(path, 0, md5=known.get("md5", "")))
        else:
            report.no_mod_id.append(name)
    stopped = ""

    def attempt(work) -> str:
        """Run work; return why it failed, or "". Some failures stop the
        whole check."""
        nonlocal stopped
        if stopped:
            return stopped
        try:
            work()
        except (RateLimitedError, requests.ConnectionError) as e:
            stopped = str(e)
            return stopped
        except NexusAPIError as e:
            if e.status == 401:
                stopped = str(e)
            return str(e)
        except (requests.RequestException, OSError) as e:
            return str(e)
        return ""
    step, steps = 0, len(lookups) + len(pages)

    def tell(name: str) -> None:
        nonlocal step
        step += 1
        if progress:
            progress(step, steps, name)
    try:
        for pkg in lookups:
            tell(pkg.name)
            if why := attempt(lambda: _mod_id_by_md5(client, game, pkg)):
                report.not_checked.append((pkg.name, why))
            elif pkg.mod_id:
                if pkg.mod_id not in pages:
                    steps += 1
                pages.setdefault(pkg.mod_id, []).append(pkg)
            else:
                report.not_found.append(pkg.name)
        for packages in pages.values():
            tell(packages[0].name)
            if why := attempt(lambda: _check_page(client, game, packages, names, results)):
                report.not_checked += [(p.name, why) for p in packages]
            else:
                report.packages += packages
            results.save_if_due()
    finally:
        results.save()
    return report


def read_ids(path: str) -> dict[str, int]:
    """The --ids file: a JSON object of archive name -> mod ID. Entries that
    are not a positive whole number are left out. Raises OSError or
    ValueError if the file can't be read."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    return {n: i for n, i in data.items()
            if isinstance(i, int) and not isinstance(i, bool) and i > 0}


# -- Command line --
def main(args: list[str]) -> int:
    """Returns 0 if everything was checked, 1 if not, 2 if it can't start."""
    if sys.stdout is not None:  # None in the windowed executable
        sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(
        prog="--check-updates", description="Check a folder's archives for "
        "newer files on Nexus and write what is found to wbnexus.json there.")
    parser.add_argument("folder")
    parser.add_argument("game", help="Nexus game domain, e.g. skyrimspecialedition")
    parser.add_argument("--ids", metavar="FILE",
                        help="JSON file: archive name -> mod ID, used before the name")
    parser.add_argument("--only", action="append", metavar="ARCHIVE",
                        help="check only this archive (may be repeated); "
                             "one with no mod ID is looked up by its MD5")
    try:
        opts = parser.parse_args(args)
    except SystemExit:
        return 2
    if not os.path.isdir(opts.folder):
        print(f"Not a folder: {opts.folder}")
        return 2
    try:
        ids = read_ids(opts.ids) if opts.ids else None
    except (OSError, ValueError) as e:
        print(f"Can't read the mod IDs file: {e}")
        return 2
    cfg = Config.load()
    if not cfg.api_key:
        print("No API key configured.")
        return 2
    def progress(done: int, total: int, name: str) -> None:
        # One line per step, at once: Wrye Bash shows it while it waits
        print(f"{PROGRESS} {done}/{total} {name}", flush=True)
    try:
        report = check_folder(NexusClient(cfg.api_key), opts.folder, opts.game,
                              ids=ids, only=opts.only, progress=progress)
    except OSError as e:  # can't list the folder or write the results
        print(f"Check failed: {e}")
        return 1
    groups = {"update": [], "maybe": [], "current": [], "unidentified": []}
    for p in report.packages:
        if not p.file_id:
            groups["unidentified"].append(p.name)
        elif p.update:
            groups["update"].append(f"{p.name}\n      -> {p.update.file_name}")
        elif p.maybe:
            groups["maybe"].append("\n      ?  ".join([p.name, *(f.file_name for f in p.maybe)]))
        else:
            groups["current"].append(p.name)
    for title, lines in (
            ("Update available", groups["update"]),
            ("Newer file, not marked as an update", groups["maybe"]),
            ("No newer file", groups["current"]),
            ("Not identified", groups["unidentified"]),
            ("No mod ID in the name", report.no_mod_id),
            ("Not found on Nexus by MD5", report.not_found),
            ("Not checked", [f"{n}: {why}" for n, why in report.not_checked])):
        print(f"{title}: {len(lines)}")
        for line in lines:
            print(f"  {line}")
    return 1 if report.not_checked else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
