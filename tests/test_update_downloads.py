"""Downloads that Wrye Bash asks for: the request, and how the window queues
it. No test touches the network: Nexus is faked and nothing is downloaded."""
import json
from types import SimpleNamespace

import pytest

import api as api_module
from api import UPDATES_NEED_PREMIUM, Api
from config import Config
from download_manager import State
from nexus_client import NexusAPIError, RateLimitedError
from update_downloads import Choice, DownloadRequest, Option, parse_download_request


def _request(folder="C:/Bash Installers", game="examplegame", files=None):
    return json.dumps({"folder": folder, "game": game, "files": [
        {"mod_id": 1, "file_id": 2}] if files is None else files})


def test_parse_request():
    req = parse_download_request(_request(files=[
        {"mod_id": 1, "file_id": 2}, {"mod_id": 3, "file_id": 4},
        {"mod_id": 1, "file_id": 2}]).encode())
    assert req == DownloadRequest("C:/Bash Installers", "examplegame", ((1, 2), (3, 4)))
    assert parse_download_request(req.line()) == req


def _choice(package="Example Mod-7-1-0.7z", ids=(21, 22)):
    return {"mod_id": 7, "package": package, "choices": [
        {"file_id": i, "file_name": f"Example Mod {i}.7z", "version": "2.0"} for i in ids]}


def test_parse_request_with_a_choice():
    req = parse_download_request(_request(files=[
        {"mod_id": 1, "file_id": 2}, _choice(), _choice(package="same files again")]))
    assert req.files == ((1, 2), Choice(7, "Example Mod-7-1-0.7z", (
        Option(21, "Example Mod 21.7z", "2.0"), Option(22, "Example Mod 22.7z", "2.0"))))
    assert parse_download_request(req.line()) == req


@pytest.mark.parametrize("data", [
    _request(files=[_choice(ids=(21,))]), _request(files=[_choice(ids=(21, 21))]),
    _request(files=[_choice(ids=range(1, 52))]), _request(files=[_choice(package="")]),
    _request(files=[_choice(package="x" * 1025)]),
    _request(files=[{**_choice(), "choices": [{"file_id": 21}, {"file_id": 22}]}]),
    _request(files=[{**_choice(), "mod_id": 0}]),
])
def test_bad_choices(data):
    with pytest.raises(ValueError):
        parse_download_request(data)


@pytest.mark.parametrize("data", [
    "", "[]", "{", b"\xff",
    _request(folder=""), _request(folder=3),
    _request(game=""), _request(game="../users"), _request(game="a/b"),
    _request(files=[]), _request(files={}), _request(files=["x"]),
    _request(files=[{"mod_id": 1}]), _request(files=[{"mod_id": 0, "file_id": 2}]),
    _request(files=[{"mod_id": True, "file_id": 2}]),
    _request(files=[{"mod_id": "1", "file_id": 2}]),
])
def test_bad_requests(data):
    with pytest.raises(ValueError):
        parse_download_request(data)


class FakeClient:
    """Answers for every file; `premium`, `fail` and `limit` change that."""
    premium = True
    fail: dict = {}  # file ID -> what file_details raises
    limit_at = 0  # file ID whose details hit the rate limit
    asked: list = []

    def __init__(self, api_key):
        pass

    def validate_key(self):
        return "someone", FakeClient.premium

    def file_details(self, game, mod_id, file_id):
        FakeClient.asked.append((game, mod_id, file_id))
        if file_id == FakeClient.limit_at:
            raise RateLimitedError("Nexus API rate limit reached")
        if file_id in FakeClient.fail:
            raise FakeClient.fail[file_id]
        return SimpleNamespace(file_name=f"Mod {file_id}: new.7z", uid=file_id,
                               size_in_bytes=file_id * 10)

    def generate_download_link(self, game, mod_id, file_id, key="", expires=""):
        assert not key and not expires  # Premium: no key from the website
        FakeClient.linked.append(file_id)
        return [SimpleNamespace(uri=f"https://cdn.example/{file_id}")]


@pytest.fixture
def window(tmp_path, monkeypatch):
    """An Api with a fake Nexus; added downloads are recorded, not run."""
    FakeClient.premium, FakeClient.fail, FakeClient.limit_at = True, {}, 0
    FakeClient.asked, FakeClient.linked = [], []
    monkeypatch.setattr(api_module, "NexusClient", FakeClient)
    a = Api(Config(api_key="test-key", download_dir=str(tmp_path / "elsewhere")), [])
    errors, added, shown = [], [], []
    monkeypatch.setattr(a, "_emit_error", errors.append)
    monkeypatch.setattr(a, "_show_and_focus", lambda: shown.append(1))
    monkeypatch.setattr(a._dl_mgr, "add", lambda *args: added.append(args))
    return SimpleNamespace(api=a, errors=errors, added=added, shown=shown,
                           folder=str(tmp_path))


