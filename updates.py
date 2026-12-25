"""Finds newer Nexus files for the archives in a folder (a Bash Installers
folder) and writes what it learned to one file there, wbnexus.json.
Downloads nothing.

Usage: --check-updates <folder> <game domain>
   or: --check-list, with a JSON request on standard input (main_list)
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
# Nexus's answers for a mod page that is hidden or removed
MOD_NOT_FOUND = (403, 404)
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
    updates: list[ModFile] = field(default_factory=list)  # several: the user picks
    maybe: list[ModFile] = field(default_factory=list)
    has_update: bool = False  # one of its updates is in the folder already

    @property
    def name(self) -> str:
        return os.path.basename(self.path)


@dataclass
class Report:
    packages: list[Package] = field(default_factory=list)  # checked
    no_mod_id: list[str] = field(default_factory=list)
    not_found: list[str] = field(default_factory=list)  # MD5 lookup found no one mod
    mod_not_found: list[str] = field(default_factory=list)  # Nexus: 403 or 404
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
def find_updates(file_id: int, page: ModFiles) -> list[ModFile]:
    """The files that replace this one: the last file that can still be
    downloaded on each way the update history leads from it. More than one
    when the author marked a file as replaced by several, or when the
    history ends outside main while the page has a main file the history
    never reaches, uploaded after that end: the history broke off, so that
    main file is a choice too. The user picks then, nothing is guessed. A
    file that is itself old may also lead to another old one, as in MO2.
    Oldest upload first."""
    after: dict[int, set[int]] = {}
    for u in page.updates:
        after.setdefault(u.old_file_id, set()).add(u.new_file_id)

    def reach(start: int) -> set[int]:
        """Every file the history leads to from start, but never back to
        the package's own file."""
        seen, todo = set(), [start]
        while todo:
            for n in after.get(todo.pop(), ()):
                if n not in seen and n != file_id:
                    seen.add(n)
                    todo.append(n)
        return seen
    by_id = {f.file_id: f for f in page.files}
    later = {i: by_id[i] for i in reach(file_id) if i in by_id}

    def last(fits) -> list[ModFile]:
        """The files that fit with none that fit after them."""
        fit = [f for f in later.values() if fits(f)]
        ends = [f for f in fit if not any(
            i != f.file_id and i in later and fits(later[i]) for i in reach(f.file_id))]
        if fit and not ends:  # files that replace each other: the latest
            ends = [max(fit, key=lambda f: (f.uploaded, f.file_id))]
        return sorted(ends, key=lambda f: (f.uploaded, f.file_id))
    if ends := last(lambda f: f.category_id in ACTIVE):
        if off_main := [f for f in ends if f.category_id != MAIN]:
            since = min(f.uploaded for f in off_main)
            ends += [f for f in page.files if f.category_id == MAIN
                     and f.file_id != file_id and f.file_id not in later
                     and f.uploaded > since]
            ends.sort(key=lambda f: (f.uploaded, f.file_id))
        return ends
    own = by_id.get(file_id)
    if own is None or own.category_id not in ACTIVE:
        return last(lambda f: f.category_id != REMOVED)
    return []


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


class ModNotFound(Exception):
    """Nexus answered a mod page with 403 or 404: hidden, removed or never
    there."""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _entry(pkg: Package, page: ModFiles) -> dict:
    own = next((f for f in page.files if f.file_id == pkg.file_id), None)
    data = {
        "mod_id": pkg.mod_id,
        "file_id": pkg.file_id,
        "version": own.version if own else "",
        "category_id": own.category_id if own else 0,
        "size": os.path.getsize(pkg.path),
        "identified_by": pkg.identified_by,
        "checked": _now(),
    }
    if pkg.md5:
        data["md5"] = pkg.md5

    def newer(f: ModFile) -> dict:
        return {"file_id": f.file_id, "file_name": f.file_name, "version": f.version}
    if len(pkg.updates) == 1:
        data["update"] = newer(pkg.updates[0])
    elif pkg.updates:  # the user picks when downloading
        data["choices"] = [newer(f) for f in pkg.updates]
    elif pkg.maybe:
        data["maybe"] = [newer(f) for f in pkg.maybe]
    return data


