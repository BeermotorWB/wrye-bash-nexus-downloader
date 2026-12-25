"""Update check: identifying packages, update chains, question marks, the
results file. All names and IDs are made up."""
import hashlib
import io
import json
import os
import sys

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
    def run(pages, archives, md5s=None, headers=None, **kwargs):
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
        return updates.check_folder(client_for(url), str(tmp_path), GAME,
                                    **kwargs), srv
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
    assert [f.file_id for f in report.packages[0].updates] == [2]


def test_withdrawn_update_is_skipped(check):
    """The author archived the replacement: not an update for a current file."""
    page = {"files": [mod_file(1, V1, "1.0"), mod_file(2, V2, "2.0", 7)],
            "file_updates": [replaced(1, V1, 2, V2)]}
    report, _ = check({111: page}, [V1])
    assert not report.packages[0].updates and not report.packages[0].maybe


def test_file_only_in_update_history(check):
    page = {"files": [mod_file(2, V2, "2.0")], "file_updates": [replaced(1, V1, 2, V2)]}
    report, _ = check({111: page}, [V1])
    assert (report.packages[0].file_id, report.packages[0].updates[0].file_id) == (1, 2)


def test_update_already_in_folder(check, tmp_path):
    page = {"files": [mod_file(1, V1, "1.0"), mod_file(2, V2, "2.0")],
            "file_updates": [replaced(1, V1, 2, V2)]}
    report, srv = check({111: page}, [V1, V2])
    # still saved, for Download Update; Wrye Bash shows no arrow for it
    assert meta(tmp_path, V1)["update"]["file_id"] == 2
    assert "maybe" not in meta(tmp_path, V1)
    assert [p.has_update for p in report.packages if p.name == V1] == [True]
    assert len(srv.requests) == 1  # one call per mod page


V3B = "Example Mod 111 3.0 Variant 2026-08-27T16-53Z abc124.7z"


def test_file_replaced_by_two_lists_both(check, tmp_path):
    """The author marked one file as replaced by two: the user picks."""
    page = {"files": [mod_file(1, V1, "1.0", 4), mod_file(2, V2, "2.0", 4),
                      mod_file(3, V3, "3.0"), mod_file(4, V3B, "3.0")],
            "file_updates": [replaced(1, V1, 2, V2), replaced(2, V2, 3, V3),
                             replaced(2, V2, 4, V3B)]}
    check({111: page}, [V1])
    data = meta(tmp_path, V1)
    assert "update" not in data and "maybe" not in data
    assert data["choices"] == [{"file_id": 3, "file_name": V3, "version": "3.0"},
                               {"file_id": 4, "file_name": V3B, "version": "3.0"}]


def test_two_ways_to_one_file_is_one_update(check, tmp_path):
    page = {"files": [mod_file(1, V1, "1.0", 4), mod_file(2, V2, "2.0", 4),
                      mod_file(3, V3, "3.0")],
            "file_updates": [replaced(1, V1, 2, V2), replaced(2, V2, 3, V3),
                             replaced(1, V1, 3, V3)]}
    check({111: page}, [V1])
    assert meta(tmp_path, V1)["update"]["file_id"] == 3


def test_withdrawn_choice_is_left_out(check, tmp_path):
    page = {"files": [mod_file(1, V1, "1.0", 4), mod_file(3, V3, "3.0"),
                      mod_file(4, V3B, "3.0", 6)],
            "file_updates": [replaced(1, V1, 3, V3), replaced(1, V1, 4, V3B)]}
    check({111: page}, [V1])
    assert meta(tmp_path, V1)["update"]["file_id"] == 3


def test_old_file_on_one_way_is_not_a_choice(check, tmp_path):
    """One way ends at a file moved to old versions; the other at a current
    file. Only the current one is an update."""
    page = {"files": [mod_file(1, V1, "1.0", 4), mod_file(2, V2, "2.0", 4),
                      mod_file(3, V3, "3.0")],
            "file_updates": [replaced(1, V1, 2, V2), replaced(1, V1, 3, V3)]}
    check({111: page}, [V1])
    assert meta(tmp_path, V1)["update"]["file_id"] == 3


V4 = "Example Mod 111 4.0 2026-09-01T10-00Z abc125.7z"