def _req(folder, *file_ids):
    return DownloadRequest(folder, "examplegame", tuple((7, f) for f in file_ids))


def test_queues_each_file_into_the_folder(window):
    window.api._update_downloads(_req(window.folder, 11, 12))
    assert window.added == [
        ("upd-examplegame-11", "https://cdn.example/11", window.folder, "Mod 11_ new.7z", 110),
        ("upd-examplegame-12", "https://cdn.example/12", window.folder, "Mod 12_ new.7z", 120)]
    assert window.errors == []
    assert window.api._dl_mgr.items() == []  # no Waiting rows left


def test_file_already_there_without_a_window_is_skipped(window, tmp_path):
    (tmp_path / "Mod 11_ new.7z").write_bytes(b"12345")
    window.api._update_downloads(_req(window.folder, 11))
    assert window.added == [] and FakeClient.linked == []
    [item] = window.api._dl_mgr.items()
    assert (item.state, item.file_name, item.total_bytes) == (State.SKIPPED, "Mod 11_ new.7z", 5)
    assert (tmp_path / "Mod 11_ new.7z").read_bytes() == b"12345"


@pytest.mark.parametrize("answer", [True, False, "yes", 1, None])
def test_file_already_there_asks_to_replace(window, tmp_path, monkeypatch, answer):
    """Replace File: the queue is held while it is up; only True replaces.
    Skip keeps the file and asks Nexus for no link."""
    (tmp_path / "Mod 11_ new.7z").write_bytes(b"12345")
    asked, holds = [], []
    monkeypatch.setattr(window.api._dl_mgr, "hold", lambda: holds.append("hold"))
    monkeypatch.setattr(window.api._dl_mgr, "release", lambda: holds.append("release"))

    def show(id, name):
        asked.append((name, list(holds)))
        window.api.answer_choice(id, answer)
        return True
    monkeypatch.setattr(window.api, "_show_replace", show)
    window.api._update_downloads(_req(window.folder, 11, 12))
    assert asked == [("Mod 11_ new.7z", ["hold"])]  # 12 is not there: not asked
    assert holds == ["hold", "release"]
    replaced = answer is True
    assert [a[0] for a in window.added] == (
        ["upd-examplegame-11"] if replaced else []) + ["upd-examplegame-12"]
    assert FakeClient.linked == ([11] if replaced else []) + [12]
    skipped = [i.file_name for i in window.api._dl_mgr.items()]
    assert skipped == ([] if replaced else ["Mod 11_ new.7z"])
    assert (tmp_path / "Mod 11_ new.7z").read_bytes() == b"12345"


def test_file_already_downloading_is_not_added_twice(window, monkeypatch):
    busy = SimpleNamespace(dest_dir=window.folder, file_name="MOD 11_ NEW.7z",
                           state=State.DOWNLOADING)
    real_items = window.api._dl_mgr.items
    monkeypatch.setattr(window.api._dl_mgr, "items", lambda: [*real_items(), busy])
    window.api._update_downloads(_req(window.folder, 11))
    assert window.added == []


def test_not_premium(window):
    FakeClient.premium = False
    window.api._update_downloads(_req(window.folder, 11))
    assert window.errors == [UPDATES_NEED_PREMIUM]
    assert window.added == [] and FakeClient.asked == []


def test_failed_file_does_not_stop_the_others(window):
    FakeClient.fail = {11: NexusAPIError(404, "No File Found")}
    window.api._update_downloads(_req(window.folder, 11, 12))
    assert [a[0] for a in window.added] == ["upd-examplegame-12"]
    assert window.errors == ["Could not download examplegame mod 7, file 11: "
                             "Nexus API Error 404: No File Found"]


def test_rate_limit_stops(window):
    FakeClient.limit_at = 12
    window.api._update_downloads(_req(window.folder, 11, 12, 13))
    assert [a[0] for a in window.added] == ["upd-examplegame-11"]
    assert window.errors == ["Stopped downloading updates: Nexus API rate limit reached"]
    assert [f for _g, _m, f in FakeClient.asked] == [11, 12]


def test_request_comes_to_the_front(window, monkeypatch):
    started = []
    monkeypatch.setattr(api_module.threading, "Thread",
                        lambda target, args, daemon: SimpleNamespace(
                            start=lambda: started.append(args)))
    req = _req(window.folder, 11)
    window.api.handle_update_request(req)
    assert window.shown and started == [(req,)] and window.errors == []


def test_request_for_missing_folder(window, tmp_path):
    window.api.handle_update_request(_req(str(tmp_path / "missing"), 11))
    assert window.errors == [f"Not a folder: {tmp_path / 'missing'}"]
    assert window.shown


def test_request_without_api_key(window):
    window.api.cfg.api_key = ""
    window.api.handle_update_request(_req(window.folder, 11))
    assert window.errors == ["No Nexus API key is set. Open Settings to add one."]


