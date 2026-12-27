"""stdio launcher for EyeScope's local MCP server.

MCP clients spawn this process. It finds the running engine, reads the
user-scoped secret from the app data directory, and proxies stdio to
``POST /mcp`` on 127.0.0.1. The secret is never written to a client config
and never printed.

Opening the client does not start the engine. A tool call does. If the
engine is not listening then, this tries the launch record the app wrote
(``mcp-app.json``) and then the known install paths. When that does not
bring the engine up, the tool call gets a visible Open EyeScope error.
The handshake and the tool list are answered here from ``catalog.json``, so a
client can connect while the engine is stopped. ``build_mcpb.py`` generates that
file from the server, and it ships in the app and in the registry bundle.

The engine keeps one MCP session per client. The launcher opens that session
itself when the client connected before the engine was up, and opens a new one
when the engine restarts, so the client never has to reconnect.

Before the first forwarded call the launcher checks the engine's contract
version and build against ``build.json``, which packaging writes next to this
file. A different contract is an error. An engine from an older build is
replaced by opening the app this launcher ships in; the app hands the engine
over and the tool result says so. A launcher older than the engine asks the
user to reconnect the agent. A dev checkout and the registry bundle
(``mcp/eyescope.mcpb``) have no ``build.json``; they belong to no app build and
check the contract only.

The launcher registers with ``holdsEngine: false``: a connected agent is listed
in the menu bar but does not keep the engine or its models loaded.

When nobody is signed in, a tool call returns a sign-in link: URL mode
elicitation for a client that supports it, and a tool error with the link for
the rest. MCP's OAuth flow does not apply to stdio.
"""

from __future__ import annotations

import base64
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

OPEN_EYESCOPE = "Open EyeScope. The local engine is not running."
NO_ANSWER = (
    "EyeScope did not answer, so this call may or may not have finished. "
    "Check the library before you repeat a call that changes something."
)
SECRET_MISSING = "Open EyeScope. The local secret is not available."
# Keep in sync with MCP_SIGN_IN_REQUIRED_MESSAGE in backend.app.mcp.auth.
SIGN_IN_REQUIRED = (
    "Sign in to EyeScope to use agents. Open EyeScope and sign in, "
    "or use Sign in from the menu bar icon if the app is in the background."
)
SIGN_IN_PAGE = "/api/v1/mcp/sign-in/help"
URL_ELICITATION_REQUIRED = -32042
PRODUCT_DIRS = ("eyescope-organizer-dev", "eyescope-organizer", "Eyescope")
ENGINE_CONTRACT_VERSION = 1
BUILD_FILE = Path(__file__).with_name("build.json")
CATALOG_FILE = Path(__file__).with_name("catalog.json")
UNKNOWN_SHA = "unknown"
MCP_SESSION_HEADER = "mcp-session-id"
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
# Cursor sends these as soon as the process starts. They must not launch EyeScope.
QUIET_METHODS = frozenset({
    "initialize",
    "ping",
    "tools/list",
    "resources/list",
    "prompts/list",
    "resources/templates/list",
})
_SERVER_ICONS: list[dict] | None = None


class EngineDown(Exception):
    pass


class EngineGone(Exception):
    """Nothing listens on the engine's port any more, so the message was not delivered."""


class SessionLost(Exception):
    """The engine does not know this MCP session. It refused the message without running it."""


def candidate_data_dirs() -> list[Path]:
    override = os.environ.get("EYESCOPE_DATA_DIR", "").strip()
    if override:
        return [Path(override)]
    home = Path.home()
    if os.name == "nt":
        appdata = Path(os.environ.get("APPDATA") or (home / "AppData" / "Roaming"))
        roots = [appdata / name for name in PRODUCT_DIRS]
    elif sys.platform == "darwin":
        base = home / "Library" / "Application Support"
        roots = [base / name for name in PRODUCT_DIRS]
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or (home / ".config"))
        roots = [base / name for name in PRODUCT_DIRS]
    return [root / "backend" for root in roots]


