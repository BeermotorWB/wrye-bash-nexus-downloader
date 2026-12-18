"""Update check: identifying packages, update chains, question marks, the
results file. All names and IDs are made up."""
import hashlib
import json
import os

import pytest

import updates
from tests.conftest import reply
from tests.test_nexus_client import client_for, rate_headers

GAME = "examplegame"
V1 = "Example Mod-111-1-0-1600000001.7z"
V2 = "Example Mod-111-2-0-1600000002.7z"
V3 = "Example Mod 111 3.0 2026-08-27T16-52Z abc123.7z"


def mod_file(file_id, name, version, category=1, uploaded=None):
    return {"file_id": file_id, "file_name": name, "version": version,
            "category_id": category, "uploaded_timestamp": uploaded or file_id}


def replaced(old_id, old_name, new_id, new_name):
    return {"old_file_id": old_id, "old_file_name": old_name, "new_file_id": new_id,
            "new_file_name": new_name, "uploaded_timestamp": new_id}


@pytest.fixture
def check(http_server, tmp_path):
    """check(pages, archives, md5s) -> (report, server). pages: mod ID ->
    files.json content, or an HTTP status to fail with."""
    def run(pages, archives, md5s=None, headers=None):
        for name in archives:
            (tmp_path / name).write_bytes(name.encode())

        def handler(req):
            parts = req.path.removesuffix(".json").split("/")
            if "md5_search" in parts:
                found = (md5s or {}).get(parts[-1])
                body = [{"mod": {"mod_id": m}, "file_details": {"file_id": f}}
                        for m, f in found or []]
                reply(req, 200 if found else 404, json.dumps(body).encode())
                return
            page = pages[int(parts[5])]
            if isinstance(page, int):
                reply(req, page, headers=headers)
            else:
                reply(req, body=json.dumps(page).encode(), headers=headers)
        srv, url = http_server(handler)
        return updates.check_folder(client_for(url), str(tmp_path), GAME), srv
    return run


def meta(tmp_path, name):
    return results(tmp_path)["packages"][name]


def results(tmp_path):
    return json.loads((tmp_path / updates.RESULTS_NAME).read_text(encoding="utf-8"))


@pytest.mark.parametrize("name, want", [
    ("Example Mod-111-1-0-1600000001.7z", 111),
    ("Example Mod-111-1-0-1600000001 (1).7z", 111),
    ("Example 2020 Mod 111 2 2026-07-24T11-59Z abc123.zip", 111),
    ("Example Mod 111 3.1-Fix2 2026-07-09T16-10Z abc123-3-1-Fix2 (2).rar", 111),
    ("ExampleMod-PR2.7z", 0),
    ("Example Mod.7z", 0),
])
def test_mod_id_from_name(name, want):
    assert updates.mod_id_from_name(name) == want


def test_follows_chain_to_its_end(check, tmp_path):
    page = {"files": [mod_file(1, V1, "1.0", 4), mod_file(2, V2, "2.0", 4),
                      mod_file(3, V3, "3.0")],
            "file_updates": [replaced(1, V1, 2, V2), replaced(2, V2, 3, V3)]}
    check({111: page}, [V1])
    data = meta(tmp_path, V1)
    assert data["file_id"] == 1 and data["identified_by"] == "name"
    assert data["update"] == {"file_id": 3, "file_name": V3, "version": "3.0"}
    assert "maybe" not in data and "md5" not in data
    assert data["size"] == os.path.getsize(tmp_path / V1)


def test_chain_loop_ends(check):
    page = {"files": [mod_file(1, V1, "1.0"), mod_file(2, V2, "2.0")],
            "file_updates": [replaced(1, V1, 2, V2), replaced(2, V2, 1, V1)]}
    report, _ = check({111: page}, [V1])
    assert report.packages[0].update.file_id == 2


def test_withdrawn_update_is_skipped(check):
    """The author archived the replacement: not an update for a current file."""
    page = {"files": [mod_file(1, V1, "1.0"), mod_file(2, V2, "2.0", 7)],
            "file_updates": [replaced(1, V1, 2, V2)]}
    report, _ = check({111: page}, [V1])
    assert report.packages[0].update is None and not report.packages[0].maybe