@pytest.fixture
def popup(window, monkeypatch):
    """The choice pop-up: answers with window.answer, checks the queue is
    held while it is up."""
    window.asked, window.answer = [], []
    holds = []
    monkeypatch.setattr(window.api._dl_mgr, "hold", lambda: holds.append("hold"))
    monkeypatch.setattr(window.api._dl_mgr, "release", lambda: holds.append("release"))

    def show(id, choice):
        window.asked.append((choice.package, choice.file_ids(), list(holds)))
        window.api.answer_choice(id, window.answer)
        return True
    monkeypatch.setattr(window.api, "_show_choice", show)
    window.holds = holds
    return window


def _choice_req(folder):
    return DownloadRequest(folder, "examplegame", (
        (7, 11), Choice(7, "Old.7z", (Option(21, "A.7z", "2"), Option(22, "B.7z", "2"))),
        (7, 12)))


@pytest.mark.parametrize("answer, want", [
    ([22], [11, 22, 12]), ([22, 21], [11, 21, 22, 12]), ([], [11, 12]),
    # not its files, or not a list of file IDs: nothing of the choice
    ([99], [11, 12]), ([True], [11, 12]), (22, [11, 12]), ("all", [11, 12]),
    (None, [11, 12]), ([21, 99], [11, 21, 12]),
])
def test_choice(popup, answer, want):
    popup.answer = answer
    popup.api._update_downloads(_choice_req(popup.folder))
    assert [int(a[0].rsplit("-", 1)[1]) for a in popup.added] == want
    # asked in its turn, with the queue held; released after
    assert popup.asked == [("Old.7z", (21, 22), ["hold"])]
    assert popup.holds == ["hold", "release"]
    assert popup.shown and popup.errors == []
    # nothing of the choice was asked of Nexus before the user picked
    assert [f for _g, _m, f in FakeClient.asked] == want


def test_choice_without_a_window_is_skipped(window):
    window.api._update_downloads(_choice_req(window.folder))
    assert [a[0] for a in window.added] == ["upd-examplegame-11", "upd-examplegame-12"]
    assert window.api._answers == {}


@pytest.fixture
def meter(window, monkeypatch):
    """Records the meter's pending count at each Nexus call and each row
    added: (what, pending)."""
    window.seen = []
    real_waiting, real_skipped = window.api._show_waiting, window.api._dl_mgr.add_skipped

    def waiting(label):
        window.seen.append((label.split(", ")[-1], window.api._pending()))
        return real_waiting(label)

    def skipped(id, *args):
        window.seen.append((id, window.api._pending()))
        return real_skipped(id, *args)
    monkeypatch.setattr(window.api, "_show_waiting", waiting)
    monkeypatch.setattr(window.api._dl_mgr, "add_skipped", skipped)
    monkeypatch.setattr(window.api._dl_mgr, "add",
                        lambda id, *args: window.seen.append((id, window.api._pending())))
    return window


def test_meter_counts_each_file_once(meter):
    """A file is pending until its row comes, then counted by its row."""
    meter.api._update_downloads(_req(meter.folder, 11, 12))
    assert meter.seen == [
        ("2 updates for Wrye Bash", 0),
        ("file 11", 2), ("file 11", 2), ("upd-examplegame-11", 1),
        ("file 12", 1), ("file 12", 1), ("upd-examplegame-12", 0)]
    assert meter.api._pending() == 0 and meter.api._requests == []


def test_meter_drops_failed_and_counts_skipped_once(meter, tmp_path):
    FakeClient.fail = {11: NexusAPIError(404, "No File Found")}
    (tmp_path / "Mod 12_ new.7z").write_bytes(b"12345")
    meter.api._update_downloads(_req(meter.folder, 11, 12, 13))
    added = [s for s in meter.seen if s[0].startswith("upd-")]
    assert added == [("upd-examplegame-12", 1), ("upd-examplegame-13", 0)]
    assert meter.api._pending() == 0


def test_meter_drops_the_rest_after_a_rate_limit(meter):
    FakeClient.limit_at = 12
    meter.api._update_downloads(_req(meter.folder, 11, 12, 13))
    assert ("file 12", 2) in meter.seen
    assert meter.api._pending() == 0 and meter.api._requests == []


@pytest.mark.parametrize("answer, want", [
    ([21, 22], [("upd-examplegame-11", 2), ("upd-examplegame-21", 2),
                ("upd-examplegame-22", 1), ("upd-examplegame-12", 0)]),
    ([], [("upd-examplegame-11", 2), ("upd-examplegame-12", 0)]),
])
def test_meter_counts_a_choice_as_its_checked_files(meter, popup, answer, want):
    """Until it is answered a choice counts as one file; then as the files
    checked."""
    popup.answer = answer
    meter.api._update_downloads(_choice_req(meter.folder))
    assert [s for s in meter.seen if s[0].startswith("upd-")] == want