def _port_open(host: str, port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _read_json(path: Path) -> dict | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError):
        return None
    return payload if isinstance(payload, dict) else None


def choose_data_dir() -> Path | None:
    candidates = candidate_data_dirs()
    live = []
    for path in candidates:
        record = _read_json(path / "mcp-engine.json")
        port = record.get("port") if record else None
        if isinstance(port, int) and _port_open("127.0.0.1", port):
            live.append(path)
    if live:
        return live[0]
    with_secret = [path for path in candidates if (path / "mcp-token").is_file()]
    if with_secret:
        return with_secret[0]
    existing = [path for path in candidates if path.is_dir()]
    return existing[0] if existing else (candidates[0] if candidates else None)


def _is_header_safe(token: str) -> bool:
    """A damaged token file must not reach a header: the HTTP library would quote it in its error."""
    return bool(re.fullmatch(r"[\x21-\x7e]+", token))


def load_credentials(data_dir: Path) -> tuple[str, str]:
    """Return the scheme and secret for the local HTTP MCP.

    Today this is the bearer secret in ``mcp-token``. An OAuth login can
    replace this function and return a bearer access token instead.
    """
    path = data_dir / "mcp-token"
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise EngineDown(SECRET_MISSING) from exc
    if not _is_header_safe(token):
        raise EngineDown(SECRET_MISSING)
    return "Bearer", token


def _endpoint(data_dir: Path) -> tuple[str, str, int]:
    override = os.environ.get("EYESCOPE_MCP_URL", "").strip()
    if override:
        url = override
    else:
        record = _read_json(data_dir / "mcp-engine.json") or {}
        port = record.get("port")
        if not isinstance(port, int):
            raw = os.environ.get("EYESCOPE_BACKEND_PORT", "8123").strip() or "8123"
            try:
                port = int(raw)
            except ValueError:
                port = 8123
        url = f"http://127.0.0.1:{port}/mcp"
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or ""
    if host not in {"127.0.0.1", "localhost"}:
        raise EngineDown("Open EyeScope. The MCP endpoint is not local.")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return url, host, port


def _known_launch_commands() -> list[tuple[str, list[str]]]:
    if sys.platform == "darwin":
        return [("/Applications/EyeScope.app/Contents/MacOS/EyeScope", ["--background"])]
    if os.name == "nt":
        names = []
        program_files = os.environ.get("ProgramFiles")
        local = os.environ.get("LOCALAPPDATA")
        if program_files:
            names.append(str(Path(program_files) / "EyeScope" / "EyeScope.exe"))
        if local:
            names.append(str(Path(local) / "Programs" / "EyeScope" / "EyeScope.exe"))
        return [(name, ["--background"]) for name in names]
    return []


def _spawn(executable: str, args: list[str]) -> bool:
    if not executable or not os.path.exists(executable):
        return False
    kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        kwargs["close_fds"] = True
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen([executable, *args], **kwargs)
    except OSError as exc:
        print(f"eyescope-mcp could not start the app: {exc}", file=sys.stderr)
        return False
    print(f"eyescope-mcp starting {executable}", file=sys.stderr)
    return True


def try_start(data_dir: Path) -> bool:
    record = _read_json(data_dir / "mcp-app.json")
    if record is not None:
        executable = record.get("executable")
        args = record.get("args") if isinstance(record.get("args"), list) else []
        if isinstance(executable, str):
            return _spawn(executable, [str(arg) for arg in args])
        return False
    for executable, args in _known_launch_commands():
        if _spawn(executable, args):
            return True
    return False


def needs_engine(method: str) -> bool:
    """A tool call needs the engine. The connect handshake does not."""
    if not method or method.startswith("notifications/"):
        return False
    return method not in QUIET_METHODS