@pytest.mark.parametrize("category", [2, 3, 5])
def test_history_ending_outside_main_offers_the_main_file(check, tmp_path,
                                                          category):
    """The history ends at a variant outside main; the line goes on in a main
    file it never reaches, uploaded later: the user picks."""
    page = {"files": [mod_file(1, V1, "1.0", 4), mod_file(2, V2, "2.0", 4),
                      mod_file(3, V3B, "3.0", category), mod_file(5, V4, "4.0")],
            "file_updates": [replaced(1, V1, 2, V2), replaced(2, V2, 3, V3B)]}
    check({111: page}, [V1])
    data = meta(tmp_path, V1)
    assert "update" not in data and "maybe" not in data
    assert data["choices"] == [{"file_id": 3, "file_name": V3B, "version": "3.0"},
                               {"file_id": 5, "file_name": V4, "version": "4.0"}]


def test_main_file_older_than_the_end_is_not_a_choice(check, tmp_path):
    page = {"files": [mod_file(1, V1, "1.0", 4), mod_file(2, V4, "4.0", 1, 5),
                      mod_file(3, V3B, "3.0", 5, 10)],
            "file_updates": [replaced(1, V1, 3, V3B)]}
    check({111: page}, [V1])
    data = meta(tmp_path, V1)
    assert data["update"]["file_id"] == 3 and "choices" not in data


def test_history_ending_in_main_is_trusted(check, tmp_path):
    """Another main file uploaded later does not question a history that
    ends in main."""
    page = {"files": [mod_file(1, V1, "1.0", 4), mod_file(3, V3, "3.0"),
                      mod_file(5, V4, "4.0")],
            "file_updates": [replaced(1, V1, 3, V3)]}
    check({111: page}, [V1])
    data = meta(tmp_path, V1)
    assert data["update"]["file_id"] == 3 and "choices" not in data


def test_main_file_the_history_passed_is_not_a_choice(check, tmp_path):
    """A main file the history leads through, to a later file outside main,
    was replaced by it."""
    page = {"files": [mod_file(1, V1, "1.0", 4), mod_file(2, V2, "2.0", 1),
                      mod_file(3, V3B, "3.0", 5)],
            "file_updates": [replaced(1, V1, 2, V2), replaced(2, V2, 3, V3B)]}
    check({111: page}, [V1])
    data = meta(tmp_path, V1)
    assert data["update"]["file_id"] == 3 and "choices" not in data


def test_main_file_past_the_history_already_in_folder(check, tmp_path):
    page = {"files": [mod_file(1, V1, "1.0", 4), mod_file(3, V3B, "3.0", 5),
                      mod_file(5, V4, "4.0")],
            "file_updates": [replaced(1, V1, 3, V3B)]}
    check({111: page}, [V1, V4])
    assert [c["file_id"] for c in meta(tmp_path, V1)["choices"]] == [3, 5]


def test_choice_already_in_folder(check, tmp_path):
    page = {"files": [mod_file(1, V1, "1.0", 4), mod_file(3, V3, "3.0"),
                      mod_file(4, V3B, "3.0")],
            "file_updates": [replaced(1, V1, 3, V3), replaced(1, V1, 4, V3B)]}
    check({111: page}, [V1, V3B])
    data = meta(tmp_path, V1)
    assert [c["file_id"] for c in data["choices"]] == [3, 4] and "maybe" not in data


def test_two_lines_that_replace_each_other(check, tmp_path):
    """Each new pair of files marked as replacing both of the last pair, 30
    times over: two choices, found without trying every way through."""
    files, updates = [mod_file(1, V1, "1.0", 4)], []
    prev = [1]
    for n in range(1, 31):
        pair = [n * 10, n * 10 + 1]
        files += [mod_file(i, f"Example Mod {i}.7z", str(n), 1 if n == 30 else 4)
                  for i in pair]
        updates += [replaced(o, "old", i, f"Example Mod {i}.7z") for o in prev for i in pair]
        prev = pair
    check({111: {"files": files, "file_updates": updates}}, [V1])
    assert [c["file_id"] for c in meta(tmp_path, V1)["choices"]] == [300, 301]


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
    assert not report.packages[0].updates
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
    assert (report.packages[0].file_id, report.packages[0].updates[0].file_id) == (1, 2)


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
    report, _ = check({111: 500, 222: page}, [V1, other, "No ID.7z"])
    assert [n for n, _ in report.not_checked] == [V1]
    assert [p.name for p in report.packages] == [other]
    assert report.no_mod_id == ["No ID.7z"]


def test_rate_limit_stops_the_check(check):
    other = "Other Mod-222-1-0-1600000001.7z"
    report, srv = check({111: 429, 222: 429}, [V1, other], headers=rate_headers("0", "0"))
    assert [n for n, _ in report.not_checked] == [V1, other]
    assert len(srv.requests) == 1


