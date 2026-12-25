"""The single-instance gate: what it takes, that only a holder of the key can
send or receive, and that it never touches a running downloader."""
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import instance

NXM = "nxm://skyrimspecialedition/mods/111/files/1?key=abc&expires=1"
MODL = "modl://skyrimspecialedition/?url=https://example.com/a.7z"
REPO = str(Path(__file__).parent.parent)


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


@pytest.fixture
def state(tmp_path, monkeypatch):
    """A state folder of its own, so a running downloader is not touched."""
    folder = tmp_path / "state"
    monkeypatch.setattr(instance, "state_dir", lambda: str(folder))
    monkeypatch.setattr(instance, "allow_foreground", lambda: None)
    monkeypatch.setattr(instance, "TALK_SECONDS", 0.5)
    monkeypatch.setattr(instance, "SEND_WAIT", 1.0)
    yield folder
    instance.release_primary()
    instance.set_receive_handler(None)


@pytest.fixture
def primary(state):
    """This process as the running copy; the messages it received, as an
    event-backed list."""
    got, arrived = [], threading.Event()

    def receive(message):
        got.append(message)
        arrived.set()
    instance.set_receive_handler(receive)
    assert instance.try_be_primary()
    assert instance._server is not None
    return got, arrived


def _details():
    return instance._read_info(instance._paths()[1])


def _connect(port):
    conn = socket.create_connection((instance.HOST, port), timeout=5)
    conn.settimeout(5)
    return conn


def _recv_exact(conn, size):
    data = b""
    while len(data) < size:
        chunk = conn.recv(size - len(data))
        assert chunk, "closed early"
        data += chunk
    return data


def _wait_closed(conn):
    """Until the other end closes the connection."""
    try:
        while conn.recv(4096):
            pass
    except OSError:
        pass
    conn.close()


def _send_with_key(data: bytes):
    """Send data after a proper handshake, as a later copy would, but without
    its checks of what is sent."""
    port, key = _details()
    conn = _connect(port)
    hello = _recv_exact(conn, len(instance.MAGIC) + instance.NONCE_BYTES)
    challenge, mine = hello[len(instance.MAGIC):], secrets.token_bytes(instance.NONCE_BYTES)
    conn.sendall(instance._mac(key, b"client", challenge) + mine)
    assert _recv_exact(conn, instance.MAC_BYTES) == instance._mac(
        key, b"server", challenge + mine)
    conn.sendall(data)
    conn.shutdown(socket.SHUT_WR)
    _wait_closed(conn)


def test_listens_on_loopback_only(primary):
    assert instance._server.getsockname()[0] == "127.0.0.1"


def test_details_are_kept_in_the_accounts_folder(primary, state):
    lock_path, info_path = instance._paths()
    assert Path(info_path).parent == state == Path(lock_path).parent
    assert not Path(instance.install_folder(), Path(info_path).name).exists()
    info = json.loads(Path(info_path).read_text(encoding="utf-8"))
    assert info["port"] == instance._server.getsockname()[1]
    assert len(bytes.fromhex(info["key"])) == instance.KEY_BYTES
    if os.name != "nt":
        assert os.stat(info_path).st_mode & 0o077 == 0
        assert os.stat(state).st_mode & 0o077 == 0


def test_link_reaches_the_running_copy(primary):
    got, arrived = primary
    assert instance.send_to_primary(NXM)
    assert arrived.wait(5)
    assert got == [NXM]


def test_request_reaches_the_running_copy(primary):
    got, arrived = primary
    request = '{"files": [' + ", ".join(['{"mod_id": 1, "file_id": 2}'] * 5000) + "]}"
    assert instance.send_to_primary(request)
    assert arrived.wait(5)
    assert got == [request]


def test_takes_one_link_after_another(primary):
    got, arrived = primary
    for link in (NXM, MODL, NXM):
        arrived.clear()
        assert instance.send_to_primary(link)
        assert arrived.wait(5)
    assert got == [NXM, MODL, NXM]


