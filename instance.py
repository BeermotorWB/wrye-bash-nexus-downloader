"""Single-instance gate: a Windows mutex picks the running copy, and a named
pipe carries a browser link, or Wrye Bash's download request, from a later
copy to it.

One running copy per install folder: the mutex and the pipe are named after
the folder the copy runs from, where its settings (and so its download
folder) are kept. A copy hands links only to a running copy from its own
folder - with one Wrye Bash per game install, the browser's link goes to the
registered copy and Wrye Bash's requests to the copy in its own Apps folder,
never to another install's window.

Nothing listens on a network port. The pipe refuses clients on other
computers, and with Windows's default pipe security only this account,
administrators and SYSTEM may write to it. It takes one line per connection:
an nxm:// or modl:// link, or a JSON object, and nothing else."""
import ctypes
import hashlib
import os
import sys
import threading
from ctypes import wintypes

from focus import allow_foreground

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

# The install folder's tag is added to both; the session number to the pipe,
# as the mutex is per Windows session too
MUTEX_BASE = "WryeBashNXMDownloader_SingleInstance"
PIPE_BASE = r"\\.\pipe\WryeBashNXMDownloader"
LINK_SCHEMES = ("nxm://", "modl://")
# Longest link taken; Nexus's links are a few hundred bytes
MAX_LINK = 16 * 1024
# Longest message taken: a download request lists every file it wants
MAX_MESSAGE = 256 * 1024
# How long a later copy waits for a busy pipe, in milliseconds
SEND_WAIT_MS = 2000

ERROR_ALREADY_EXISTS = 183
ERROR_PIPE_BUSY = 231
ERROR_NO_DATA = 232
ERROR_PIPE_CONNECTED = 535
PIPE_ACCESS_INBOUND = 0x00000001
FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
PIPE_TYPE_BYTE = PIPE_READMODE_BYTE = PIPE_WAIT = 0
PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
PIPE_UNLIMITED_INSTANCES = 255
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value


def _fn(name, restype, *argtypes):
    func = getattr(kernel32, name)
    func.restype, func.argtypes = restype, list(argtypes)
    return func


_DWORD_P = ctypes.POINTER(wintypes.DWORD)
_CreateNamedPipeW = _fn("CreateNamedPipeW", wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD,
                        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                        wintypes.DWORD, wintypes.LPVOID)
_ConnectNamedPipe = _fn("ConnectNamedPipe", wintypes.BOOL, wintypes.HANDLE, wintypes.LPVOID)
_DisconnectNamedPipe = _fn("DisconnectNamedPipe", wintypes.BOOL, wintypes.HANDLE)
_CreateFileW = _fn("CreateFileW", wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD,
                   wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                   wintypes.HANDLE)
_ReadFile = _fn("ReadFile", wintypes.BOOL, wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                _DWORD_P, wintypes.LPVOID)
_WriteFile = _fn("WriteFile", wintypes.BOOL, wintypes.HANDLE, wintypes.LPCVOID, wintypes.DWORD,
                 _DWORD_P, wintypes.LPVOID)
_WaitNamedPipeW = _fn("WaitNamedPipeW", wintypes.BOOL, wintypes.LPCWSTR, wintypes.DWORD)
_CloseHandle = _fn("CloseHandle", wintypes.BOOL, wintypes.HANDLE)
_GetCurrentProcessId = _fn("GetCurrentProcessId", wintypes.DWORD)
_ProcessIdToSessionId = _fn("ProcessIdToSessionId", wintypes.BOOL, wintypes.DWORD, _DWORD_P)

_mutex_handle = None
_pipe_name = ""
_running = False
_accept_thread: threading.Thread | None = None
_on_receive = None
_lock = threading.Lock()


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


def mutex_name() -> str:
    """The mutex of this install folder."""
    return f"{MUTEX_BASE}_{install_tag()}"


def try_be_primary() -> bool:
    """Attempt to acquire this install folder's mutex. Returns True if
    primary."""
    global _mutex_handle
    handle = kernel32.CreateMutexW(None, False, mutex_name())
    if not handle:
        return False
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return False
    _mutex_handle = handle
    _start_listener()
    return True