def test_file_only_in_update_history(check):
    page = {"files": [mod_file(2, V2, "2.0")], "file_updates": [replaced(1, V1, 2, V2)]}
    report, _ = check({111: page}, [V1])
    assert (report.packages[0].file_id, report.packages[0].update.file_id) == (1, 2)


def test_update_already_in_folder(check, tmp_path):
    page = {"files": [mod_file(1, V1, "1.0"), mod_file(2, V2, "2.0")],
            "file_updates": [replaced(1, V1, 2, V2)]}
    _, srv = check({111: page}, [V1, V2])
    assert "update" not in meta(tmp_path, V1) and "maybe" not in meta(tmp_path, V1)
    assert len(srv.requests) == 1  # one call per mod page


@pytest.mark.parametrize("own_category, new, want", [
    (1, mod_file(2, V2, "2.0", 1), [2]),
    (4, mod_file(2, V2, "2.0", 1), [2]),  # moved to old: main counts
    (1, mod_file(2, V2, "2.0", 3), []),   # another category
    (1, mod_file(2, V2, "1.0", 1), []),   # same version
    (1, mod_file(2, V2, "0.9", 1, uploaded=-5), []),  # uploaded earlier
], ids=["same category", "own is old", "other category", "same version", "earlier"])
def test_question_mark(check, own_category, new, want):
    page = {"files": [mod_file(1, V1, "1.0", own_category), new], "file_updates": []}
    report, _ = check({111: page}, [V1])
    assert report.packages[0].update is None
    assert [f.file_id for f in report.packages[0].maybe] == want


@pytest.mark.parametrize("name", [
    "My Example-111-1-0-1600000001.7z",                     # renamed
    "Example Mod-111-1-0-1600000001.zip",                   # repacked
    "My Example 111 3.0 2026-08-27T16-52Z abc123.zip",      # both, new format
    "My Example 111 3.0 2026-08-27T16-52Z abc123 (1).7z",
])
def test_identified_by_name_ending(check, name):
    page = {"files": [mod_file(1, V1, "1.0"), mod_file(2, V2, "2.0"), mod_file(3, V3, "3.0")],
            "file_updates": []}
    report, srv = check({111: page}, [name])
    pkg = report.packages[0]
    assert (pkg.file_id, pkg.identified_by) == (3 if "abc123" in name else 1, "name")
    assert len(srv.requests) == 1  # no MD5 lookup


def test_name_ending_in_update_history(check):
    page = {"files": [mod_file(2, V2, "2.0")], "file_updates": [replaced(1, V1, 2, V2)]}
    report, _ = check({111: page}, ["My Example-111-1-0-1600000001.7z"])
    assert (report.packages[0].file_id, report.packages[0].update.file_id) == (1, 2)


@pytest.mark.parametrize("name, files", [
    # two files share the ending
    ("My Example-111-1-0-1600000001.7z",
     [mod_file(1, V1, "1.0"), mod_file(2, "Other File-111-1-0-1600000001.7z", "1.0")]),
    # the code is case sensitive
    ("My Example 111 3.0 2026-08-27T16-52Z ABC123.7z", [mod_file(3, V3, "3.0")]),
    # no upload time: a version is not an ending
    ("My Example-111-1-0.7z", [mod_file(1, "Example Mod-111-1-0.zip", "1.0")]),
], ids=["shared ending", "other case", "no ending"])
def test_unsure_name_ending_is_not_used(check, name, files):
    report, _ = check({111: {"files": files, "file_updates": []}}, [name])
    assert report.packages[0].file_id == 0


def test_identified_by_md5(check, tmp_path):
    name = "Renamed-111-1.7z"
    md5 = hashlib.md5(name.encode()).hexdigest()
    page = {"files": [mod_file(1, V1, "1.0")], "file_updates": []}
    check({111: page}, [name], {md5: [(999, 7), (111, 1)]})  # 999: another mod
    data = meta(tmp_path, name)
    assert (data["file_id"], data["identified_by"], data["md5"]) == (1, "md5", md5)


