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
from update_downloads import DownloadRequest, parse_download_request


def _request(folder="C:/Bash Installers", game="examplegame", files=None):
    return json.dumps({"folder": folder, "game": game, "files": [
        {"mod_id": 1, "file_id": 2}] if files is None else files})


def test_parse_request():
    req = parse_download_request(_request(files=[
        {"mod_id": 1, "file_id": 2}, {"mod_id": 3, "file_id": 4},
        {"mod_id": 1, "file_id": 2}]).encode())
    assert req == DownloadRequest("C:/Bash Installers", "examplegame", ((1, 2), (3, 4)))
    assert parse_download_request(req.line()) == req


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
        return [SimpleNamespace(uri=f"https://cdn.example/{file_id}")]


@pytest.fixture
def window(tmp_path, monkeypatch):
    """An Api with a fake Nexus; added downloads are recorded, not run."""
    FakeClient.premium, FakeClient.fail, FakeClient.limit_at = True, {}, 0
    FakeClient.asked = []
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


def test_file_already_there_is_skipped(window, tmp_path):
    (tmp_path / "Mod 11_ new.7z").write_bytes(b"12345")
    window.api._update_downloads(_req(window.folder, 11))
    assert window.added == []
    [item] = window.api._dl_mgr.items()
    assert (item.state, item.file_name, item.total_bytes) == (State.SKIPPED, "Mod 11_ new.7z", 5)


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