def _check_page(client: NexusClient, game: str, packages: list[Package],
                names: set[str], results: Results) -> None:
    """Check all packages that come from one mod page. If Nexus reports the
    mod not found, notes that in their entries and raises ModNotFound."""
    try:
        page = client.mod_files(game, packages[0].mod_id)
    except NexusAPIError as e:
        if e.status not in MOD_NOT_FOUND:
            raise
        for pkg in packages:
            results.put(pkg.name, {"mod_id": pkg.mod_id, "size": os.path.getsize(pkg.path),
                                   "not_found": True, "checked": _now()})
        raise ModNotFound(e.status) from e
    for pkg in packages:
        identify(client, game, pkg, page, results.packages.get(pkg.name))
    have = {p.file_id for p in packages if p.file_id}

    def present(f: ModFile) -> bool:
        return f.file_id in have or _name_key(f.file_name) in names
    for pkg in packages:
        if not pkg.file_id:
            continue
        pkg.updates = find_updates(pkg.file_id, page)
        if not pkg.updates:
            pkg.maybe = [f for f in find_maybe(pkg.file_id, page) if not present(f)]
        else:  # saved even if one is here already: Download Update may
            # get it again; Wrye Bash shows no arrow then
            pkg.has_update = any(map(present, pkg.updates))
        results.put(pkg.name, _entry(pkg, page))


def check_folder(client: NexusClient, folder: str, game: str,
                 packages: list[tuple[str, int]] | None = None,
                 progress=None) -> Report:
    """Check archives directly in the folder. A page that fails does not
    stop the others; a used-up rate limit, a refused API key or a lost
    connection does.

    packages: (archive name, mod ID or 0) of each archive to check, as Wrye
    Bash sends them; one without a mod ID is looked up by its MD5. Without
    packages, every archive is checked by the mod ID in its name, and one
    without is left out - never hashed.
    progress: called as progress(done, total, name) before each step: an
    MD5 lookup or a mod page, named by its first archive."""
    report = Report()
    pages: dict[int, list[Package]] = {}
    lookups: list[Package] = []
    with os.scandir(folder) as entries:
        sizes = {e.name: e.stat().st_size for e in entries if e.is_file()
                 and e.name.lower().endswith(ARCHIVE_EXTS)}
    results = Results(folder, game, sizes)
    names = {key for name in sizes
             for key in (_name_key(name), _name_key(strip_copy_suffix(name)))}
    if packages is None:
        packages = []
        for name in sorted(sizes, key=str.lower):
            if mod_id := mod_id_from_name(name):
                packages.append((name, mod_id))
            else:
                report.no_mod_id.append(name)
    on_disk = {name.lower(): name for name in sizes}
    seen = set()
    for wanted, mod_id in packages:
        if (name := on_disk.get(wanted.lower())) is None:
            report.not_checked.append((wanted, "Not in Bash Installers"))
            continue
        if name in seen:
            continue
        seen.add(name)
        path = os.path.join(folder, name)
        if mod_id:
            pages.setdefault(mod_id, []).append(Package(path, mod_id))
        else:
            known = results.packages.get(name) or {}
            lookups.append(Package(path, 0, md5=known.get("md5", "")))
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
        for group in pages.values():
            tell(group[0].name)
            try:
                why = attempt(lambda: _check_page(client, game, group, names, results))
            except ModNotFound:
                report.mod_not_found += [p.name for p in group]
            else:
                if why:
                    report.not_checked += [(p.name, why) for p in group]
                else:
                    report.packages += group
            results.save_if_due()
    finally:
        results.save()
    return report


# -- Command line --
def _print_report(report: Report) -> None:
    groups = {"update": [], "choices": [], "maybe": [], "current": [], "unidentified": []}
    for p in report.packages:
        if not p.file_id:
            groups["unidentified"].append(p.name)
        elif p.updates and not p.has_update:
            groups["update" if len(p.updates) == 1 else "choices"].append(
                "\n      -> ".join([p.name, *(f.file_name for f in p.updates)]))
        elif p.maybe:
            groups["maybe"].append("\n      ?  ".join([p.name, *(f.file_name for f in p.maybe)]))
        else:
            groups["current"].append(p.name)
    for title, lines in (
            ("Update available", groups["update"]),
            ("More than one update - you choose when downloading", groups["choices"]),
            ("Newer file, not marked as an update", groups["maybe"]),
            ("No newer file", groups["current"]),
            ("Not identified", groups["unidentified"]),
            ("No mod ID in the name", report.no_mod_id),
            ("Not found on Nexus by MD5", report.not_found),
            ("Nexus reports mod not found", report.mod_not_found),
            ("Not checked", [f"{n}: {why}" for n, why in report.not_checked])):
        print(f"{title}: {len(lines)}")
        for line in lines:
            print(f"  {line}")