def test_wrong_key_is_read_no_further(primary):
    """A client that cannot prove it holds the key: a well-formed link after
    a false proof must not be taken."""
    got, arrived = primary
    conn = _connect(_details()[0])
    hello = _recv_exact(conn, len(instance.MAGIC) + instance.NONCE_BYTES)
    assert hello.startswith(instance.MAGIC)
    try:
        conn.sendall(secrets.token_bytes(instance.MAC_BYTES + instance.NONCE_BYTES)
                     + NXM.encode() + b"\n")
        conn.shutdown(socket.SHUT_WR)
    except OSError:
        pass  # closed already
    _wait_closed(conn)
    assert instance.send_to_primary(MODL)
    assert arrived.wait(5)
    assert got == [MODL]


def test_web_page_request_is_refused(primary):
    """What a browser sends when a page posts to the port: the link in its
    body must not be taken. (The key check stops it first; the one-line rule
    would too, as a browser always sends several header lines.)"""
    got, arrived = primary
    body = NXM.encode() + b"\n"
    conn = _connect(_details()[0])
    try:
        conn.sendall(b"POST / HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: text/plain\r\n"
                     b"Content-Length: %d\r\n\r\n" % len(body) + body)
        conn.shutdown(socket.SHUT_WR)
    except OSError:
        pass
    _wait_closed(conn)
    assert instance.send_to_primary(MODL)
    assert arrived.wait(5)
    assert got == [MODL]


def test_other_data_is_dropped(primary):
    got, arrived = primary
    _send_with_key(b"https://example.com/evil.exe\n")
    _send_with_key(NXM.encode() + b"\n" + MODL.encode() + b"\n")
    _send_with_key(b"{" + b" " * instance.MAX_MESSAGE + b"}")
    assert instance.send_to_primary(MODL)
    assert arrived.wait(5)
    assert got == [MODL]


def test_sender_checks_the_running_copy(state):
    """A program on the port that does not hold the key gets no message."""
    impostor = socket.create_server((instance.HOST, 0))
    impostor.settimeout(0.2)
    os.makedirs(state, exist_ok=True)
    instance._write_info(instance._paths()[1], impostor.getsockname()[1],
                         secrets.token_bytes(instance.KEY_BYTES))
    heard, stop = [], threading.Event()

    def pretend():
        while not stop.is_set():
            try:
                conn, _ = impostor.accept()
            except OSError:
                continue
            with conn:
                conn.settimeout(2)
                conn.sendall(instance.MAGIC + secrets.token_bytes(instance.NONCE_BYTES))
                _recv_exact(conn, instance.MAC_BYTES + instance.NONCE_BYTES)
                conn.sendall(secrets.token_bytes(instance.MAC_BYTES))  # a false proof
                try:
                    while chunk := conn.recv(4096):
                        heard.append(chunk)
                except OSError:
                    pass
    thread = threading.Thread(target=pretend, daemon=True)
    thread.start()
    try:
        assert not instance.send_to_primary(NXM)
    finally:
        stop.set()
        thread.join(5)
        impostor.close()
    assert heard == []


def test_slow_client_is_cut_off(primary):
    got, arrived = primary
    conn = _connect(_details()[0])
    _recv_exact(conn, len(instance.MAGIC) + instance.NONCE_BYTES)
    conn.settimeout(instance.TALK_SECONDS + 2)
    try:  # sent nothing: the running copy closes it after TALK_SECONDS
        assert conn.recv(1) == b""
    except ConnectionError:
        pass
    finally:
        conn.close()
    assert instance.send_to_primary(NXM)
    assert arrived.wait(5)
    assert got == [NXM]


def test_too_many_at_once_cannot_block_it(primary, monkeypatch):
    got, arrived = primary
    monkeypatch.setattr(instance, "SEND_WAIT", 3.0)
    port = _details()[0]
    idle = [_connect(port) for _ in range(instance.MAX_CLIENTS + 4)]
    try:
        assert instance.send_to_primary(NXM)
        assert arrived.wait(5)
    finally:
        for conn in idle:
            conn.close()
    assert got == [NXM]


