"""Single-instance gate: a lock file picks the running copy, and a loopback
socket carries a browser link, or Wrye Bash's download request, from a later
copy to it.

One running copy per install folder: the lock and the socket's details are
named after the folder the copy runs from, where its settings (and so its
download folder) are kept. A copy hands links only to a running copy from its
own folder - with one Wrye Bash per game install, the browser's link goes to
the registered copy and Wrye Bash's requests to the copy in its own Apps
folder, never to another install's window.

The socket listens on 127.0.0.1 only, on a port the system picks. The port and
a random key are kept in a file in this account's own folder (state_dir), not
in the install folder, which other accounts may be able to write to. Before a
message is sent, each end proves that it holds the key: the running copy reads
nothing from a client that cannot, and a later copy sends nothing to a program
that cannot. Other accounts, web pages (which can reach any port on 127.0.0.1)
and a program that takes the port can neither send a message nor receive one.
A connection carries one line: an nxm:// or modl:// link, or a JSON object,
and nothing else."""
import hashlib
import hmac
import json
import os
import secrets
import socket
import stat
import sys
import threading
import time

from focus import allow_foreground

if os.name == "nt":
    import msvcrt
else:
    import fcntl

HOST = "127.0.0.1"
LINK_SCHEMES = ("nxm://", "modl://")
# Longest link taken; Nexus's links are a few hundred bytes
MAX_LINK = 16 * 1024
# Longest message taken: a download request lists every file it wants
MAX_MESSAGE = 256 * 1024
# Sent first by the running copy, so a later copy knows what it reached
MAGIC = b"WBNXM1\r\n"
KEY_BYTES = NONCE_BYTES = MAC_BYTES = 32
# How long one connection may take, start to end, in seconds
TALK_SECONDS = 2.0
# How long a later copy keeps trying to reach a running copy that is still
# starting, in seconds
SEND_WAIT = 3.0
# Connections served at once; more are closed at once
MAX_CLIENTS = 8
# How often the listener checks whether it is to stop, in seconds
ACCEPT_POLL = 0.25

_lock_fd: int | None = None
_server: socket.socket | None = None
_info_path = ""
_running = False
_accept_thread: threading.Thread | None = None
_on_receive = None
_lock = threading.Lock()
_release_lock = threading.Lock()


def set_receive_handler(handler):
    global _on_receive
    with _lock:
        _on_receive = handler


def install_folder() -> str:
    """The folder this copy runs from: the exe's when built, the source's
    otherwise. Its settings are kept there too (config.py)."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def install_tag(folder: str | None = None) -> str:
    """A short hash of the install folder, case and slashes ignored."""
    folder = os.path.normcase(os.path.abspath(folder or install_folder()))
    return hashlib.sha256(folder.encode("utf-8")).hexdigest()[:16]


def state_dir() -> str:
    """This account's own folder for the lock and the socket's details."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local")
    else:
        base = os.environ.get("XDG_RUNTIME_DIR") or os.path.expanduser("~/.local/state")
    return os.path.join(base, "Wrye Bash Nexus Downloader")