@pytest.mark.parametrize("status", [403, 404])
def test_mod_not_found_is_reported_apart(check, tmp_path, status):
    other = "Other Mod-222-1-0-1600000001.7z"
    page = {"files": [mod_file(5, other, "1.0")], "file_updates": []}
    report, _ = check({111: status, 222: page}, [V1, other])
    assert report.mod_not_found == [V1]
    assert report.not_checked == []
    assert [p.name for p in report.packages] == [other]
    data = meta(tmp_path, V1)
    assert (data["mod_id"], data["not_found"]) == (111, True)


def test_mod_not_found_drops_an_old_update(check, tmp_path):
    page = {"files": [mod_file(1, V1, "1.0"), mod_file(2, V2, "2.0")],
            "file_updates": [replaced(1, V1, 2, V2)]}
    check({111: page}, [V1])
    assert "update" in meta(tmp_path, V1)
    check({111: 404}, [V1])
    assert "update" not in meta(tmp_path, V1)


# -- Lists of packages (--check-list) --
def md5_paths(srv):
    return [r.path for r in srv.requests if "md5_search" in r.path]


def test_listed_mod_id_comes_before_the_name(check, tmp_path):
    # V1's name says 111; Wrye Bash knows 222 for it
    page = {"files": [mod_file(5, V1, "1.0")], "file_updates": []}
    report, srv = check({222: page}, [V1], packages=[(V1, 222)])
    assert meta(tmp_path, V1)["mod_id"] == 222
    assert [r.path.split("/")[5] for r in srv.requests] == ["222"]


def test_listed_name_ignores_case(check, tmp_path):
    name = "Some Mod.7z"
    page = {"files": [mod_file(5, name, "1.0")], "file_updates": []}
    report, _ = check({111: page}, [name], packages=[("some mod.7z", 111)])
    assert [p.name for p in report.packages] == [name]
    assert meta(tmp_path, name)["file_id"] == 5


def test_checks_only_the_listed_archives(check, tmp_path):
    other = "Other Mod-222-1-0-1600000001.7z"
    page = {"files": [mod_file(1, V1, "1.0")], "file_updates": []}
    report, srv = check({111: page}, [V1, other], packages=[(V1, 111)])
    assert [p.name for p in report.packages] == [V1]
    assert set(results(tmp_path)["packages"]) == {V1}
    assert len(srv.requests) == 1


def test_list_keeps_what_others_had(check, tmp_path):
    other = "Other Mod-222-1-0-1600000001.7z"
    pages = {111: {"files": [mod_file(1, V1, "1.0")], "file_updates": []},
             222: {"files": [mod_file(5, other, "1.0")], "file_updates": []}}
    check(pages, [V1, other])
    check(pages, [V1, other], packages=[(other, 222)])
    assert set(results(tmp_path)["packages"]) == {V1, other}


def test_listed_without_mod_id_is_found_by_md5(check, tmp_path):
    name = "Renamed.7z"
    md5 = hashlib.md5(name.encode()).hexdigest()
    page = {"files": [mod_file(1, V1, "1.0")], "file_updates": []}
    report, srv = check({111: page}, [name], {md5: [(111, 1)]}, packages=[(name, 0)])
    data = meta(tmp_path, name)
    assert (data["mod_id"], data["file_id"], data["identified_by"]) == (111, 1, "md5")
    assert len(md5_paths(srv)) == 1  # not searched again to find the file


def test_md5_of_two_mods_is_not_guessed(check, tmp_path):
    name = "Renamed.7z"
    md5 = hashlib.md5(name.encode()).hexdigest()
    report, _ = check({}, [name], {md5: [(111, 1), (222, 3)]}, packages=[(name, 0)])
    assert report.not_found == [name]
    assert not (tmp_path / updates.RESULTS_NAME).exists()


def test_md5_not_on_nexus(check, tmp_path):
    report, _ = check({}, ["Renamed.7z"], packages=[("Renamed.7z", 0)])
    assert report.not_found == ["Renamed.7z"]


def test_progress_tells_each_page(check):
    other = "Other Mod-222-1-0-1600000001.7z"
    pages = {111: {"files": [mod_file(1, V1, "1.0")], "file_updates": []},
             222: {"files": [mod_file(5, other, "1.0")], "file_updates": []}}
    told = []
    check(pages, [V1, other], progress=lambda *a: told.append(a))
    assert told == [(1, 2, V1), (2, 2, other)]


