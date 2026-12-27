"""Download manager: queue, retries, resume, MD5, skipped/cancelled rows.
Mirrors the Go version's manager_test.go."""
import hashlib
import threading
import time
from pathlib import Path

import pytest

import download_manager
from download_manager import AUTOMATIC_RETRIES, DownloadItem, DownloadManager, State, tally
from tests.conftest import reply

CONTENT = b"Nexus archive bytes. " * 1000
CONTENT_MD5 = hashlib.md5(CONTENT).hexdigest()


def wait_finished(item, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if item.state in download_manager.FINISHED:
            return item
        time.sleep(0.01)
    raise AssertionError(f"{item.file_name} did not finish: {item.state}")


def test_queue_limits_parallel_downloads(http_server, tmp_path):
    lock = threading.Lock()
    state = {"in_flight": 0, "peak": 0}
    release = threading.Event()

    def handler(req):
        with lock:
            state["in_flight"] += 1
            state["peak"] = max(state["peak"], state["in_flight"])
        release.wait(10)
        reply(req, body=CONTENT)
        with lock:
            state["in_flight"] -= 1

    srv, url = http_server(handler)
    m = DownloadManager(None)
    m.set_max_parallel(2)
    items = [m.add(n, url, str(tmp_path), n, 0) for n in ("a.7z", "b.7z", "c.7z", "d.7z")]
    time.sleep(0.3)
    assert items[3].state == State.QUEUED
    release.set()
    for it in items:
        assert wait_finished(it).state == State.DONE
    assert state["peak"] == 2


def test_cancel_while_queued(http_server, tmp_path):
    release = threading.Event()
    srv, url = http_server(lambda req: (release.wait(10), reply(req, body=CONTENT)))
    m = DownloadManager(None)
    first = m.add("a", url, str(tmp_path), "a.7z", 0)
    second = m.add("b", url, str(tmp_path), "b.7z", 0)
    m.cancel("b")
    release.set()
    wait_finished(first)
    time.sleep(0.1)
    assert second.state == State.CANCELLED
    assert not (tmp_path / "b.7z").exists()


def test_automatic_retries(http_server, tmp_path):
    """Failed downloads are retried AUTOMATIC_RETRIES times (MO2 behaviour)."""
    def handler(req):
        if len(req.server.requests) <= AUTOMATIC_RETRIES:
            reply(req, 502)
        else:
            reply(req, body=CONTENT)
    srv, url = http_server(handler)
    item = wait_finished(DownloadManager(None).add("a", url, str(tmp_path), "a.7z", 0))
    assert item.state == State.DONE, item.error
    assert len(srv.requests) == AUTOMATIC_RETRIES + 1


def test_retries_exhausted(http_server, tmp_path):
    srv, url = http_server(lambda req: reply(req, 502))
    item = wait_finished(DownloadManager(None).add("a", url, str(tmp_path), "a.7z", 0))
    assert item.state == State.ERROR
    assert len(srv.requests) == AUTOMATIC_RETRIES + 1


def test_resume_ignored_range_restarts(http_server, tmp_path):
    """A resume that gets 200 instead of 206 must replace the partial file,
    not append to it."""
    srv, url = http_server(lambda req: reply(req, body=CONTENT))  # ignores Range
    (tmp_path / "a.7z.part").write_bytes(b"stale partial")
    item = wait_finished(DownloadManager(None).add("a", url, str(tmp_path), "a.7z", 0, CONTENT_MD5))
    assert item.state == State.DONE, item.error
    assert (tmp_path / "a.7z").read_bytes() == CONTENT
    assert srv.requests[0].headers["Range"] == "bytes=13-"


def test_resume_416_keeps_complete_partial(http_server, tmp_path):
    """416 means the partial file is already complete: it becomes the file."""
    srv, url = http_server(lambda req: reply(req, 416))
    (tmp_path / "a.7z.part").write_bytes(CONTENT)
    item = wait_finished(DownloadManager(None).add("a", url, str(tmp_path), "a.7z", 0, CONTENT_MD5))
    assert item.state == State.DONE, item.error
    assert (tmp_path / "a.7z").read_bytes() == CONTENT
    assert not (tmp_path / "a.7z.part").exists()


def test_md5_verified(http_server, tmp_path):
    srv, url = http_server(lambda req: reply(req, body=CONTENT))
    m = DownloadManager(None)
    m.set_max_parallel(2)
    ok = m.add("ok", url, str(tmp_path), "ok.7z", 0, CONTENT_MD5.upper())
    bad = m.add("bad", url, str(tmp_path), "bad.7z", 0, "0" * 32)
    assert wait_finished(ok).state == State.DONE
    wait_finished(bad)
    assert bad.state == State.ERROR and "MD5 mismatch" in bad.error
    assert (tmp_path / "bad.7z").exists(), "mismatched file should be kept"


def test_skipped_item(tmp_path):
    """Skipped rows are cleared like finished ones, and deleting one never
    touches the file, which was already there before."""
    existing = tmp_path / "Existing Mod-1234-1-0-1700000000.7z"
    existing.write_bytes(CONTENT)
    m = DownloadManager(None)
    item = m.add_skipped("skip-1", str(tmp_path), existing.name, len(CONTENT))
    p = item.progress()
    assert p["status"] == "Skipped" and p["doneBytes"] == p["totalBytes"]
    m.delete("skip-1")
    assert existing.exists()
    assert m.items() == []
    m.add_skipped("skip-2", str(tmp_path), existing.name, len(CONTENT))
    m.clear_completed()
    assert m.items() == []


def test_new_row_replaces_the_finished_row_of_its_id(http_server, tmp_path):
    """A file downloaded, then asked for again and skipped: one row, and
    deleting the Skipped row keeps the file the first row downloaded."""
    srv, url = http_server(lambda req: reply(req, body=CONTENT))
    m = DownloadManager(None)
    done = wait_finished(m.add("upd-1", url, str(tmp_path), "upd.7z", 0))
    assert done.state == State.DONE
    skipped = m.add_skipped("upd-1", str(tmp_path), "upd.7z", len(CONTENT))
    assert m.items() == [skipped]
    m.delete("upd-1")
    assert (tmp_path / "upd.7z").read_bytes() == CONTENT
    # downloaded again (the user said Replace): the file is replaced
    (tmp_path / "upd.7z").write_bytes(b"old")
    again = wait_finished(m.add("upd-1", url, str(tmp_path), "upd.7z", 0))
    assert again.state == State.DONE and m.items() == [again]
    assert (tmp_path / "upd.7z").read_bytes() == CONTENT


def blocking_server(http_server):
    """Holds /hold until released; records request paths in order."""
    release = threading.Event()

    def handler(req):
        if req.path == "/hold":
            release.wait(10)
        reply(req, body=CONTENT)
    srv, url = http_server(handler)
    return srv, url, release


def test_cancel_queued(http_server, tmp_path):
    srv, url, release = blocking_server(http_server)
    m = DownloadManager(None)
    running = m.add("run", url + "/hold", str(tmp_path), "run.7z", 0)
    queued = [m.add(n, f"{url}/{n}", str(tmp_path), n, 0) for n in ("a.7z", "b.7z", "c.7z")]
    time.sleep(0.2)
    assert m.cancel_queued() == 3
    release.set()
    assert wait_finished(running).state == State.DONE
    time.sleep(0.1)
    for it in queued:
        assert it.state == State.CANCELLED
        assert not (tmp_path / it.file_name).exists()


def test_delete_cancelled_queued_keeps_files(http_server, tmp_path):
    """Deleting an item cancelled before it started must not touch a file of
    the same name that was already there."""
    srv, url, release = blocking_server(http_server)
    existing = tmp_path / "b.7z"
    existing.write_bytes(b"user's file")
    m = DownloadManager(None)
    running = m.add("run", url + "/hold", str(tmp_path), "run.7z", 0)
    m.add("b", url + "/b", str(tmp_path), "b.7z", 0)
    m.cancel("b")
    m.delete("b")
    assert existing.read_bytes() == b"user's file"
    release.set()
    wait_finished(running)


def test_hold_stops_the_queue(http_server, tmp_path):
    """While held, running downloads pause and queued ones wait; after the
    last release both go on."""
    srv, url, release = blocking_server(http_server)
    m = DownloadManager(None)
    running = m.add("run", url + "/hold", str(tmp_path), "run.7z", 0)
    queued = m.add("next", url + "/next", str(tmp_path), "next.7z", 0)
    time.sleep(0.2)
    m.hold()
    m.hold()
    assert (running.state, queued.state) == (State.PAUSED, State.QUEUED)
    release.set()  # its bytes come, but it stays paused
    time.sleep(0.3)
    m.release()
    assert (running.state, queued.state) == (State.PAUSED, State.QUEUED)
    m.release()
    assert wait_finished(running).state == State.DONE
    assert wait_finished(queued).state == State.DONE
    assert (tmp_path / "run.7z").read_bytes() == CONTENT


def test_hold_leaves_user_pauses_alone(http_server, tmp_path):
    srv, url, release = blocking_server(http_server)
    m = DownloadManager(None)
    m.set_max_parallel(2)
    mine = m.add("mine", url + "/hold", str(tmp_path), "mine.7z", 0)
    other = m.add("other", url + "/hold", str(tmp_path), "other.7z", 0)
    time.sleep(0.2)
    m.pause("mine")
    m.hold()
    m.release()
    assert (mine.state, other.state) == (State.PAUSED, State.DOWNLOADING)
    m.release()  # one too many: harmless
    release.set()
    assert wait_finished(other).state == State.DONE
    assert mine.state == State.PAUSED
    m.cancel("mine")


def test_nothing_starts_while_held(http_server, tmp_path):
    srv, url, release = blocking_server(http_server)
    release.set()
    m = DownloadManager(None)
    m.hold()
    item = m.add("a", url + "/a", str(tmp_path), "a.7z", 0)
    time.sleep(0.2)
    assert item.state == State.QUEUED and not srv.requests
    m.release()
    assert wait_finished(item).state == State.DONE


def _rows(*states):
    rows = []
    for n, state in enumerate(states):
        row = DownloadItem(str(n), "", "", f"File {n}.7z", 0)
        row.state = state
        rows.append(row)
    return rows


@pytest.mark.parametrize("states, pending, want", [
    ((), 0, (0, 0, False)),
    ((State.QUEUED, State.DOWNLOADING, State.DONE), 0, (1, 3, True)),
    ((State.PAUSED,), 0, (0, 1, True)),
    # a failed download stays in the total
    ((State.DONE, State.DONE, State.ERROR), 0, (2, 3, False)),
    # skipped, cancelled and waiting rows download nothing
    ((State.DONE, State.SKIPPED, State.CANCELLED), 0, (1, 1, False)),
    # but a row waiting for Nexus means something is under way
    ((State.DONE, State.WAITING), 0, (1, 1, True)),
    # files a request or collection will still add
    ((State.DONE,), 4, (1, 5, True)),
    ((), 2, (0, 2, True)),
])
def test_tally(states, pending, want):
    t = tally(_rows(*states), pending)
    assert (t["done"], t["total"], t["busy"]) == want