def main(args: list[str]) -> int:
    """--check-updates <folder> <game>, for people: checks every archive with
    a mod ID in its name and prints what it found. Returns 0 if everything
    was checked, 1 if not, 2 if it can't start."""
    if sys.stdout is not None:  # None in the windowed executable
        sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(
        prog="--check-updates", description="Check a folder's archives for "
        "newer files on Nexus and write what is found to wbnexus.json there.")
    parser.add_argument("folder")
    parser.add_argument("game", help="Nexus game domain, e.g. skyrimspecialedition")
    try:
        opts = parser.parse_args(args)
    except SystemExit:
        return 2
    if not os.path.isdir(opts.folder):
        print(f"Not a folder: {opts.folder}")
        return 2
    cfg = Config.load()
    if not cfg.api_key:
        print("No Nexus API key is set.")
        return 2
    try:
        report = check_folder(NexusClient(cfg.api_key), opts.folder, opts.game)
    except OSError as e:  # can't list the folder or write the results
        print(f"Check failed: {e}")
        return 1
    _print_report(report)
    return 1 if report.not_checked else 0


def _is_mod_id(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def parse_request(data: bytes) -> tuple[str, str, list[tuple[str, int]]]:
    """Read a --check-list request: {"folder": ..., "game": ..., "packages":
    [{"name": archive name, "mod_id": number, 0 or left out}, ...]}. Raises
    ValueError if it is not one."""
    req = json.loads(data.decode("utf-8"))
    if not isinstance(req, dict):
        raise ValueError("not a JSON object")
    folder, game, packages = req.get("folder"), req.get("game"), req.get("packages")
    if not isinstance(folder, str) or not isinstance(game, str) or not game:
        raise ValueError("folder and game must be text")
    if not isinstance(packages, list):
        raise ValueError("packages must be a list")
    wanted = []
    for pkg in packages:
        if not isinstance(pkg, dict):
            raise ValueError(f"bad package: {pkg!r}")
        name, mod_id = pkg.get("name"), pkg.get("mod_id", 0)
        if not isinstance(name, str) or not name or not _is_mod_id(mod_id):
            raise ValueError(f"bad package: {pkg!r}")
        wanted.append((name, mod_id))
    return folder, game, wanted


def report_dict(report: Report) -> dict:
    """The report as --check-list sends it: archive names by outcome."""
    return {
        "checked": [p.name for p in report.packages if p.file_id],
        "unidentified": [p.name for p in report.packages if not p.file_id],
        "no_md5_match": report.not_found,
        "mod_not_found": report.mod_not_found,
        "no_mod_id": report.no_mod_id,
        "not_checked": [[n, why] for n, why in report.not_checked],
    }


def main_list() -> int:
    """--check-list, for Wrye Bash: reads a request (parse_request) on
    standard input, checks the packages it lists and answers with one JSON
    object per line on standard output - {"type": "progress", "done",
    "total", "name"} before each step, then {"type": "result", ...} with
    report_dict, or {"type": "error", "message"} if it can't. Returns 0 if
    everything was checked, 1 if not, 2 if it can't start."""
    out = sys.stdout
    if out is None or sys.stdin is None:  # the windowed executable, run without pipes
        return 2

    def send(**msg) -> None:
        out.write(json.dumps(msg) + "\n")  # ASCII only: read the same in any encoding
        out.flush()

    def fail(message: str, code: int = 2) -> int:
        send(type="error", message=message)
        return code
    try:
        folder, game, packages = parse_request(sys.stdin.buffer.read())
    except ValueError as e:
        return fail(f"Bad request: {e}")
    if not os.path.isdir(folder):
        return fail(f"Not a folder: {folder}")
    cfg = Config.load()
    if not cfg.api_key:
        return fail("No Nexus API key is set.")
    try:
        report = check_folder(
            NexusClient(cfg.api_key), folder, game, packages,
            progress=lambda done, total, name: send(
                type="progress", done=done, total=total, name=name))
    except OSError as e:  # can't list the folder or write the results
        return fail(f"Check failed: {e}", 1)
    send(type="result", **report_dict(report))
    return 1 if report.not_checked else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