def running_connection(data_dir: Path) -> tuple[str, str] | None:
    """Attach when the port is already open. This does not launch the app."""
    try:
        url, host, port = _endpoint(data_dir)
    except EngineDown:
        return None
    if not _port_open(host, port):
        return None
    try:
        _scheme, secret = load_credentials(data_dir)
    except EngineDown:
        return None
    return url, secret


def read_catalog(path: Path = CATALOG_FILE) -> dict:
    """The server's name, version, instructions, and tool list, generated from the server."""
    catalog = _read_json(path)
    if catalog is None or not isinstance(catalog.get("tools"), list) or not isinstance(catalog.get("version"), str):
        raise EngineDown(f"Reinstall EyeScope. The agent connector's tool list is unreadable: {path}")
    return catalog


def client_name(message: dict) -> str | None:
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    info = params.get("clientInfo") if isinstance(params.get("clientInfo"), dict) else {}
    name = info.get("name") if isinstance(info, dict) else None
    return name.strip() if isinstance(name, str) and name.strip() else None


def local_result(message: dict) -> dict | None:
    """Handshake answer used while the engine is stopped."""
    method = message.get("method") if isinstance(message.get("method"), str) else ""
    if method.startswith("notifications/"):
        return None
    if "id" not in message:
        return None
    if method == "initialize":
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        version = params.get("protocolVersion")
        if not isinstance(version, str) or not version:
            version = DEFAULT_PROTOCOL_VERSION
        catalog = read_catalog()
        result = {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": catalog["name"], "version": catalog["version"]},
            "instructions": catalog["instructions"],
        }
        return {"jsonrpc": "2.0", "id": message.get("id"), "result": result}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": message.get("id"), "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": message.get("id"), "result": {"tools": read_catalog()["tools"]}}
    if method in {"resources/list", "prompts/list", "resources/templates/list"}:
        key = "prompts" if method == "prompts/list" else "resourceTemplates" if "templates" in method else "resources"
        return {"jsonrpc": "2.0", "id": message.get("id"), "result": {key: []}}
    return failure_response(message, OPEN_EYESCOPE)


def safe_local_result(message: dict) -> dict | None:
    """A missing tool list is a failure the client can show, not a crashed launcher."""
    try:
        return local_result(message)
    except EngineDown as exc:
        print(f"eyescope-mcp ERROR: {exc}", file=sys.stderr)
        return failure_response(message, str(exc))


def ensure_engine(data_dir: Path) -> tuple[str, str]:
    _scheme, secret = load_credentials(data_dir)
    url, host, port = _endpoint(data_dir)
    if _port_open(host, port):
        return url, secret
    started = try_start(data_dir)
    timeout = float(os.environ.get("EYESCOPE_MCP_START_TIMEOUT", "20") or "20")
    deadline = time.monotonic() + max(timeout, 0)
    while time.monotonic() < deadline:
        if _port_open(host, port):
            return url, secret
        if not started:
            break
        time.sleep(0.2)
    raise EngineDown(OPEN_EYESCOPE)


def _parse_response(raw: bytes, content_type: str) -> dict | None:
    if not raw.strip():
        return None
    text = raw.decode("utf-8")
    if "text/event-stream" in content_type or text.startswith("data:") or text.startswith("event:"):
        data = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")]
        if not data:
            raise RuntimeError("MCP endpoint returned an event stream with no data.")
        return json.loads("\n".join(data))
    return json.loads(text)


