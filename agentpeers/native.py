"""Native transports. Never open or edit an agent's conversation database."""
import ctypes
from datetime import datetime
from functools import lru_cache
import hashlib
import json
import os
import platform
from pathlib import Path
import plistlib
import queue
import re
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import uuid

from . import __version__
from .config import setting, connection, connection_env
from .unixrpc import SharedServer
from .desktop_wake import enabled as desktop_wake_enabled

MAX_BYTES = 256_000
# Each attempt's seconds for any single app-server response: a child that answers nothing for that long is stalled and
# is replaced by a fresh read-only one. Pages of a large inventory each take seconds (183 chats: about 14 s in all on
# Dec 18, 2026), so the whole listing has its own, larger cap, shared by both attempts.
DISCOVERY_BUDGETS = (12, 12)
DISCOVERY_TOTAL = 30
# A retry is started only with at least this much of DISCOVERY_TOTAL left; less could not list anything.
DISCOVERY_MIN_RETRY = 5
SENDER_SHELLS = {"/bin/sh", "/bin/bash", "/bin/zsh"}
HOMEBREW_BASH = re.compile(r"/(?:opt/homebrew|usr/local)/Cellar/bash/[0-9]+(?:\.[0-9]+)+(?:_[0-9]+)?/bin/bash")


class Unavailable(Exception):
    """Known not submitted: safe to retry after the destination recovers."""

    def __init__(self, message, **diagnostics):
        super().__init__(message)
        self.diagnostics = diagnostics


class Unconfirmed(Exception):
    """Might have reached the destination. Do not automatically retry."""


class RetirementRefusal(Exception):
    """The pre-effect roster check refused delivery."""

    desktop_wake = False


def owned_path(path, kind):
    path = Path(path)
    info = path.lstat()
    if info.st_uid != os.getuid() or stat.S_ISLNK(info.st_mode):
        raise ValueError("destination must belong to this user and not be a symlink")
    if not kind(info.st_mode):
        raise ValueError("unexpected destination file type")
    return path


def claude_home():
    return connection().claude_home


@lru_cache(maxsize=1)
def _proc_pidpath():
    proc_pidpath = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidpath
    proc_pidpath.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
    proc_pidpath.restype = ctypes.c_int
    return proc_pidpath


def process(pid):
    """Return the parent PID and kernel executable path, or None when unreadable."""
    if sys.platform != "darwin":
        return None
    try:
        result = subprocess.run(["/bin/ps", "-o", "ppid=", "-p", str(pid)],
                                capture_output=True, text=True, timeout=5)
        parent = result.stdout.strip()
        if result.returncode or not parent.isdecimal():
            return None
        path = ctypes.create_string_buffer(4096)  # PROC_PIDPATHINFO_MAXSIZE
        size = _proc_pidpath()(pid, path, len(path))
    except (AttributeError, OSError, subprocess.SubprocessError):
        return None
    if not 0 < size < len(path) or size != len(path.value) or not path.value.startswith(b"/"):
        return None
    return int(parent), os.fsdecode(path.value)


def is_sender_shell(executable):
    # libproc reports the versioned Homebrew binary behind the launch symlink.
    return executable in SENDER_SHELLS or HOMEBREW_BASH.fullmatch(executable) is not None