def pipe_name() -> str:
    """The pipe of this install folder in this Windows session."""
    base = f"{PIPE_BASE}-{install_tag()}"
    session = wintypes.DWORD()
    if not _ProcessIdToSessionId(_GetCurrentProcessId(), ctypes.byref(session)):
        return base
    return f"{base}-{session.value}"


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


def _open_client(name: str):
    """A write handle to the pipe, or None if there is none to talk to."""
    for _ in range(3):
        handle = _CreateFileW(name, GENERIC_WRITE, 0, None, OPEN_EXISTING, 0, None)
        if handle != INVALID_HANDLE_VALUE:
            return handle
        if ctypes.get_last_error() != ERROR_PIPE_BUSY or not _WaitNamedPipeW(name, SEND_WAIT_MS):
            return None
    return None


def send_to_primary(message: str) -> bool:
    """Send a link or a download request (one line) to the running primary
    instance. Returns True on success."""
    allow_foreground()
    handle = _open_client(pipe_name())
    if handle is None:
        return False
    data = (message + "\n").encode("utf-8")
    written = wintypes.DWORD()
    try:
        return bool(_WriteFile(handle, data, len(data), ctypes.byref(written), None)) and (
            written.value == len(data))
    finally:
        _CloseHandle(handle)


def release_primary():
    """Release mutex and stop listener. Harmless to call again."""
    global _mutex_handle, _running
    if _running:
        _running = False
        # Wake the waiting listener so it sees it is to stop
        handle = _open_client(_pipe_name)
        if handle is not None:
            _CloseHandle(handle)
    if _mutex_handle:
        kernel32.CloseHandle(_mutex_handle)
        _mutex_handle = None


def _new_pipe(first: bool):
    """A new instance of the pipe. first: fail if the name is already taken,
    so no other program can be listening on it."""
    open_mode = PIPE_ACCESS_INBOUND | (FILE_FLAG_FIRST_PIPE_INSTANCE if first else 0)
    pipe_mode = PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS
    handle = _CreateNamedPipeW(_pipe_name, open_mode, pipe_mode, PIPE_UNLIMITED_INSTANCES,
                               0, MAX_LINK, 0, None)
    if handle == INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


def _start_listener():
    global _pipe_name, _running, _accept_thread
    _pipe_name = pipe_name()
    try:
        pipe = _new_pipe(first=True)
    except OSError:
        return  # another program holds the name: take no links through it
    _running = True
    _accept_thread = threading.Thread(target=_accept_loop, args=(pipe,), daemon=True)
    _accept_thread.start()


def _accept_loop(pipe):
    while True:
        if not _ConnectNamedPipe(pipe, None) and ctypes.get_last_error() not in (
                ERROR_PIPE_CONNECTED, ERROR_NO_DATA):
            _CloseHandle(pipe)
            return
        if not _running:
            _CloseHandle(pipe)
            return
        # Make the next instance while this one is still open, so the name
        # is never free for another program to take
        try:
            next_pipe = _new_pipe(first=False)
        except OSError:
            next_pipe = None
        threading.Thread(target=_serve, args=(pipe,), daemon=True).start()
        if next_pipe is None:
            return
        pipe = next_pipe


def _serve(pipe):
    try:
        message = parse_message(_read_all(pipe))
    finally:
        _DisconnectNamedPipe(pipe)
        _CloseHandle(pipe)
    if message:
        with _lock:
            handler = _on_receive
        if handler:
            handler(message)


def _read_all(pipe) -> bytes:
    """What the client wrote before closing, stopping past MAX_MESSAGE."""
    data = b""
    buf = ctypes.create_string_buffer(4096)
    got = wintypes.DWORD()
    while len(data) <= MAX_MESSAGE:
        if not _ReadFile(pipe, buf, len(buf), ctypes.byref(got), None) or not got.value:
            break  # the client closed the pipe
        data += buf.raw[:got.value]
    return data