def test_not_identified_writes_nothing(check, tmp_path):
    name = "Renamed-111-1.7z"
    report, _ = check({111: {"files": [mod_file(1, V1, "1.0")], "file_updates": []}}, [name])
    assert report.packages[0].file_id == 0
    assert not (tmp_path / updates.RESULTS_NAME).exists()


def test_second_check_does_not_hash_again(check, tmp_path, monkeypatch):
    name = "Renamed-111-1.7z"
    md5 = hashlib.md5(name.encode()).hexdigest()
    page = {"files": [mod_file(1, V1, "1.0")], "file_updates": []}
    check({111: page}, [name], {md5: [(111, 1)]})
    monkeypatch.setattr(updates, "file_md5", lambda path: pytest.fail("hashed again"))
    check({111: page}, [name])
    assert meta(tmp_path, name)["identified_by"] == "md5"


def test_one_results_file(check, tmp_path):
    other = "Other Mod-222-1-0-1600000001.7z"
    pages = {111: {"files": [mod_file(1, V1, "1.0")], "file_updates": []},
             222: {"files": [mod_file(5, other, "1.0")], "file_updates": []}}
    check(pages, [V1, other])
    data = results(tmp_path)
    assert (data["format"], data["game_domain"]) == (1, GAME)
    assert set(data["packages"]) == {V1, other}
    assert sorted(os.listdir(tmp_path)) == sorted([V1, other, updates.RESULTS_NAME])


def test_later_check_keeps_only_valid_entries(check, tmp_path):
    """Entries of deleted archives go, those of pages that fail stay."""
    other = "Other Mod-222-1-0-1600000001.7z"
    pages = {111: {"files": [mod_file(1, V1, "1.0"), mod_file(2, V2, "2.0")],
                   "file_updates": []},
             222: {"files": [mod_file(5, other, "1.0")], "file_updates": []}}
    check(pages, [V1, V2, other])
    (tmp_path / V2).unlink()
    check({**pages, 222: 403}, [])
    assert set(results(tmp_path)["packages"]) == {V1, other}


@pytest.mark.parametrize("content", [
    "not json", "[]", '{"format": 2}',
    '{"format": 1, "game_domain": "othergame", "packages": {"a.7z": {"size": 4}}}',
    '{"format": 1, "game_domain": "examplegame", "packages": {"a.7z": {"size": 5}}}',
    '{"format": 1, "game_domain": "examplegame", "packages": {"a.7z": 1}}',
], ids=["broken", "not a dict", "format", "game", "size", "entry"])
def test_unusable_results_are_ignored(tmp_path, content):
    (tmp_path / updates.RESULTS_NAME).write_text(content, encoding="utf-8")
    assert updates.Results(str(tmp_path), GAME, {"a.7z": 4}).packages == {}


def test_results_survive_an_interrupted_check(check, tmp_path, monkeypatch):
    other = "Other Mod-222-1-0-1600000001.7z"
    page = {"files": [mod_file(1, V1, "1.0")], "file_updates": []}
    real = updates._check_page

    def interrupt(client, game, packages, *rest):
        if packages[0].mod_id == 222:
            raise KeyboardInterrupt
        real(client, game, packages, *rest)
    monkeypatch.setattr(updates, "_check_page", interrupt)
    with pytest.raises(KeyboardInterrupt):
        check({111: page}, [V1, other])
    assert set(results(tmp_path)["packages"]) == {V1}


def test_failed_page_does_not_stop_the_rest(check):
    other = "Other Mod-222-1-0-1600000001.7z"
    page = {"files": [mod_file(5, other, "1.0")], "file_updates": []}
    report, _ = check({111: 403, 222: page}, [V1, other, "No ID.7z"])
    assert [n for n, _ in report.not_checked] == [V1]
    assert [p.name for p in report.packages] == [other]
    assert report.no_mod_id == ["No ID.7z"]


def test_rate_limit_stops_the_check(check):
    other = "Other Mod-222-1-0-1600000001.7z"
    report, srv = check({111: 429, 222: 429}, [V1, other], headers=rate_headers("0", "0"))
    assert [n for n, _ in report.not_checked] == [V1, other]
    assert len(srv.requests) == 1