def forward(url: str, token: str, message: dict, *, session_id: str | None = None) -> tuple[dict | None, str | None]:
    body = json.dumps(message).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if session_id:
        headers[MCP_SESSION_HEADER] = session_id
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            payload = response.read()
            content_type = response.headers.get("Content-Type", "")
            next_session = response.headers.get(MCP_SESSION_HEADER) or session_id
            return _parse_response(payload, content_type), next_session
    except urllib.error.HTTPError as exc:
        payload = exc.read()
        if session_id and exc.code in (400, 404) and b"session" in payload.lower():
            raise SessionLost(payload.decode("utf-8", errors="replace")) from exc
        next_session = exc.headers.get(MCP_SESSION_HEADER) if exc.headers else session_id
        try:
            parsed = json.loads(payload.decode("utf-8"))
        except json.JSONDecodeError:
            parsed = {
                "jsonrpc": "2.0",
                "id": message.get("id"),
                "error": {"code": -32001, "message": payload.decode("utf-8", errors="replace")},
            }
        if exc.code == 401 and isinstance(parsed, dict):
            error = parsed.get("error")
            if isinstance(error, dict):
                data = error.get("data")
                msg = str(error.get("message") or "")
                if (
                    (isinstance(data, dict) and data.get("eyescopeCode") == "sign_in_required")
                    or msg.lower().startswith("sign in to eyescope")
                ):
                    error["message"] = SIGN_IN_REQUIRED
        return (parsed if isinstance(parsed, dict) else None), next_session
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ConnectionRefusedError):
            raise EngineGone(str(exc.reason)) from exc
        raise


def open_session(url: str, token: str, initialize: dict | None) -> str:
    """Do the MCP handshake for a client that already did it with this launcher."""
    params = initialize.get("params") if isinstance(initialize, dict) else None
    if not isinstance(params, dict):
        params = {
            "protocolVersion": DEFAULT_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "eyescope-mcp", "version": read_catalog()["version"]},
        }
    request = {"jsonrpc": "2.0", "id": "eyescope-mcp-handshake", "method": "initialize", "params": params}
    response, session_id = forward(url, token, request)
    if not session_id or not isinstance(response, dict) or "result" not in response:
        error = response.get("error") if isinstance(response, dict) else None
        detail = error.get("message") if isinstance(error, dict) else None
        raise EngineDown(str(detail or "Open EyeScope. The engine did not accept the agent connection."))
    forward(url, token, {"jsonrpc": "2.0", "method": "notifications/initialized"}, session_id=session_id)
    return session_id


def server_icons() -> list[dict]:
    """Tiles returned on initialize so clients can draw the server."""
    global _SERVER_ICONS
    if _SERVER_ICONS is not None:
        return _SERVER_ICONS
    version = read_catalog()["version"]
    icons: list[dict] = [
        {
            "src": f"https://github.com/llamalox/eyescope-mcp/releases/download/v{version}/icon.png",
            "mimeType": "image/png",
        },
    ]
    path = Path(__file__).with_name("icon.png")
    try:
        raw = path.read_bytes()
    except OSError:
        _SERVER_ICONS = icons
        return icons
    if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        _SERVER_ICONS = icons
        return icons
    encoded = base64.standard_b64encode(raw).decode("ascii")
    icons.append({"src": f"data:image/png;base64,{encoded}", "mimeType": "image/png"})
    _SERVER_ICONS = icons
    return icons


def with_server_icon(message: dict, response: dict | None) -> dict | None:
    if response is None or message.get("method") != "initialize":
        return response
    result = response.get("result")
    if not isinstance(result, dict):
        return response
    info = result.get("serverInfo")
    if not isinstance(info, dict) or info.get("icons"):
        return response
    info.setdefault("title", "EyeScope")
    info["icons"] = server_icons()
    return response


def failure_response(message: dict, text: str) -> dict | None:
    if "id" not in message:
        return None
    if message.get("method") == "tools/call":
        return {
            "jsonrpc": "2.0",
            "id": message.get("id"),
            "result": {
                "content": [{"type": "text", "text": text}],
                "isError": True,
            },
        }
    return {
        "jsonrpc": "2.0",
        "id": message.get("id"),
        "error": {"code": -32000, "message": text},
    }