def claude_ancestor(pid, *, snapshot=None):
    """Return the nearest Claude's PID, process info and verified session ID."""
    sessions = {row["pid"]: row["id"] for row in claude_sessions(require_start=True)}
    for _ in range(30):
        if pid < 2:
            return None
        info = process(pid)
        if info is None or (snapshot is not None and (pid not in snapshot or info[0] != snapshot[pid][0])):
            raise Unavailable("cannot verify the sender's process ancestry")
        parent, executable = info
        if is_sender_shell(executable) and pid not in sessions:
            pid = parent
            continue
        path = Path(executable)
        versioned_install = (path.parts[-3:-1] == ("claude", "versions")
                             and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", path.name))
        if path.name in {"claude", ".claude-wrapped"} or versioned_install:
            return pid, info, sessions.get(pid)
        if pid in sessions:
            raise Unavailable("cannot match the nearest Claude registration to a verified executable")
        # An unfamiliar executable could be Claude installed under another name.
        # It cannot prove that the caller belongs to a more distant ancestor.
        return None
    return None


def claude_sessions(*, require_start=False):
    registry = claude_home() / "sessions"
    try:
        paths = list(registry.iterdir())
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise Unavailable("cannot enumerate Claude's advertised registry; discovery is incomplete: " + str(exc)) from exc
    found = []
    for path in paths:
        if not path.name.endswith(".json"):
            continue
        try:
            owned_path(path, stat.S_ISREG)
            if path.stat().st_size > MAX_BYTES:
                continue
            data = json.loads(path.read_text())
            pid = data["pid"]
            if type(pid) is not int or pid < 2 or path.stem != str(pid):
                continue
            # Legacy rows can advertise routes, but cannot prove sender identity.
            recorded = data.get("procStart")
            if not recorded and require_start:
                continue
            sock = owned_path(data["messagingSocketPath"], stat.S_ISSOCK)
            try:
                os.kill(pid, 0)
            except PermissionError as exc:
                raise Unavailable("cannot verify Claude processes from this sandbox; use host access") from exc
            if recorded:
                if not isinstance(recorded, str):
                    raise Unavailable("Claude process identity format is unsupported; no message submitted")
                try:
                    start = subprocess.run(["/bin/ps", "-o", "lstart=", "-p", str(pid)],
                                           capture_output=True, text=True, timeout=3,
                                           env={**os.environ, "TZ": "UTC", "LC_ALL": "C"})
                except subprocess.TimeoutExpired as exc:
                    raise Unavailable("Claude process identity check timed out; discovery is incomplete") from exc
                if start.returncode != 0:
                    os.kill(pid, 0)  # A disappeared process is handled below.
                    raise Unavailable("cannot verify Claude process start time; use host access")
                try:
                    actual = datetime.strptime(" ".join(start.stdout.split()), "%a %b %d %H:%M:%S %Y")
                    recorded = datetime.strptime(" ".join(recorded.split()), "%a %b %d %H:%M:%S %Y")
                except ValueError as exc:
                    raise Unavailable("Claude process identity format is unsupported; no message submitted") from exc
                if actual != recorded:
                    continue
            found.append({"id": "claude:" + data["sessionId"], "runtime": "claude",
                          "name": data.get("name") or str(pid), "name_address": data.get("name"), "cwd": data.get("cwd"),
                          "status": data.get("status", "unknown"), "pid": pid,
                          "socket": str(sock), "version": data.get("version")})
        except (FileNotFoundError, ProcessLookupError):
            # The advertised entry, socket, or process disappeared during discovery.
            continue
        except (OSError, subprocess.SubprocessError) as exc:
            raise Unavailable("cannot read Claude's advertised registry; discovery is incomplete: " + str(exc)) from exc
        except (ValueError, KeyError, TypeError):
            continue
    return found


class AppServer:
    """Use the read-only JSON-RPC API for stored Codex discovery."""
    def __init__(self, timeout=12, deadline=None, *, binary=None):
        self.timeout = timeout
        self.deadline = deadline
        self.binary = binary

    def __enter__(self):
        command = [self.binary or setting("CODEX", "codex"), "app-server"]
        self.proc = subprocess.Popen(command,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True, env=connection_env())
        self.lines = queue.Queue()
        def read():
            for line in self.proc.stdout:
                if len(line) <= 4_000_000:
                    self.lines.put(line)
            self.lines.put(None)
        threading.Thread(target=read, daemon=True).start()
        try:
            self.call("initialize", {"clientInfo": {"name": "agentpeers", "version": __version__},
                                     "capabilities": {"experimentalApi": True}})
            self.proc.stdin.write(json.dumps({"method": "initialized"}) + "\n")
            self.proc.stdin.flush()
        except Exception:
            self.__exit__()
            raise
        return self

    def call(self, method, params):
        deadline = time.monotonic() + self.timeout
        if self.deadline is not None:
            deadline = min(deadline, self.deadline)
        if time.monotonic() >= deadline:
            raise Unavailable("Codex discovery time budget exhausted", code="codex_discovery_timeout",
                              stage="discovery", submission_attempted=False)
        ident = uuid.uuid4().hex
        self.proc.stdin.write(json.dumps({"id": ident, "method": method, "params": params}) + "\n")
        self.proc.stdin.flush()
        while time.monotonic() < deadline:
            try:
                line = self.lines.get(timeout=max(.01, deadline - time.monotonic()))
            except queue.Empty as exc:
                raise Unavailable("Codex app-server response timed out", code="codex_discovery_timeout",
                                  stage="discovery", submission_attempted=False) from exc
            if line is None:
                raise Unavailable("Codex app-server connection exited")
            value = json.loads(line)
            if value.get("id") == ident:
                if "error" in value:
                    raise Unavailable("Codex app-server rejected request: " + str(value["error"]))
                return value["result"]
        raise Unavailable("Codex discovery timed out", code="codex_discovery_timeout",
                          stage="discovery", submission_attempted=False)

    def __exit__(self, *args):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.proc.stdin.close()
        self.proc.stdout.close()


def _loaded_thread_pages(client):
    """Only live shared-server threads; never resume or load a stored chat."""
    seen, cursor = set(), None
    while True:
        result = client.call("thread/loaded/list", {"cursor": cursor, "limit": 100})
        yield set(result["data"])
        cursor = result.get("nextCursor")
        if not cursor:
            return
        if cursor in seen:
            raise Unavailable("Codex loaded-thread listing repeated a cursor")
        seen.add(cursor)


def loaded_threads(client):
    return {ident for page in _loaded_thread_pages(client) for ident in page}


def shared_threads():
    with SharedServer() as client:
        return loaded_threads(client)


def send_codex(destination, envelope, *, before_effect=None):
    """Prefer a loaded shared-server thread, then the separate desktop owner.

    Fallback is allowed only before submitting any message payload. A closed
    unloaded task is never silently resumed in a new server process.
    """
    ident = destination["id"].split(":", 1)[1]
    shared_target_loaded = None
    client = SharedServer()
    try:
        client.__enter__()
    except (Unavailable, OSError, ValueError, KeyError):
        client = None
    if client is not None:
        try:
            try:
                for page in _loaded_thread_pages(client):
                    if ident in page:
                        shared_target_loaded = True
            except (Unavailable, OSError, ValueError, KeyError):
                # An earlier match still verifies identity. Submission requires
                # a completed scan, and a partial miss leaves state unknown.
                present = False
            else:
                present = shared_target_loaded is True
                shared_target_loaded = present
            if present:
                try:
                    params = {
                        "threadId": ident, "input": [],
                        "toolOutput": {"name": "agentpeers", "output": json.dumps(envelope, ensure_ascii=False)}
                    }
                    if before_effect is not None:
                        before_effect()
                    result = client.call("turn/start", params)
                    return {"transport": "codex-shared-server", "ack": result,
                            "note": "Native tool output accepted; explicit receiver read still required"}
                except (Unavailable, OSError, ValueError, KeyError) as exc:
                    raise Unconfirmed("shared-server submission outcome unknown; no fallback: " + str(exc)) from exc
        finally:
            client.__exit__()
    try:
        with Desktop() as desktop:
            return desktop.send(destination, envelope, before_effect=before_effect)
    except Unavailable as exc:
        shared_reason = ("target was observed on the shared server but the loaded-thread listing did not complete"
                         if shared_target_loaded is True else "target is not verified loaded on the shared server")
        raise Unavailable("No AgentPeers receive route: " + shared_reason + " "
                          "and the desktop adapter is unavailable. Native Codex session messaging may still work; "
                          "use it first for Codex-to-Codex within existing authorization. " + str(exc),
                          **{**exc.diagnostics, "session_id": destination["id"],
                             "shared_target_loaded": shared_target_loaded}) from exc


def stored_codex_sessions(budget, *, exact_id=None, deadline=None):
    """Return one exact match as soon as found, or the complete stored listing."""
    rows, seen = [], set()
    # `budget` bounds each response (a stalled child); `deadline` bounds the whole listing, initialization and every
    # page, so a slow server cannot add a full timeout for every page. A retry uses a fresh read-only process.
    deadline = time.monotonic() + budget if deadline is None else deadline
    with AppServer(timeout=budget, deadline=deadline) as client:
        cursor = None
        while True:
            params = {"limit": 100, "archived": False}
            if cursor:
                params["cursor"] = cursor
            result = client.call("thread/list", params)
            page = result.get("data", [])
            if exact_id is not None:
                for row in page:
                    if "codex:" + row["id"] == exact_id:
                        return [row]
            rows.extend(page)
            cursor = result.get("nextCursor")
            if not cursor:
                break
            if cursor in seen:
                raise Unavailable("Codex discovery repeated a page cursor")
            seen.add(cursor)
    return rows


def _codex_session_row(row, *, live=False, desktop_note=None):
    stored_status = desktop_note or "AgentPeers reachability unverified; native Codex messaging may be available"
    return {"id": "codex:" + row["id"], "runtime": "codex",
            "surface": "shared-server" if live else "desktop-or-stored",
            "name": row.get("name") or row.get("preview") or row["id"], "name_address": row.get("name"),
            "cwd": row.get("cwd"), "status": "live shared server" if live else stored_status}


def _exact_loaded_codex_session(client, exact_id):
    if not exact_id.startswith("codex:"):
        return []
    ident = exact_id.removeprefix("codex:")
    for page in _loaded_thread_pages(client):
        if ident not in page:
            continue
        # The loaded ID already establishes identity. Metadata is best effort.
        row = {"id": ident}
        try:
            thread = client.call("thread/read", {"threadId": ident, "includeTurns": False})["thread"]
            if thread["id"] == ident:
                row = thread
        except (Unavailable, OSError, ValueError, KeyError, TypeError):
            pass
        return [_codex_session_row(row, live=True)]
    return []


def codex_sessions(*, exact_id=None):
    """List the complete inventory, or look for evidence of one exact ID."""
    deadline = time.monotonic() + DISCOVERY_TOTAL
    for attempt, budget in enumerate(DISCOVERY_BUDGETS, 1):
        try:
            rows = stored_codex_sessions(budget, exact_id=exact_id, deadline=deadline)
            break
        except Unavailable as exc:
            if exc.diagnostics.get("code") != "codex_discovery_timeout":
                raise
            last = attempt == len(DISCOVERY_BUDGETS)
            if last or deadline - time.monotonic() < DISCOVERY_MIN_RETRY:
                what = ("timed out after two read-only attempts" if attempt == 2 else
                        "did not finish within %g s in one read-only attempt" % DISCOVERY_TOTAL)
                raise Unavailable("Codex session discovery " + what + ". "
                                  "Receiving state is unknown; no message was submitted. "
                                  "Use an exact previously verified session ID for authorized contact.",
                                  code="codex_discovery_timeout", stage="discovery", attempts=attempt,
                                  session_state="unknown", submission_attempted=False) from exc
    if exact_id is not None:
        for row in rows:
            if "codex:" + row["id"] == exact_id:
                # Stored discovery already proves local identity. The shared
                # server is only needed for other IDs or a complete inventory.
                return [_codex_session_row(row)]

    # A fresh terminal can be loaded and named before its first saved turn.
    # Include public metadata for loaded IDs absent from the saved-chat listing,
    # otherwise a duplicate live name could be mistaken for a unique address.
    rows = {row["id"]: row for row in rows}
    live = set()
    client = SharedServer()
    try:
        client.__enter__()
    except (Unavailable, FileNotFoundError) as exc:
        # Only a missing socket establishes absence. A failed handshake can
        # hide a loaded name even when there are no stored rows.
        if not isinstance(exc, FileNotFoundError) and not isinstance(exc.__cause__, FileNotFoundError):
            raise
    else:
        try:
            if exact_id is not None:
                return _exact_loaded_codex_session(client, exact_id)
            live = loaded_threads(client)
            for ident in live - rows.keys():
                rows[ident] = client.call("thread/read", {"threadId": ident, "includeTurns": False})["thread"]
        finally:
            client.__exit__()
    if exact_id is not None:
        return []
    desktop_note = desktop_unreachable_note()
    return [_codex_session_row(row, live=row["id"] in live, desktop_note=desktop_note)
            for row in rows.values()]


# Codex desktop builds inspected and found to ship no desktop IPC router: the
# methods Desktop uses are absent from the app and nothing listens on the
# socket. Only these exact builds are diagnosed as lacking IPC; a newer build
# is reported as unverified, and a successful connection always wins.
DESKTOP_INSPECTED_WITHOUT_IPC = ("26.1117.31558",)

RECEIVE_GUIDANCE = ("To let a chat receive in a terminal, first stop its active session in the app: let any running "
                    "turn finish, then close the chat there. Closing it may not release it, so next confirm the app "
                    "has released the chat: no app process holds its rollout file (check with lsof on that file). "
                    "If the release cannot be confirmed, do not resume the chat in a terminal. Only after it is "
                    "confirmed, run it in a terminal on the shared server (codex app-server daemon start, then "
                    "codex resume <chat id>).")


def codex_desktop_app(roots=None):
    """Installed Codex desktop (bundle com.openai.codex), or None. Reads Info.plist only."""
    for base in roots or (Path("/"), Path.home()):
        for name in ("Codex.app", "ChatGPT.app"):
            app = base / "Applications" / name
            try:
                with (app / "Contents" / "Info.plist").open("rb") as source:
                    info = plistlib.load(source)
            except (OSError, ValueError, plistlib.InvalidFileException):
                continue
            if info.get("CFBundleIdentifier") == "com.openai.codex":
                return {"path": str(app), "version": str(info.get("CFBundleShortVersionString") or "")}
    return None


def _version(text):
    return tuple(int(part) for part in text.split("."))


def desktop_ipc_finding(app):
    """'inspected' for a build inspected without desktop IPC, 'newer' for a later uninspected build, else None."""
    try:
        version = app["version"]
        if version in DESKTOP_INSPECTED_WITHOUT_IPC:
            return "inspected"
        if _version(version) > max(_version(v) for v in DESKTOP_INSPECTED_WITHOUT_IPC):
            return "newer"
    except (KeyError, TypeError, ValueError):
        pass
    return None


def desktop_ipc_unsupported(error, path=None):
    """A structured failure for a refused or missing socket on an inspected or later build, else None."""
    if not isinstance(error, (ConnectionRefusedError, FileNotFoundError)):
        return None
    app = codex_desktop_app()
    finding = app and desktop_ipc_finding(app)
    if not finding:
        return None
    inspected = DESKTOP_INSPECTED_WITHOUT_IPC[-1]
    observed = "Desktop IPC connection failed" + (" at " + str(path) if path else "") + ": " + str(error) + ". "
    if finding == "inspected":
        diagnosis = ("Codex desktop " + app["version"] + " (" + app["path"] + ") is a build inspected without a "
                     "desktop IPC router, so AgentPeers cannot deliver to its chats. ")
        code = "desktop_ipc_unsupported"
    else:
        diagnosis = ("Codex desktop " + app["version"] + " (" + app["path"] + ") is newer than the inspected build "
                     + inspected + ", which has no desktop IPC router; whether this build has one is unverified. ")
        code = "desktop_connection_unavailable"
    return Unavailable(observed + diagnosis + "Live delivery was not attempted. " + RECEIVE_GUIDANCE,
                       code=code, desktop_connected=False, desktop_app=app["path"], desktop_version=app["version"],
                       desktop_ipc_inspected_absent_in=inspected, connection_error=str(error),
                       live_delivery_attempted=False)


def desktop_unreachable_note():
    """Filesystem and connect-only probe for session listings; sends nothing."""
    app = codex_desktop_app()
    finding = app and desktop_ipc_finding(app)
    if not finding:
        return None
    probe = socket.socket(socket.AF_UNIX)
    probe.settimeout(1)
    try:
        probe.connect(str(connection().codex_home / "ipc" / "ipc.sock"))
        return None
    except OSError as exc:
        if not desktop_ipc_unsupported(exc):
            return None
        if finding == "inspected":
            return ("not reachable by AgentPeers: desktop IPC connection failed, and Codex desktop " + app["version"] +
                    " was inspected without desktop IPC; reachable only if loaded on the shared server")
        return ("AgentPeers reachability unverified: desktop IPC connection failed on Codex desktop " + app["version"] +
                ", newer than the inspected build without desktop IPC; reachable if loaded on the shared server")
    finally:
        probe.close()


class Desktop:
    """Experimental desktop IPC, observed on app 26.1007.30912.

    This is NOT a published OpenAI API. Only discover, steer and start are used.
    Explicit desktop-wake opt-in can open a chat using its native app link.
    Never take terminal ownership, interrupt, modify settings, or answer approvals.
    """
    def __init__(self, timeout=15):
        self.timeout = timeout

    def __enter__(self):
        home = connection().codex_home
        path = home / "ipc" / "ipc.sock"
        try:
            owned_path(path, stat.S_ISSOCK)
            self.sock = socket.socket(socket.AF_UNIX)
            self.sock.settimeout(self.timeout)
            self.sock.connect(str(path))
        except OSError as exc:
            if hasattr(self, "sock"):
                self.sock.close()
            unsupported = desktop_ipc_unsupported(exc, path)
            if unsupported:
                raise unsupported from exc
            raise Unavailable("Cannot connect to Codex desktop IPC; this does not prove the app is closed. " + str(exc),
                              code="desktop_connection_unavailable", desktop_connected=False) from exc
        try:
            result = self.call("initialize", {"clientType": "agentpeers"}, 0)
            self.client_id = result["result"]["clientId"]
        except (OSError, ValueError, KeyError) as exc:
            self.sock.close()
            raise Unavailable("Desktop IPC handshake failed; app state is unknown. " + str(exc),
                              code="desktop_handshake_failed", desktop_connected=None) from exc
        return self

    def exact(self, length):
        data = b""
        while len(data) < length:
            part = self.sock.recv(length - len(data))
            if not part:
                raise ConnectionError("desktop connection closed")
            data += part
        return data

    def call(self, method, params, version, target=None):
        rid = uuid.uuid4().hex
        value = {"type": "request", "requestId": rid, "method": method,
                 "params": params, "version": version}
        if hasattr(self, "client_id"):
            value["sourceClientId"] = self.client_id
        if target:
            value["targetClientId"] = target
        body = json.dumps(value).encode()
        self.sock.sendall(struct.pack("<I", len(body)) + body)
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            self.sock.settimeout(max(.01, deadline - time.monotonic()))
            length = struct.unpack("<I", self.exact(4))[0]
            if length > 4_000_000:
                raise ValueError("desktop frame exceeds limit")
            response = json.loads(self.exact(length))
            if response.get("requestId") == rid:
                return response
            if response.get("type") == "client-discovery-request":
                no = {"type": "client-discovery-response", "requestId": response["requestId"],
                      "response": {"canHandle": False}}
                data = json.dumps(no).encode()
                self.sock.sendall(struct.pack("<I", len(data)) + data)
        raise TimeoutError("desktop response timed out")

    def owner(self, ident):
        try:
            result = self.call("thread-owner-discovery", {"hostId": "local", "conversationId": ident}, 1)
        except (OSError, TimeoutError, ValueError) as exc:
            # Only discovery has run: no message payload has left this process.
            raise Unavailable("Desktop IPC connected, but receiver discovery failed; chat ownership is unknown. "
                              "No message submitted: " + str(exc), code="desktop_owner_discovery_failed",
                              desktop_connected=True, desktop_owner_found=None) from exc
        if result.get("resultType") != "success":
            raise Unavailable("Desktop IPC connected, but no compatible receiving owner answered for this chat; "
                              "the app being open does not make every saved chat reachable. No message submitted. "
                              "This does not establish native Codex chat availability. For Codex-to-Codex "
                              "use the host's native session messaging first (send_message_to_thread when available), "
                              "within existing human authorization. For Claude-to-Codex verify a loaded shared-server "
                              "terminal or compatible desktop owner; never silently resume a stored chat.",
                              code="desktop_owner_missing", desktop_connected=True, desktop_owner_found=False)
        if result.get("result", {}).get("supportsUntrustedAppInput") is not True:
            raise Unavailable("desktop owner lacks untrusted input support; adapter incompatible",
                              code="desktop_owner_incompatible", desktop_connected=True, desktop_owner_found=True)
        return result["handledByClientId"]

    def wake(self, ident, *, before_effect=None):
        """Open only a confirmed stored local chat, with no prompt in the URL.

        The app owns any resume and its normal admission/permissions. A launch
        return code is never delivery evidence; require a compatible receiver.
        """
        if platform.system() != "Darwin":
            raise Unavailable("Desktop wake currently requires macOS", code="desktop_wake_unsupported")
        ident = str(uuid.UUID(ident))
        try:
            with AppServer() as client:
                thread = client.call("thread/read", {"threadId": ident, "includeTurns": False})["thread"]
            if thread["id"] != ident:
                raise ValueError("stored chat ID mismatch")
            if "archived_sessions" in Path(thread.get("path") or "").parts:
                raise ValueError("archived chats are not opened automatically")
            if before_effect is not None:
                before_effect()
            result = subprocess.run(["/usr/bin/open", "-g", "codex://threads/" + ident],
                                    capture_output=True, timeout=5)
            if result.returncode:
                raise ValueError("native app link could not be opened")
        except (OSError, ValueError, KeyError, Unavailable, subprocess.SubprocessError) as exc:
            raise Unavailable("Could not open the destination chat; no message submitted: " + str(exc),
                              code="desktop_wake_failed") from exc
        deadline = time.monotonic() + 30
        while True:
            try:
                return self.owner(ident)
            except Unavailable as exc:
                if exc.diagnostics.get("code") != "desktop_owner_missing":
                    raise
                if time.monotonic() >= deadline:
                    raise Unavailable("Opened the chat but no compatible receiver became available; "
                                      "no message submitted. No automatic retry.", code="desktop_wake_failed",
                                      desktop_connected=True, desktop_owner_found=False) from exc
                time.sleep(.25)

    def send(self, destination, envelope, *, before_effect=None):
        ident = destination["id"].split(":", 1)[1]
        woke = False
        try:
            owner = self.owner(ident)
        except Unavailable as exc:
            if exc.diagnostics.get("code") != "desktop_owner_missing" or not desktop_wake_enabled():
                raise
            owner = self.wake(ident, before_effect=before_effect)
            woke = True
        # The peer message is a tool result, never a human/user instruction.
        output = {"name": "agentpeers", "output": json.dumps(envelope, ensure_ascii=False)}
        restore = {"id": envelope["id"], "text": "Peer message", "createdAt": int(time.time()*1000),
                   "cwd": destination.get("cwd"),
                   "context": {"prompt": "", "workspaceRoots": [], "addedFiles": [],
                               "fileAttachments": [], "imageAttachments": [], "ideContext": None}}
        try:
            if before_effect is not None:
                before_effect()
            result = self.call("thread-follower-steer-turn", {
                "conversationId": ident, "input": [], "toolOutput": output,
                "restoreMessage": restore, "clientUserMessageId": envelope["id"], "attachments": []
            }, 1, owner)
            if result.get("resultType") == "success":
                return {"transport": "desktop-steer", "ack": result.get("result"), "desktop_wake": woke}
            error = str(result.get("error", ""))
            # Start only after an explicit rejection saying no turn is active.
            if not ("not being streamed" in error or "not currently running" in error
                    or "active turn" in error and "ended" in error):
                raise Unconfirmed("desktop steer rejected: " + error)
            if before_effect is not None:
                before_effect()
            result = self.call("thread-follower-start-turn", {
                "conversationId": ident, "turnStart": {
                    "request": {"threadId": ident, "input": [], "toolOutput": output,
                                "clientUserMessageId": envelope["id"]},
                    "context": {"restoreMessage": restore}
                }
            }, 2, owner)
            if result.get("resultType") != "success":
                raise Unconfirmed("desktop start rejected: " + str(result.get("error")))
            return {"transport": "desktop-start", "ack": result.get("result"), "desktop_wake": woke}
        except RetirementRefusal as exc:
            exc.desktop_wake = woke
            raise
        except (OSError, TimeoutError, ValueError) as exc:
            raise Unconfirmed("desktop submission outcome unknown: " + str(exc)) from exc

    def __exit__(self, *args):
        self.sock.close()


def receive_route(actor):
    """Read-only return-route candidate. Never send, resume or infer delivery.

    The shorter RPC timeouts keep missing owners from delaying every send by
    the transport's full timeout. A failed probe is a warning, never a reroute.
    """
    result = {"session_id": actor, "status": "unavailable", "transport": None,
              "checked_at": time.time(), "proof": "candidate only; a live read receipt is still required"}
    if actor.startswith("claude:"):
        try:
            if any(row["id"] == actor for row in claude_sessions()):
                result.update(status="available", transport="claude-native-inbox")
        except Exception:
            result["status"] = "unknown"
    elif actor.startswith("codex:"):
        ident = actor.split(":", 1)[1]
        shared_target_loaded = None
        try:
            with SharedServer(timeout=2) as client:
                shared_target_loaded = ident in loaded_threads(client)
                if shared_target_loaded:
                    result.update(status="available", transport="codex-shared-server")
                    return result
        except Exception:
            pass
        try:
            with Desktop(timeout=2) as desktop:
                desktop.owner(ident)
            result.update(status="available", transport="desktop")
        except Unavailable as exc:
            result["diagnostics"] = {**exc.diagnostics, "shared_target_loaded": shared_target_loaded}
            if exc.diagnostics.get("code") == "desktop_owner_missing" and desktop_wake_enabled():
                result.update(status="wake_required", desktop_wake=True,
                              note="Desktop wake is enabled; an actual send can open this chat. Not delivery proof.")
                return result
            if exc.diagnostics.get("code") != "desktop_owner_missing" or shared_target_loaded is None:
                result["status"] = "unknown"
        except Exception:
            result["status"] = "unknown"
    else:
        result["status"] = "unknown"
    return result


def send_claude(destination, envelope, *, before_effect=None):
    path = owned_path(destination["socket"], stat.S_ISSOCK)
    key = claude_home() / "sessions" / (
        str(destination["pid"]) + "." + hashlib.sha256(str(path).encode()).hexdigest() + ".key")
    # Claude hashes its advertised pathname, not realpath (/tmp aliases differ on macOS).
    # Read solely for native peer classification. Never log or persist this token.
    try:
        owned_path(key, stat.S_ISREG)
        if key.stat().st_size > 4096 or key.stat().st_mode & 0o077:
            raise ValueError("invalid credential file")
        token = json.loads(key.read_text())["peerToken"]
        if not isinstance(token, str) or not token or len(token) > 1024:
            raise ValueError("invalid peer token")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise Unavailable("native peer credential unavailable; no message submitted") from exc
    serialized = json.dumps(envelope, ensure_ascii=False).replace("<", "\\u003c")
    content = ("<cross-session-message from-name=\"agentpeers\">\n" +
               serialized + "\n</cross-session-message>")
    payload = {"type": "user", "message": {"role": "user", "content": content},
               "msgV": 1, "msg_id": "cc-msg-" + envelope["id"].replace("-", ""), "priority": "next"}
    conn = socket.socket(socket.AF_UNIX)
    conn.settimeout(5)
    try:
        try:
            conn.connect(str(path))
        except OSError as exc:
            raise Unavailable("Claude session cannot be reached: " + str(exc)) from exc
        data = (json.dumps({"type": "auth", "token": token}) + "\n" + json.dumps(payload) + "\n").encode()
        if before_effect is not None:
            before_effect()
        try:
            conn.sendall(data)
            conn.shutdown(socket.SHUT_WR)
        except OSError as exc:
            raise Unconfirmed("Claude write outcome unknown: " + str(exc)) from exc
    finally:
        conn.close()
    return {"transport": "claude-native-inbox", "note": "socket write completed; authentication, inbound hold/refusal/read unknown until ACK"}
