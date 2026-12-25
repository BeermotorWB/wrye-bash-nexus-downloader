"""The single-instance pipe: what it takes, and that it is a local pipe."""
import ctypes
import threading
import uuid

import pytest

import instance

NXM = "nxm://skyrimspecialedition/mods/111/files/1?key=abc&expires=1"
MODL = "modl://skyrimspecialedition/?url=https://example.com/a.7z"


@pytest.mark.parametrize("data, want", [
    (NXM.encode() + b"\n", NXM),
    (NXM.encode() + b"\r\n", NXM),
    (MODL.encode(), MODL),
    (b"NXM://upper/case", "NXM://upper/case"),
    (b"https://example.com/a.7z\n", ""),
    (b"POST / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n" + MODL.encode(), ""),
    (NXM.encode() + b"\n" + MODL.encode() + b"\n", ""),
    (b"", ""),
    (b"nxm://" + b"a" * instance.MAX_LINK, ""),
    (b'{"folder": "C:/x", "files": []}\n', '{"folder": "C:/x", "files": []}'),
    (b'{"a": 1}\n{"b": 2}\n', ""),
    (b"[1, 2]", ""),
])
def test_parse_message(data, want):
    assert instance.parse_message(data) == want


def test_long_request_fits():
    request = '{"files": [' + ", ".join(['{"mod_id": 1, "file_id": 2}'] * 5000) + "]}"
    assert len(request) > instance.MAX_LINK
    assert instance.parse_message(request.encode()) == request
    assert instance.parse_message(b"{" + b" " * instance.MAX_MESSAGE + b"}") == ""


def test_no_network_socket():
    assert not hasattr(instance, "socket")


@pytest.fixture
def pipe(monkeypatch):
    """A listener on a pipe name of its own, so a running downloader is not
    touched; yields the links it received, as an event-backed list."""
    monkeypatch.setattr(instance, "PIPE_BASE", rf"\\.\pipe\wbnxm-test-{uuid.uuid4().hex}")
    monkeypatch.setattr(instance, "allow_foreground", lambda: None)
    got, arrived = [], threading.Event()

    def receive(link):
        got.append(link)
        arrived.set()
    instance.set_receive_handler(receive)
    instance._start_listener()
    yield got, arrived
    instance.release_primary()
    instance.set_receive_handler(None)


def _raw_send(data: bytes):
    handle = instance._open_client(instance.pipe_name())
    assert handle is not None
    written = ctypes.c_ulong()
    instance._WriteFile(handle, data, len(data), ctypes.byref(written), None)
    instance._CloseHandle(handle)


def test_link_reaches_the_running_copy(pipe):
    got, arrived = pipe
    assert instance.send_to_primary(NXM)
    assert arrived.wait(5)
    assert got == [NXM]


def test_request_reaches_the_running_copy(pipe):
    got, arrived = pipe
    request = '{"files": [' + ", ".join(['{"mod_id": 1, "file_id": 2}'] * 5000) + "]}"
    assert instance.send_to_primary(request)
    assert arrived.wait(5)
    assert got == [request]


def test_takes_one_link_after_another(pipe):
    got, arrived = pipe
    for link in (NXM, MODL, NXM):
        arrived.clear()
        assert instance.send_to_primary(link)
        assert arrived.wait(5)
    assert got == [NXM, MODL, NXM]


def test_other_data_is_dropped(pipe):
    got, arrived = pipe
    _raw_send(b"https://example.com/evil.exe\n")
    _raw_send(NXM.encode() + b"\n" + MODL.encode() + b"\n")
    assert instance.send_to_primary(MODL)  # served after the two above
    assert arrived.wait(5)
    assert got == [MODL]


def test_refuses_a_name_already_taken(monkeypatch):
    monkeypatch.setattr(instance, "PIPE_BASE", rf"\\.\pipe\wbnxm-test-{uuid.uuid4().hex}")
    instance._pipe_name = instance.pipe_name()
    squatter = instance._new_pipe(first=True)
    try:
        instance._start_listener()
        assert not instance._running
    finally:
        instance._CloseHandle(squatter)


def test_release_stops_the_listener(pipe):
    thread = instance._accept_thread
    instance.release_primary()
    thread.join(5)
    assert not thread.is_alive()
    assert not instance.send_to_primary(NXM)  # nothing listens any more
    instance.release_primary()  # harmless again


def test_each_install_folder_has_its_own_names(monkeypatch):
    """Copies in two install folders never hand links to each other; the
    same folder spelled another way is the same install."""
    one, two = r"C:\Games\One\Mopy\Apps", r"C:\Games\Two\Mopy\Apps"
    tag = instance.install_tag(one)
    assert tag == instance.install_tag(one.lower()) == instance.install_tag(
        one.replace("\\", "/")) == instance.install_tag(one + "\\")
    assert tag != instance.install_tag(two)
    names = []
    for folder in (one, two, one.upper()):
        monkeypatch.setattr(instance, "install_folder", lambda f=folder: f)
        names.append((instance.mutex_name(), instance.pipe_name()))
    assert names[0] == names[2]
    assert names[0][0] != names[1][0] and names[0][1] != names[1][1]
    assert all(tag in n for n in names[0])


def test_no_pipe_no_send(monkeypatch):
    monkeypatch.setattr(instance, "PIPE_BASE", rf"\\.\pipe\wbnxm-test-{uuid.uuid4().hex}")
    monkeypatch.setattr(instance, "allow_foreground", lambda: None)
    assert not instance.send_to_primary(NXM)