def read_message(stream) -> tuple[dict | None, str | None]:
    while True:
        prefix = stream.read(1)
        if not prefix:
            return None, None
        if prefix in b" \t\r\n":
            continue
        break
    if prefix == b"{":
        rest = stream.readline()
        if not rest:
            return None, None
        try:
            return json.loads((prefix + rest).decode("utf-8")), "line"
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Invalid JSON-RPC message: {exc}") from exc
    header = prefix + stream.readline()
    headers: dict[str, str] = {}
    while header not in (b"\r\n", b"\n", b""):
        if b":" in header:
            key, value = header.decode("ascii", errors="replace").split(":", 1)
            headers[key.strip().lower()] = value.strip()
        header = stream.readline()
        if not header:
            return None, None
    length = int(headers.get("content-length", "0") or "0")
    if length <= 0:
        return None, None
    body = stream.read(length)
    return json.loads(body.decode("utf-8")), "content-length"


def write_message(stream, payload: dict, framing: str | None) -> None:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if framing == "content-length":
        stream.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    else:
        stream.write(body + b"\n")
    stream.flush()


def supports_url_elicitation(message: dict) -> bool:
    """True when the client said at initialize that it can open a link for a server."""
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    capabilities = params.get("capabilities") if isinstance(params.get("capabilities"), dict) else {}
    elicitation = capabilities.get("elicitation")
    return isinstance(elicitation, dict) and isinstance(elicitation.get("url"), dict)


def is_sign_in_refusal(response: dict | None) -> bool:
    error = response.get("error") if isinstance(response, dict) else None
    return isinstance(error, dict) and error.get("message") == SIGN_IN_REQUIRED


def sign_in_response(message: dict, mcp_url: str, *, can_open_url: bool) -> dict | None:
    """Tell the person how to sign in.

    MCP's OAuth flow is for HTTP servers. Over stdio the standard is URL mode
    elicitation: the client shows the link and asks before opening it. Clients
    without it get a tool error that carries the same link.
    """
    base = mcp_url[: -len("/mcp")] if mcp_url.endswith("/mcp") else mcp_url
    link = base + SIGN_IN_PAGE
    text = f"Sign in to EyeScope to use agents. Open {link} to sign in, then try again."
    if "id" in message and message.get("method") == "tools/call" and can_open_url:
        return {
            "jsonrpc": "2.0",
            "id": message.get("id"),
            "error": {
                "code": URL_ELICITATION_REQUIRED,
                "message": text,
                "data": {
                    "elicitations": [
                        {
                            "mode": "url",
                            "elicitationId": str(uuid.uuid4()),
                            "url": link,
                            "message": "Sign in to EyeScope so this agent can use your library.",
                        }
                    ]
                },
            },
        }
    return failure_response(message, text)