def test_progress_counts_md5_lookups(check):
    name = "Renamed.7z"
    md5 = hashlib.md5(name.encode()).hexdigest()
    page = {"files": [mod_file(1, V1, "1.0")], "file_updates": []}
    told = []
    check({111: page}, [name], {md5: [(111, 1)]}, packages=[(name, 0)],
          progress=lambda *a: told.append(a))
    assert told == [(1, 1, name), (2, 2, name)]


def test_listed_archive_not_in_the_folder(check):
    report, srv = check({}, [V1], packages=[("Gone.7z", 111)])
    assert report.not_checked == [("Gone.7z", "Not in Bash Installers")]
    assert srv.requests == []


def test_listed_twice_is_checked_once(check):
    page = {"files": [mod_file(1, V1, "1.0")], "file_updates": []}
    report, _ = check({111: page}, [V1], packages=[(V1, 111), (V1, 111)])
    assert [p.name for p in report.packages] == [V1]


def test_whole_folder_check_never_hashes_names_without_id(check, monkeypatch):
    monkeypatch.setattr(updates, "file_md5", lambda path: pytest.fail("hashed"))
    report, srv = check({}, ["Renamed.7z"])
    assert report.no_mod_id == ["Renamed.7z"]
    assert srv.requests == []


def request(**kwargs):
    req = {"folder": "C:/x", "game": GAME, "packages": []}
    req.update(kwargs)
    return json.dumps(req).encode()


def test_parse_request():
    data = request(packages=[{"name": V1, "mod_id": 111}, {"name": "Renamed.7z"},
                             {"name": "Zero.7z", "mod_id": 0}])
    assert updates.parse_request(data) == ("C:/x", GAME, [
        (V1, 111), ("Renamed.7z", 0), ("Zero.7z", 0)])


@pytest.mark.parametrize("data", [
    b"not json", b"[1, 2]", b"\xff\xfe",
    request(game=""), request(folder=3), request(packages={}),
    request(packages=["A.7z"]), request(packages=[{"mod_id": 1}]),
    request(packages=[{"name": "A.7z", "mod_id": -1}]),
    request(packages=[{"name": "A.7z", "mod_id": "1"}]),
    request(packages=[{"name": "A.7z", "mod_id": True}]),
])
def test_parse_request_refuses_a_bad_one(data):
    with pytest.raises(ValueError):
        updates.parse_request(data)


@pytest.fixture
def run_list(http_server, tmp_path, monkeypatch, capsys):
    """run_list(request bytes, pages) -> (exit code, messages sent)."""
    def run(data, pages=None):
        def handler(req):
            page = (pages or {})[int(req.path.removesuffix(".json").split("/")[5])]
            reply(req, body=json.dumps(page).encode())
        _srv, url = http_server(handler)
        monkeypatch.setattr(updates.Config, "load", lambda: type("C", (), {"api_key": "k"})())
        monkeypatch.setattr(updates, "NexusClient", lambda key: client_for(url))
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
        code = updates.main_list()
        return code, [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    return run


def test_main_list_checks_and_answers_in_json(run_list, tmp_path):
    (tmp_path / V1).write_bytes(b"x")
    page = {"files": [mod_file(1, V1, "1.0")], "file_updates": []}
    code, sent = run_list(request(folder=str(tmp_path), packages=[
        {"name": V1, "mod_id": 111}, {"name": "Gone.7z", "mod_id": 222}]), {111: page})
    assert code == 1  # Gone.7z was not checked
    assert sent[0] == {"type": "progress", "done": 1, "total": 1, "name": V1}
    assert sent[-1] == {"type": "result", "checked": [V1], "unidentified": [],
                        "no_md5_match": [], "mod_not_found": [], "no_mod_id": [],
                        "not_checked": [["Gone.7z", "Not in Bash Installers"]]}


@pytest.mark.parametrize("data, says", [
    (b"not json", "Bad request"),
    (request(folder="C:/no such folder wb"), "Not a folder"),
])
def test_main_list_cannot_start(run_list, data, says):
    code, sent = run_list(data)
    assert code == 2
    assert sent[0]["type"] == "error" and sent[0]["message"].startswith(says)


@pytest.mark.parametrize("args", [[], ["only-one"], ["no such folder", GAME],
                                  ["--bogus"]])
def test_main_refuses_bad_arguments(args):
    assert updates.main(args) == 2