def test_second_copy_is_not_the_running_copy(primary):
    assert instance._take_lock(instance._paths()[0]) is None


def test_lock_dies_with_its_copy(state):
    """A copy that crashes leaves no lock behind."""
    os.makedirs(state, exist_ok=True)
    lock_path = instance._paths()[0]
    child = subprocess.Popen(
        [sys.executable, "-I", "-c",
         f"import sys; sys.path.insert(0, {REPO!r}); import instance, os; "
         f"assert instance._take_lock({lock_path!r}) is not None; "
         "print('locked', flush=True); sys.stdin.readline(); os._exit(0)"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "locked"
        assert instance._take_lock(lock_path) is None
        child.stdin.write("\n")
        child.stdin.flush()
        assert child.wait(10) == 0
    finally:
        if child.poll() is None:
            child.kill()
    fd = instance._take_lock(lock_path)
    assert fd is not None
    instance._drop_lock(fd)


def test_stale_details_are_replaced(state):
    os.makedirs(state, exist_ok=True)
    instance._write_info(instance._paths()[1], 1, secrets.token_bytes(instance.KEY_BYTES))
    got, arrived = [], threading.Event()
    instance.set_receive_handler(lambda m: (got.append(m), arrived.set()))
    assert instance.try_be_primary()
    assert instance.send_to_primary(NXM)
    assert arrived.wait(5)
    assert got == [NXM]


@pytest.mark.parametrize("details", [None, "not json", {"port": 1, "key": "00"},
                                     {"port": "1", "key": "00" * 32}])
def test_no_running_copy_no_send(state, details):
    if details is not None:
        os.makedirs(state, exist_ok=True)
        Path(instance._paths()[1]).write_text(
            details if isinstance(details, str) else json.dumps(details), encoding="utf-8")
    assert not instance.send_to_primary(NXM)


def test_release_stops_the_listener(primary):
    thread = instance._accept_thread
    lock_path, info_path = instance._paths()
    instance.release_primary()
    thread.join(5)
    assert not thread.is_alive()
    assert not os.path.exists(info_path)
    fd = instance._take_lock(lock_path)
    assert fd is not None  # another copy may run now
    instance._drop_lock(fd)
    assert not instance.send_to_primary(NXM)  # nothing listens any more
    instance.release_primary()  # harmless again


def test_each_install_folder_has_its_own_files(state, monkeypatch):
    """Copies in two install folders never hand links to each other; the
    same folder spelled another way is the same install."""
    one, two = r"C:\Games\One\Mopy\Apps", r"C:\Games\Two\Mopy\Apps"
    tag = instance.install_tag(one)
    assert tag == instance.install_tag(one.lower()) == instance.install_tag(
        one.replace("\\", "/")) == instance.install_tag(one + "\\")
    assert tag != instance.install_tag(two)
    paths = []
    for folder in (one, two, one.upper()):
        monkeypatch.setattr(instance, "install_folder", lambda f=folder: f)
        paths.append(instance._paths())
    assert paths[0] == paths[2]
    assert set(paths[0]).isdisjoint(paths[1])
    assert all(tag in Path(p).name for p in paths[0])


def test_linked_state_folder_is_refused(tmp_path, monkeypatch):
    """A state folder that is a link to another folder - one another account
    may have planted - is not used: a window, but no messages."""
    target, link = tmp_path / "elsewhere", tmp_path / "state"
    target.mkdir()
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link)
    monkeypatch.setattr(instance, "state_dir", lambda: str(link))
    monkeypatch.setattr(instance, "allow_foreground", lambda: None)
    monkeypatch.setattr(instance, "SEND_WAIT", 0.3)
    try:
        assert instance.try_be_primary()
        assert instance._server is None
        assert not instance.send_to_primary(NXM)
        assert list(target.iterdir()) == []
    finally:
        instance.release_primary()