class EngineClient:
    """Registers this launcher as an MCP client and heartbeats until stdin ends."""

    def __init__(self, data_dir: Path, mcp_url: str) -> None:
        self.data_dir = data_dir
        self.base = mcp_url[: -len("/mcp")] if mcp_url.endswith("/mcp") else mcp_url
        self.client_id = f"mcp:{os.getpid()}"
        self.name = "Agent"
        self.registered = False
        self.mcp_session_id: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._reregister_noted = False
        self._reregister_failed = False

    def launch_token(self) -> str:
        path = self.data_dir / "engine-token"
        try:
            token = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise EngineDown("Open EyeScope. The engine launch token is not available.") from exc
        if not _is_header_safe(token):
            raise EngineDown("Open EyeScope. The engine launch token is not available.")
        return token

    def _request(self, method: str, path: str, body: dict | None = None) -> tuple[int, bytes]:
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            self.base + path,
            data=data,
            headers={
                "Authorization": f"Bearer {self.launch_token()}",
                "Content-Type": "application/json",
            },
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def report(self) -> dict:
        try:
            status, payload = self._request("GET", "/api/v1/engine")
        except (OSError, urllib.error.URLError) as exc:
            raise EngineDown(OPEN_EYESCOPE) from exc
        if status != 200:
            text = payload.decode("utf-8", errors="replace")
            raise EngineDown(f"Open EyeScope. The engine did not report its version. HTTP {status} {text[:300]}")
        try:
            body = json.loads(payload.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise EngineDown("Open EyeScope. The engine did not report its version.") from exc
        if not isinstance(body, dict):
            raise EngineDown("Open EyeScope. The engine did not report its version.")
        return body

    def register(self, name: str | None = None) -> None:
        if isinstance(name, str) and name.strip():
            self.name = name.strip()
        status, payload = self._request(
            "POST",
            "/api/v1/engine/clients",
            {
                "clientId": self.client_id,
                "kind": "mcp",
                "name": self.name,
                "contractVersion": 1,
                "holdsEngine": False,
            },
        )
        if status != 200:
            text = payload.decode("utf-8", errors="replace")
            raise EngineDown(f"Open EyeScope. The agent could not register with the engine. {text}")
        self.registered = True
        if self._thread is None:
            self._thread = threading.Thread(target=self._beat, name="mcp-heartbeat", daemon=True)
            self._thread.start()

    def note_initialize(self, message: dict) -> None:
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        info = params.get("clientInfo") if isinstance(params.get("clientInfo"), dict) else {}
        name = info.get("name") if isinstance(info, dict) else None
        self.register(name if isinstance(name, str) else None)

    def note_heartbeat(self, status: int, payload: bytes) -> None:
        """An unknown id asks this launcher to register again. Say so once."""

        if status == 200:
            return
        text = payload.decode("utf-8", errors="replace")
        if status == 404 and "reregister" in text:
            if not self._reregister_noted:
                self._reregister_noted = True
                print(f"eyescope-mcp registering again: {text[:300]}", file=sys.stderr)
            try:
                self.register(self.name)
            except EngineDown as exc:
                if not self._reregister_failed:
                    self._reregister_failed = True
                    print(f"eyescope-mcp could not register again: {exc}", file=sys.stderr)
            return
        print(f"eyescope-mcp heartbeat failed: HTTP {status}", file=sys.stderr)

    def _beat(self) -> None:
        quoted = urllib.parse.quote(self.client_id, safe="")
        while not self._stop.wait(10):
            try:
                status, payload = self._request("POST", f"/api/v1/engine/clients/{quoted}/heartbeat")
            except Exception as exc:
                print(f"eyescope-mcp heartbeat failed: {exc}", file=sys.stderr)
                continue
            self.note_heartbeat(status, payload)

    def stop(self) -> None:
        """End the heartbeat."""
        self._stop.set()

    def close(self) -> None:
        self.stop()
        if not self.registered:
            return
        quoted = urllib.parse.quote(self.client_id, safe="")
        try:
            status, payload = self._request("DELETE", f"/api/v1/engine/clients/{quoted}")
        except Exception as exc:
            print(f"eyescope-mcp could not disconnect: {exc}", file=sys.stderr)
            return
        if status not in (200, 404):
            text = payload.decode("utf-8", errors="replace")
            print(f"eyescope-mcp could not disconnect: HTTP {status} {text}", file=sys.stderr)


def launcher_build(path: Path = BUILD_FILE) -> dict | None:
    """The app build this launcher ships in. None in a dev checkout or the registry bundle."""
    if not path.is_file():
        return None
    record = _read_json(path)
    if not record or not isinstance(record.get("appVersion"), str) or not isinstance(record.get("gitSha"), str):
        raise EngineDown(f"Reinstall EyeScope. The agent connector's build record is unreadable: {path}")
    return {"appVersion": record["appVersion"], "gitSha": record["gitSha"]}


def describe_build(build: dict) -> str:
    return f"{build.get('appVersion')} ({build.get('gitSha')})"


def same_build(mine: dict, theirs: dict) -> bool:
    """A sha of ``unknown`` means the build did not record one, so only the version is compared."""
    if mine.get("appVersion") != theirs.get("appVersion"):
        return False
    shas = {mine.get("gitSha"), theirs.get("gitSha")}
    return len(shas) == 1 or UNKNOWN_SHA in shas


def _version_key(text: object) -> tuple[int, ...]:
    parts = re.findall(r"\d+", text if isinstance(text, str) else "")
    return tuple(int(part) for part in parts[:3]) or (0,)


def check_engine(
    data_dir: Path,
    client: "EngineClient",
    *,
    mine: dict | None,
    start=None,
    wait_seconds: float | None = None,
    sleep=time.sleep,
    clock=time.monotonic,
) -> str | None:
    """Refuse an engine this launcher cannot use. Returns a notice when it was replaced."""
    report = client.report()
    contract = report.get("contractVersion")
    if contract != ENGINE_CONTRACT_VERSION:
        raise EngineDown(
            f"This agent connector speaks engine contract {ENGINE_CONTRACT_VERSION}, but the running EyeScope "
            f"engine speaks {contract}. Quit the engine from the EyeScope menu bar icon and open EyeScope again."
        )
    if mine is None:
        return None
    theirs = {"appVersion": report.get("appVersion"), "gitSha": report.get("gitSha")}
    if same_build(mine, theirs):
        return None
    if _version_key(mine["appVersion"]) < _version_key(theirs["appVersion"]):
        raise EngineDown(
            f"This agent connector comes from EyeScope {describe_build(mine)}, but EyeScope "
            f"{describe_build(theirs)} is running. Open EyeScope, go to Settings, Integrations, "
            "and connect this agent again."
        )
    print(
        f"eyescope-mcp engine build {describe_build(theirs)} is not {describe_build(mine)}; opening EyeScope to replace it",
        file=sys.stderr,
    )
    opener = start or try_start
    if not opener(data_dir):
        raise EngineDown(
            f"EyeScope {describe_build(theirs)} is running, and this agent connector needs "
            f"{describe_build(mine)}. EyeScope could not be opened to replace it. Quit the engine from "
            "the menu bar icon and open EyeScope again."
        )
    if wait_seconds is None:
        wait_seconds = float(os.environ.get("EYESCOPE_MCP_REPLACE_TIMEOUT", "60") or "60")
    deadline = clock() + max(wait_seconds, 0)
    while clock() < deadline:
        sleep(0.5)
        try:
            report = client.report()
        except EngineDown:
            continue
        current = {"appVersion": report.get("appVersion"), "gitSha": report.get("gitSha")}
        if report.get("contractVersion") == ENGINE_CONTRACT_VERSION and same_build(mine, current):
            notice = (
                f"EyeScope replaced the running engine ({describe_build(theirs)}) "
                f"with this version ({describe_build(mine)})."
            )
            print(f"eyescope-mcp {notice}", file=sys.stderr)
            return notice
    raise EngineDown(
        f"EyeScope {describe_build(theirs)} is still running, and this agent connector needs "
        f"{describe_build(mine)}. Quit the engine from the EyeScope menu bar icon and open EyeScope again."
    )


def with_notice(message: dict, response: dict | None, notice: str | None) -> tuple[dict | None, str | None]:
    """Show a pending notice once, on the next tool result."""
    if not notice or response is None or message.get("method") != "tools/call":
        return response, notice
    result = response.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("content"), list):
        return response, notice
    result["content"].append({"type": "text", "text": notice})
    return response, None