def _own_dir() -> str:
    """state_dir(), made if missing. OSError unless it is a real folder, not
    a link to one, and - where the system keeps owners and modes - this
    account's, which no one else may write to."""
    folder = state_dir()
    os.makedirs(folder, mode=0o700, exist_ok=True)
    st = os.lstat(folder)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or (
            getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise OSError(f"not a real folder: {folder}")
    if os.name != "nt" and (st.st_uid != os.getuid() or st.st_mode & 0o077):
        raise OSError(f"not a private folder: {folder}")
    return folder


def _paths() -> tuple[str, str]:
    """This install folder's lock file and socket details file."""
    folder, tag = _own_dir(), install_tag()
    return os.path.join(folder, f"{tag}.lock"), os.path.join(folder, f"{tag}.json")


def _take_lock(path: str) -> int | None:
    """An open handle to path holding its lock, or None if another copy holds
    it. The system drops the lock when its holder exits, even by crashing."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.name == "nt":
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _drop_lock(fd: int):
    try:
        if os.name == "nt":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    except OSError:
        pass
    finally:
        os.close(fd)


def try_be_primary() -> bool:
    """True if this copy is to open the window: no other copy from its
    install folder runs. It then takes later copies' messages. Without a
    folder of its own it still opens the window, but takes no messages."""
    global _lock_fd
    try:
        lock_path, info_path = _paths()
        fd = _take_lock(lock_path)
    except OSError:
        return True
    if fd is None:
        return False
    _lock_fd = fd
    _start_listener(info_path)
    return True


def parse_message(data: bytes) -> str:
    """What a later copy sent, or '' unless data is one line: an nxm:// or
    modl:// link of at most MAX_LINK bytes, or a JSON object (a download
    request, which the receiver reads) of at most MAX_MESSAGE bytes."""
    if len(data) > MAX_MESSAGE:
        return ""
    lines = data.decode("utf-8", errors="replace").strip().splitlines()
    if len(lines) != 1:
        return ""
    line = lines[0].strip()
    if line.lower().startswith(LINK_SCHEMES):
        return line if len(line.encode("utf-8")) <= MAX_LINK else ""
    return line if line.startswith("{") else ""


def _mac(key: bytes, side: bytes, data: bytes) -> bytes:
    """Proof that side (b"client" or b"server") holds key, for data."""
    return hmac.new(key, side + data, hashlib.sha256).digest()


def _recv(conn: socket.socket, size: int, deadline: float) -> bytes:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("connection took too long")
    conn.settimeout(left)
    return conn.recv(size)


def _recv_exact(conn: socket.socket, size: int, deadline: float) -> bytes:
    data = b""
    while len(data) < size:
        chunk = _recv(conn, size - len(data), deadline)
        if not chunk:
            raise ConnectionError("closed early")
        data += chunk
    return data


def _recv_all(conn: socket.socket, limit: int, deadline: float) -> bytes:
    """What the other end sent before closing, stopping past limit."""
    data = b""
    while len(data) <= limit:
        chunk = _recv(conn, 64 * 1024, deadline)
        if not chunk:
            break
        data += chunk
    return data


def _send(conn: socket.socket, data: bytes, deadline: float):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("connection took too long")
    conn.settimeout(left)
    conn.sendall(data)


def _read_info(path: str) -> tuple[int, bytes]:
    """The running copy's port and key. OSError or ValueError if path does
    not hold them."""
    with open(path, encoding="utf-8") as f:
        info = json.load(f)
    if not isinstance(info, dict):
        raise ValueError("not socket details")
    port, key = info.get("port"), info.get("key")
    if not isinstance(port, int) or isinstance(port, bool) or not 0 < port < 65536 or (
            not isinstance(key, str)):
        raise ValueError("not socket details")
    key = bytes.fromhex(key)
    if len(key) != KEY_BYTES:
        raise ValueError("not socket details")
    return port, key


def _write_info(path: str, port: int, key: bytes):
    """Save the port and key where only this account can read them; whole or
    not at all."""
    temp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"port": port, "key": key.hex()}, f)
    os.replace(temp, path)


def _try_send(data: bytes) -> bool:
    """Hand data to the running copy, once it has proved it holds the key."""
    try:
        port, key = _read_info(_paths()[1])
        with socket.create_connection((HOST, port), timeout=TALK_SECONDS) as conn:
            deadline = time.monotonic() + TALK_SECONDS
            hello = _recv_exact(conn, len(MAGIC) + NONCE_BYTES, deadline)
            if hello[:len(MAGIC)] != MAGIC:
                return False
            challenge, mine = hello[len(MAGIC):], secrets.token_bytes(NONCE_BYTES)
            _send(conn, _mac(key, b"client", challenge) + mine, deadline)
            proof = _recv_exact(conn, MAC_BYTES, deadline)
            if not hmac.compare_digest(proof, _mac(key, b"server", challenge + mine)):
                return False
            _send(conn, data, deadline)
            conn.shutdown(socket.SHUT_WR)
            try:
                _recv(conn, 1, deadline)  # the running copy closes once it has read it
            except OSError:
                pass
            return True
    except (OSError, ValueError):
        return False


def send_to_primary(message: str) -> bool:
    """Send a link or a download request (one line) to the running copy of
    this install folder. Returns True on success."""
    allow_foreground()
    data = (message + "\n").encode("utf-8")
    deadline = time.monotonic() + SEND_WAIT
    while not _try_send(data):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)  # it may still be starting
    return True


def release_primary():
    """Stop taking messages and let another copy run. Harmless to call
    again."""
    global _running, _server, _lock_fd
    with _release_lock:
        _running = False
        if _server is not None:
            try:
                _server.close()
            except OSError:
                pass
            _server = None
            try:
                os.remove(_info_path)
            except OSError:
                pass
        if _lock_fd is not None:
            _drop_lock(_lock_fd)
            _lock_fd = None


def _start_listener(info_path: str):
    global _server, _info_path, _running, _accept_thread
    key = secrets.token_bytes(KEY_BYTES)
    server = None
    try:
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows: no other program may share it
            server.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        server.bind((HOST, 0))
        server.listen(MAX_CLIENTS)
        server.settimeout(ACCEPT_POLL)
        _write_info(info_path, server.getsockname()[1], key)
    except OSError:
        if server is not None:
            server.close()
        return  # a window, but no messages
    _server, _info_path, _running = server, info_path, True
    slots = threading.BoundedSemaphore(MAX_CLIENTS)
    _accept_thread = threading.Thread(target=_accept_loop, args=(server, key, slots),
                                      daemon=True)
    _accept_thread.start()


def _accept_loop(server: socket.socket, key: bytes, slots: threading.BoundedSemaphore):
    while _running:
        try:
            conn, _ = server.accept()
        except TimeoutError:
            continue
        except OSError:
            return  # closed by release_primary
        if not slots.acquire(blocking=False):
            conn.close()  # too many at once
            continue
        threading.Thread(target=_serve, args=(conn, key, slots), daemon=True).start()


def _serve(conn: socket.socket, key: bytes, slots: threading.BoundedSemaphore):
    try:
        deadline = time.monotonic() + TALK_SECONDS
        challenge = secrets.token_bytes(NONCE_BYTES)
        _send(conn, MAGIC + challenge, deadline)
        reply = _recv_exact(conn, MAC_BYTES + NONCE_BYTES, deadline)
        if not hmac.compare_digest(reply[:MAC_BYTES], _mac(key, b"client", challenge)):
            return  # does not hold the key: read nothing more
        _send(conn, _mac(key, b"server", challenge + reply[MAC_BYTES:]), deadline)
        message = parse_message(_recv_all(conn, MAX_MESSAGE, deadline))
    except OSError:
        return
    finally:
        conn.close()
        slots.release()
    if message:
        with _lock:
            handler = _on_receive
        if handler:
            handler(message)