def _attach(data_dir: Path, url: str, name: str | None) -> tuple[EngineClient, str | None]:
    attached = EngineClient(data_dir, url)
    mine = launcher_build()
    if mine is None:
        print("eyescope-mcp has no build.json (dev checkout or registry bundle), checking the engine contract only", file=sys.stderr)
    notice = check_engine(data_dir, attached, mine=mine)
    attached.register(name)
    return attached, notice


class Proxy:
    """Answers one client's messages, through the engine when it is up."""

    def __init__(self, data_dir: Path | None) -> None:
        self.data_dir = data_dir
        self.url = ""
        self.token = ""
        self.client: EngineClient | None = None
        self.name: str | None = None
        self.initialize: dict | None = None
        self.can_open_url = False
        self.notice: str | None = None
        self.down_message = ""

    def handle(self, message: dict) -> dict | None:
        method = message.get("method") if isinstance(message.get("method"), str) else ""
        if method == "initialize":
            self.initialize = message
            self.name = client_name(message) or self.name
            self.can_open_url = supports_url_elicitation(message)
        response = self._answer(message, method)
        response = with_server_icon(message, response)
        response, self.notice = with_notice(message, response, self.notice)
        return response

    def _answer(self, message: dict, method: str) -> dict | None:
        # The second pass is for an engine that stopped since the last message.
        for _attempt in range(2):
            self._connect(method)
            if self.client is None:
                break
            try:
                return self._forward(message, method)
            except EngineGone as exc:
                print(f"eyescope-mcp lost the engine: {exc}", file=sys.stderr)
                self._drop()
            except Exception as exc:
                print(f"eyescope-mcp forward failed: {exc}", file=sys.stderr)
                if needs_engine(method):
                    return failure_response(message, str(exc) if isinstance(exc, EngineDown) else NO_ANSWER)
                # The handshake and the tool list have a local answer. Attach again on the next message.
                self._drop()
                break
        if needs_engine(method):
            return failure_response(message, self.down_message or OPEN_EYESCOPE)
        return safe_local_result(message)

    def _connect(self, method: str) -> None:
        """Attach to a running engine. Only a call that needs the engine starts one."""
        if self.data_dir is None or self.client is not None:
            return
        needed = needs_engine(method)
        if not needed and method not in {"initialize", "tools/list"}:
            return
        self.down_message = ""
        try:
            found = running_connection(self.data_dir)
            if found is None:
                if not needed:
                    return
                found = ensure_engine(self.data_dir)
            self.url, self.token = found
            self.client, self.notice = _attach(self.data_dir, self.url, self.name)
            if self.notice:
                self.url, self.token = running_connection(self.data_dir) or found
        except EngineDown as exc:
            print(str(exc), file=sys.stderr)
            self.down_message = str(exc)
        except Exception as exc:
            print(f"eyescope-mcp failed: {exc}", file=sys.stderr)
            self.down_message = OPEN_EYESCOPE

    def _forward(self, message: dict, method: str) -> dict | None:
        client = self.client
        assert client is not None
        if method == "initialize":
            client.note_initialize(message)
            response, session_id = forward(self.url, self.token, message)
            if not session_id or not isinstance(response, dict) or "result" not in response:
                # Still starting, or turned off. The client connects, and its first call says which.
                raise EngineDown(f"The engine refused the connection. {response}")
            client.mcp_session_id = session_id
            return response
        if client.mcp_session_id is None:
            client.mcp_session_id = open_session(self.url, self.token, self.initialize)
        try:
            response, _session = forward(self.url, self.token, message, session_id=client.mcp_session_id)
        except SessionLost as exc:
            print(f"eyescope-mcp opening a new session: {exc}", file=sys.stderr)
            client.mcp_session_id = open_session(self.url, self.token, self.initialize)
            response, _session = forward(self.url, self.token, message, session_id=client.mcp_session_id)
        if is_sign_in_refusal(response):
            return sign_in_response(message, self.url, can_open_url=self.can_open_url)
        return response

    def _drop(self) -> None:
        if self.client is not None:
            self.client.stop()
        self.client = None

    def close(self) -> None:
        if self.client is not None:
            self.client.close()


def main() -> int:
    proxy = Proxy(choose_data_dir())
    while True:
        try:
            message, framing = read_message(sys.stdin.buffer)
        except Exception as exc:
            print(f"eyescope-mcp could not read stdio: {exc}", file=sys.stderr)
            return 1
        if message is None:
            proxy.close()
            return 0
        response = proxy.handle(message)
        if response is None:
            continue
        try:
            write_message(sys.stdout.buffer, response, framing)
        except Exception as exc:
            print(f"eyescope-mcp could not write stdio: {exc}", file=sys.stderr)
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
