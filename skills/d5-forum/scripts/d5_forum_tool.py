#!/usr/bin/env python3
"""D5 Forum (China & Global) desktop Agent CLI tool.

Supports both official Discourse forums with strict credential isolation:
- cn     : D5 Forum China           (https://forum.d5render.cn)
- global : D5 Render Forum (Global) (https://forum.d5render.com)

Design highlights:
- Minimal dependencies: only `connect` (RSA-2048 auth) requires `cryptography`;
  all other commands run on the Python 3.10+ standard library.
- Windows uses native DPAPI via `ctypes` (no `pywin32` required) and remains
  byte-compatible with existing `%LOCALAPPDATA%\\D5ForumCLI\\user.dpapi`.
- macOS uses `/usr/bin/security` via stdin (no `keyring` required) and checks
  exact exit codes (0 vs 44 errSecItemNotFound) so Keychain denials never report
  false success.
- Mutating commands default to preview-only and require explicit `--confirm`.
"""

from __future__ import annotations

import argparse
import base64
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import html
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid
import webbrowser

SITES: dict[str, dict[str, str]] = {
    "cn": {
        "id": "cn",
        "name": "D5 Forum China",
        "url": "https://forum.d5render.cn",
        "dpapi_file": "user.dpapi",
        "keychain_service": "cn.d5render.forum.d5-forum-connection",
    },
    "global": {
        "id": "global",
        "name": "D5 Render Forum (Global)",
        "url": "https://forum.d5render.com",
        "dpapi_file": "user_global.dpapi",
        "keychain_service": "com.d5render.forum.d5-forum-connection",
    },
}

ADDRESS = ("127.0.0.1", 17890)
HOST = f"{ADDRESS[0]}:{ADDRESS[1]}"
LOCAL_BASE = f"http://{HOST}"
CALLBACK_URL = f"{LOCAL_BASE}/callback"
APP_NAME = "D5 Forum Local CLI"
KEYCHAIN_ACCOUNTS = ("current", "default")
MAC_ERR_SEC_ITEM_NOT_FOUND = 44
VALID_SCOPES = ("read", "read,write")
DPAPI_PREFIX = "D5 Forum "
CRYPTPROTECT_UI_FORBIDDEN = 0x01

NOTIFICATION_TYPES: dict[int, str] = {
    1: "mentioned",
    2: "replied",
    3: "quoted",
    4: "edited",
    5: "liked",
    6: "private_message",
    7: "invited_to_private_message",
    8: "invitee_accepted",
    9: "posted",
    10: "moved_post",
    11: "linked",
    12: "granted_badge",
    13: "invited_to_topic",
    14: "custom",
    15: "group_mentioned",
    16: "group_message_summary",
    17: "watching_first_post",
    18: "topic_reminder",
    19: "liked_consolidated",
    20: "post_approved",
    24: "bookmark_reminder",
    25: "reaction",
    29: "chat_mention",
    30: "chat_message",
    34: "assigned",
}
INTERACTION_NOTIFICATION_TYPES = {
    "mentioned",
    "replied",
    "quoted",
    "posted",
    "private_message",
    "invited_to_private_message",
    "group_mentioned",
}


class UserFacingError(Exception):
    """Safe error message for users and agents (never includes keys or payloads)."""

    def __init__(self, message: str, *, code: str = "error") -> None:
        super().__init__(message)
        self.code = code


def get_site_config(site_id: str | None) -> dict[str, str]:
    if not site_id or site_id not in SITES:
        raise UserFacingError(
            "Please specify --site cn (https://forum.d5render.cn) or "
            "--site global (https://forum.d5render.com). Run `status --all` first to inspect connected sites.",
            code="site_required",
        )
    return SITES[site_id]


class _HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []

    def handle_data(self, data: str) -> None:
        if data:
            self._parts.append(data)

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in ("p", "br", "div", "li", "blockquote", "h1", "h2", "h3", "h4"):
            self._parts.append("\n")

    def get_text(self) -> str:
        text = "".join(self._parts)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()


def html_to_text(raw_html: str) -> str:
    parser = _HTMLTextExtractor()
    parser.feed(raw_html or "")
    return parser.get_text()


def _parse_stored_payload(raw_bytes: bytes, label_hint: str = "unknown") -> tuple[str, str, str | None]:
    """Parse credential blob, supporting both legacy ASCII key and JSON object formats."""
    text = raw_bytes.decode("utf-8").strip()
    if text.startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                key = obj.get("api_key") or obj.get("key")
                scope = obj.get("scopes") or obj.get("scope") or label_hint
                client_id = obj.get("client_id")
                if isinstance(key, str) and key:
                    return key, scope if scope in VALID_SCOPES else "unknown", client_id
        except ValueError:
            pass
    return text, label_hint if label_hint in VALID_SCOPES else "unknown", None


# ---------- Windows DPAPI (ctypes, no pywin32 required) ----------

class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


class WindowsStore:
    def __init__(self, site_cfg: dict[str, str]) -> None:
        local_app_data = os.environ.get("LOCALAPPDATA")
        if not local_app_data:
            raise UserFacingError("LOCALAPPDATA environment variable is missing; cannot access Windows DPAPI.")
        self.site_cfg = site_cfg
        self.path = Path(local_app_data) / "D5ForumCLI" / site_cfg["dpapi_file"]
        self._crypt32 = ctypes.windll.crypt32
        self._kernel32 = ctypes.windll.kernel32

        self._crypt32.CryptProtectData.argtypes = [
            ctypes.POINTER(_DATA_BLOB),
            wintypes.LPCWSTR,
            ctypes.POINTER(_DATA_BLOB),
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(_DATA_BLOB),
        ]
        self._crypt32.CryptProtectData.restype = wintypes.BOOL

        self._crypt32.CryptUnprotectData.argtypes = [
            ctypes.POINTER(_DATA_BLOB),
            ctypes.POINTER(wintypes.LPWSTR),
            ctypes.POINTER(_DATA_BLOB),
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(_DATA_BLOB),
        ]
        self._crypt32.CryptUnprotectData.restype = wintypes.BOOL

        self._kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        self._kernel32.LocalFree.restype = ctypes.c_void_p

    def _protect(self, data: bytes, description: str) -> bytes:
        buf = ctypes.create_string_buffer(data, len(data))
        in_blob = _DATA_BLOB(len(data), buf)
        out_blob = _DATA_BLOB()
        ok = self._crypt32.CryptProtectData(
            ctypes.byref(in_blob),
            description,
            None,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            raise UserFacingError("Windows DPAPI encryption failed.")
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            if out_blob.pbData:
                self._kernel32.LocalFree(out_blob.pbData)

    def _unprotect(self, blob: bytes) -> tuple[str, bytes]:
        buf = ctypes.create_string_buffer(blob, len(blob))
        in_blob = _DATA_BLOB(len(blob), buf)
        out_blob = _DATA_BLOB()
        desc_ptr = wintypes.LPWSTR()
        ok = self._crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            ctypes.byref(desc_ptr),
            None,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            raise UserFacingError(
                "Windows DPAPI decryption failed. Ensure you are running under the same Windows user account."
            )
        try:
            desc = desc_ptr.value or ""
            raw = ctypes.string_at(out_blob.pbData, out_blob.cbData)
            return desc, raw
        finally:
            if out_blob.pbData:
                self._kernel32.LocalFree(out_blob.pbData)
            if desc_ptr:
                self._kernel32.LocalFree(desc_ptr)

    def check(self) -> None:
        sample = secrets.token_hex(16).encode("ascii")
        sealed = self._protect(sample, DPAPI_PREFIX + "read")
        desc, plain = self._unprotect(sealed)
        if plain != sample or not desc.startswith(DPAPI_PREFIX):
            raise UserFacingError("Windows DPAPI self-check failed.")
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def load(self) -> tuple[str, str, str | None] | None:
        if not self.path.exists():
            return None
        desc, raw = self._unprotect(self.path.read_bytes())
        label = desc.removeprefix(DPAPI_PREFIX) if desc.startswith(DPAPI_PREFIX) else "unknown"
        return _parse_stored_payload(raw, label)

    def save(self, key: str, scope: str, client_id: str | None = None) -> None:
        # Keeps byte compatibility with existing CN user.dpapi: ASCII key + DPAPI description holds scope.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        sealed = self._protect(key.encode("ascii"), DPAPI_PREFIX + scope)
        tmp = self.path.with_suffix(".dpapi.tmp")
        tmp.write_bytes(sealed)
        os.replace(tmp, self.path)

    def forget(self) -> None:
        self.path.unlink(missing_ok=True)


# ---------- macOS Keychain (/usr/bin/security via stdin, no keyring required) ----------

class MacStore:
    def __init__(self, site_cfg: dict[str, str]) -> None:
        self.site_cfg = site_cfg
        self.service = site_cfg["keychain_service"]

    def _run_security(self, args: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["/usr/bin/security", *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def check(self) -> None:
        if not Path("/usr/bin/security").exists():
            raise UserFacingError("macOS /usr/bin/security tool was not found; cannot access Keychain.")

    def load(self) -> tuple[str, str, str | None] | None:
        for account in KEYCHAIN_ACCOUNTS:
            res = self._run_security(
                ["find-generic-password", "-s", self.service, "-a", account, "-w"]
            )
            if res.returncode == 0:
                if res.stdout.strip():
                    return _parse_stored_payload(res.stdout.strip().encode("utf-8"))
                continue
            if res.returncode == MAC_ERR_SEC_ITEM_NOT_FOUND:
                continue
            raise UserFacingError(
                f"Failed to read macOS Keychain for {self.site_cfg['name']} "
                f"(exit code {res.returncode}; access may be denied or Keychain is locked).",
                code="keychain_error",
            )
        return None

    def save(self, key: str, scope: str, client_id: str | None = None) -> None:
        # Use `security -i` over stdin so secrets never appear in process command-line arguments.
        payload = json.dumps(
            {
                "key": key,
                "scope": scope,
                "client_id": client_id,
                "created_at": datetime.now(timezone.utc).isoformat(),
            },
            ensure_ascii=True,
        )
        escaped = payload.replace("\\", "\\\\").replace('"', '\\"')
        cmd_line = (
            f'add-generic-password -U -s "{self.service}" '
            f'-a "{KEYCHAIN_ACCOUNTS[0]}" -w "{escaped}"\n'
        )
        res = subprocess.run(
            ["/usr/bin/security", "-i"],
            input=cmd_line,
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise UserFacingError(
                f"Failed to write credential to macOS Keychain for {self.site_cfg['name']}.",
                code="keychain_error",
            )

    def forget(self) -> None:
        for account in KEYCHAIN_ACCOUNTS:
            res = self._run_security(
                ["delete-generic-password", "-s", self.service, "-a", account]
            )
            if res.returncode in (0, MAC_ERR_SEC_ITEM_NOT_FOUND):
                continue
            raise UserFacingError(
                f"Failed to delete credential from macOS Keychain for {self.site_cfg['name']} "
                f"(exit code {res.returncode}; access may be denied or Keychain is locked).",
                code="keychain_error",
            )


def get_store(site_cfg: dict[str, str]):
    if sys.platform == "win32":
        return WindowsStore(site_cfg)
    if sys.platform == "darwin":
        return MacStore(site_cfg)
    raise UserFacingError("Only Windows and macOS desktop environments are supported.")


# ---------- HTTP client (stdlib only, no redirects, never leaks keys) ----------

def _encode_multipart(fields: dict[str, str], file_field: str, file_path: Path) -> tuple[bytes, str]:
    boundary = f"----D5ForumBoundary{uuid.uuid4().hex}"
    mime_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        chunks.append(f"{value}\r\n".encode("utf-8"))
    safe_name = file_path.name.replace('"', "_")
    chunks.append(f"--{boundary}\r\n".encode("utf-8"))
    chunks.append(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{safe_name}"\r\n'.encode("utf-8")
    )
    chunks.append(f"Content-Type: {mime_type}\r\n\r\n".encode("utf-8"))
    chunks.append(file_path.read_bytes())
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


class _NoRedirectHandler(HTTPRedirectHandler):
    """Block automatic HTTP 3xx redirects so User-Api-Key is never forwarded off-origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECT_OPENER = build_opener(_NoRedirectHandler())


def forum_request(
    site_cfg: dict[str, str],
    path: str,
    *,
    method: str = "GET",
    params: dict | None = None,
    json_body: dict | None = None,
    upload_file: Path | None = None,
    upload_fields: dict[str, str] | None = None,
    require_auth: bool = False,
    anonymous: bool = False,
    store=None,
    override_cred: tuple[str, str, str | None] | None = None,
):
    if not re.fullmatch(r"/[A-Za-z0-9_./-]+\.json", path) or ".." in path:
        raise UserFacingError("Invalid forum API path.", code="invalid_args")
    if method not in ("GET", "POST", "PUT", "DELETE", "PATCH"):
        raise UserFacingError("Unsupported HTTP method.", code="invalid_args")

    base_url = site_cfg["url"]
    url = base_url + path
    if params:
        url += "?" + urlencode(params, doseq=True)

    headers = {
        "Accept": "application/json",
        "User-Agent": "D5ForumSkill/2.0",
    }

    if override_cred is not None:
        cred = override_cred
    elif anonymous and method == "GET" and not require_auth:
        cred = None
    else:
        cred = (store if store is not None else get_store(site_cfg)).load()

    if cred:
        api_key, scope, client_id = cred
        if method != "GET" and scope != "read,write":
            raise UserFacingError(
                f"Stored credential for {site_cfg['name']} has scope '{scope}' (not 'read,write'). "
                "Write operations are blocked; re-authorize with read,write first.",
                code="insufficient_scope",
            )
        headers["User-Api-Key"] = api_key
        if client_id:
            headers["User-Api-Client-Id"] = client_id
    elif require_auth or method != "GET":
        raise UserFacingError(
            f"No local authorization found for {site_cfg['name']} ({base_url}). "
            f"Run `connect --site {site_cfg['id']}` first.",
            code="not_connected",
        )

    data_bytes = None
    if upload_file is not None:
        data_bytes, content_type = _encode_multipart(upload_fields or {}, "file", upload_file)
        headers["Content-Type"] = content_type
    elif json_body is not None:
        data_bytes = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"

    req = Request(url, data=data_bytes, headers=headers, method=method)
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=25) as resp:
            raw = resp.read()
            if not raw:
                return None
            return json.loads(raw.decode("utf-8"))
    except HTTPError as e:
        if 300 <= e.code < 400:
            raise UserFacingError(
                f"{site_cfg['name']} returned an unexpected redirect (HTTP {e.code}); "
                "request aborted to protect credentials.",
                code="redirect_blocked",
            ) from None
        detail = ""
        try:
            err_body = e.read().decode("utf-8", errors="replace")
            err_json = json.loads(err_body)
            errors = err_json.get("errors") or err_json.get("error")
            if errors:
                detail = f": {errors}"
        except Exception:
            pass
        if e.code in (401, 403):
            raise UserFacingError(
                f"{site_cfg['name']} rejected the request (HTTP {e.code}){detail}. "
                "The key may be revoked, or the account lacks category/trust-level/delete permissions.",
                code="auth_rejected",
            ) from None
        if e.code == 429:
            raise UserFacingError(
                f"{site_cfg['name']} rate-limited the request (HTTP 429){detail}. Please retry later.",
                code="rate_limited",
            ) from None
        if 500 <= e.code < 600:
            raise UserFacingError(
                f"{site_cfg['name']} returned a server error (HTTP {e.code}){detail}. Please retry later.",
                code="server_error",
            ) from None
        raise UserFacingError(
            f"{site_cfg['name']} request failed (HTTP {e.code}){detail}.",
            code="http_error",
        ) from None
    except (URLError, TimeoutError, socket.timeout):
        raise UserFacingError(
            f"Unable to reach {base_url}. Check your network connection or proxy settings.",
            code="network_error",
        ) from None
    except ValueError:
        raise UserFacingError(
            f"{site_cfg['name']} returned an unexpected non-JSON response.",
            code="invalid_response",
        ) from None


def get_identity(
    site_cfg: dict[str, str],
    store=None,
    *,
    override_cred: tuple[str, str, str | None] | None = None,
) -> str:
    data = forum_request(
        site_cfg,
        "/session/current.json",
        require_auth=True,
        store=store,
        override_cred=override_cred,
    )
    name = ((data or {}).get("current_user") or {}).get("username")
    if not isinstance(name, str) or not name or not name.isprintable():
        raise UserFacingError(
            f"{site_cfg['name']} did not return a valid username; check whether authorization is still active.",
            code="invalid_response",
        )
    return name


# ---------- Browser one-click authorization callback ----------

def _load_crypto():
    try:
        from cryptography import __version__
        if int(__version__.split(".", 1)[0]) < 42:
            raise ImportError
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
        return serialization, padding, rsa
    except ImportError:
        raise UserFacingError(
            "Browser authorization needs cryptography>=42. Ask the user for permission to "
            "download it into the dedicated D5ForumCLI virtual environment. Only after approval, "
            "repeat the same connect command with --install-deps to install and continue. "
            "Manual alternative: run setup.",
            code="missing_dependency",
        ) from None


def _venv_paths() -> tuple[Path, Path]:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        if not base:
            raise UserFacingError("LOCALAPPDATA is required for setup.", code="dependency_setup_failed")
        root = Path(base) / "D5ForumCLI" / "venv"
        return root, root / "Scripts" / "python.exe"
    root = Path.home() / "Library" / "Application Support" / "D5ForumCLI" / "venv"
    return root, root / "bin" / "python"


def _install_dependencies() -> Path:
    """Shared by explicit setup and consented connect. Never install into base Python."""
    root, python = _venv_paths()
    requirements = Path(__file__).resolve().with_name("requirements.txt")
    if root.exists() and not (python.is_file() and (root / "pyvenv.cfg").is_file()):
        raise UserFacingError(
            f"Unrecognized environment at {root}. Repair or move it before running setup.",
            code="dependency_setup_failed",
        )
    step = "creating the virtual environment (check Python venv and pip support)"
    try:
        if not root.exists():
            subprocess.run([sys.executable, "-I", "-m", "venv", str(root)],
                           check=True, capture_output=True, timeout=120)
        step = "checking the dedicated environment (Python 3.10+ required)"
        subprocess.run(
            [str(python), "-I", "-B", "-c",
             "import sys; sys.exit(sys.prefix == sys.base_prefix or sys.version_info < (3, 10))"],
            check=True, capture_output=True, timeout=15,
        )
        step = "installing cryptography (check network access and pip configuration)"
        subprocess.run(
            [str(python), "-I", "-m", "pip", "--require-virtualenv", "--no-input",
             "--disable-pip-version-check", "install", "-r", str(requirements)],
            check=True, capture_output=True, timeout=180,
        )
    except (OSError, subprocess.SubprocessError):
        raise UserFacingError(
            f"Dependency setup failed while {step}. Browser authorization has not started.",
            code="dependency_setup_failed",
        ) from None
    return python


def cmd_setup(args) -> None:
    _install_dependencies()
    print(json.dumps({"status": "setup_complete"}))


def _prepare_crypto(args) -> None:
    """Resolve dependencies before detaching. An agent must never wait on stdin."""
    try:
        _load_crypto()
        return
    except UserFacingError:
        if args.deps_checked or args.ready_file:
            raise UserFacingError(
                "The dedicated environment still cannot import cryptography>=42. "
                "Check the Python installation before retrying setup.",
                code="dependency_setup_failed",
            ) from None
        root, python = _venv_paths()
        # Some agents invoke the Python file directly instead of using the launchers.
        # Do not resolve the executable symlink: macOS venv/bin/python may point at base Python.
        reuse = (
            Path(sys.executable) != python
            and Path(sys.prefix).resolve() != root.resolve()
            and python.is_file()
            and (root / "pyvenv.cfg").is_file()
        )
        if not reuse and not args.install_deps:
            if args.detach or not sys.stdin or not sys.stdin.isatty():
                raise
            print("Download cryptography>=42 into the isolated D5ForumCLI environment "
                  "and continue browser authorization? [y/N] ", end="", file=sys.stderr, flush=True)
            if sys.stdin.readline().strip().lower() not in ("y", "yes", "是"):
                raise UserFacingError("Installation cancelled. Authorization not started.", code="cancelled")

    if not reuse:
        python = _install_dependencies()
    # A fresh interpreter is required for native packages. Never replay installation consent
    # after setup, even if the package still fails to import.
    cmd = [str(python), "-I", "-B", str(Path(__file__).resolve()), "connect", "--site", args.site]
    for option in ("read_only", "detach", "no_open", "force"):
        if getattr(args, option):
            cmd.append("--" + option.replace("_", "-"))
    if not reuse:
        cmd.append("--deps-checked")
    elif args.install_deps:
        cmd.append("--install-deps")
    try:
        result = subprocess.run(cmd)
    except OSError:
        raise UserFacingError(
            "Unable to start the dedicated Python interpreter. Check the D5ForumCLI environment.",
            code="dependency_setup_failed",
        ) from None
    raise SystemExit(result.returncode)


def _is_port_busy() -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(ADDRESS) == 0


class _AuthFlow:
    def __init__(self, site_cfg: dict[str, str], scope: str, store) -> None:
        serialization, padding, rsa = _load_crypto()
        self._padding = padding
        self.site_cfg = site_cfg
        self.store = store
        self.scope = scope
        self.private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public_pem = self.private.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        self.nonce = secrets.token_hex(16)
        self.client_id = secrets.token_hex(16)
        self.start_path = "/start/" + secrets.token_urlsafe(24)
        self.result_path = "/result/" + secrets.token_urlsafe(24)
        self.auth_url = site_cfg["url"] + "/user-api-key/new?" + urlencode(
            {
                "application_name": APP_NAME,
                "client_id": self.client_id,
                "scopes": scope,
                "public_key": public_pem,
                "nonce": self.nonce,
                "auth_redirect": CALLBACK_URL,
            }
        )
        self.deadline = time.monotonic() + 900
        self.message: str | None = None
        self.ok = False
        self.closed = False

    def accept(self, query: str) -> bool:
        if self.private is None or time.monotonic() >= self.deadline:
            return False
        try:
            params = parse_qs(query, strict_parsing=True, keep_blank_values=True, max_num_fields=1)
            if set(params) != {"payload"}:
                return False
            cleaned = "".join(params["payload"][0].split())
            encrypted = base64.b64decode(cleaned, validate=True)
            if len(encrypted) != 256:
                return False
            decrypted = self.private.decrypt(encrypted, self._padding.PKCS1v15())
            data = json.loads(decrypted.decode("utf-8"))
            if not secrets.compare_digest(str(data.get("nonce", "")), self.nonce):
                return False
            key = data.get("key")
            if not isinstance(key, str) or not re.fullmatch(r"[!-~]{12,256}", key):
                return False
        except Exception:
            return False

        # Destroy temporary private key immediately.
        self.private = None
        self.deadline = time.monotonic() + 60

        # Verify the new key in memory BEFORE overwriting any existing stored credential.
        self.message = (
            f"Verification failed for {self.site_cfg['name']}; existing local credentials were kept untouched. "
            "Check your network and review authorized apps in your forum security preferences before retrying."
        )
        try:
            username = get_identity(
                self.site_cfg,
                override_cred=(key, self.scope, self.client_id),
            )
        except UserFacingError as e:
            self.message += f" ({e})"
            del data, key
            return True
        except Exception:
            del data, key
            return True

        self.message = (
            f"Verified @{username} on {self.site_cfg['name']}, but saving to secure local storage failed. "
            "Check OS credential permissions."
        )
        try:
            self.store.save(key, self.scope, self.client_id)
            loaded = self.store.load()
            if not loaded or loaded[0] != key:
                self.message = "Stored credential read-back mismatch; run `status` to inspect."
                return True
            self.ok = True
            self.message = (
                f"Connected to {self.site_cfg['name']} ({self.site_cfg['url']}) · "
                f"@{username} · scope: {self.scope}"
            )
        except UserFacingError as e:
            self.message += f" ({e})"
        except Exception:
            pass
        finally:
            del data, key
        return True


class _AuthServer(HTTPServer):
    allow_reuse_address = False

    def server_bind(self) -> None:
        if sys.platform == "win32":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        super().server_bind()

    def get_request(self):
        conn, peer = super().get_request()
        conn.settimeout(4)
        return conn, peer

    def handle_error(self, *args) -> None:
        # Never log URLs or tracebacks that might contain an authorization payload.
        pass


class _AuthHandler(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass

    def _send_page(self, code: int, message: str = "", redirect: str | None = None) -> None:
        site_name = self.server.flow.site_cfg["name"]
        body = (
            '<!doctype html><html lang="en"><meta charset="utf-8">'
            f"<title>{html.escape(site_name)} Authorization</title>"
            "<style>body{font:16px/1.7 system-ui,-apple-system,sans-serif;color:#142343;"
            "margin:12vh auto;max-width:600px;padding:24px}h1{font-size:22px}</style>"
            f"<h1>{html.escape(site_name)} · Agent Authorization</h1>"
            f"<p>{html.escape(message)}</p></html>"
        ).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
        )
        if redirect:
            self.send_header("Location", redirect)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        flow: _AuthFlow = self.server.flow
        if self.headers.get_all("Host") != [HOST] or self.client_address[0] != ADDRESS[0]:
            self._send_page(403, "Forbidden.")
            return
        if time.monotonic() >= flow.deadline:
            self._send_page(410, "This authorization session has expired. Restart from your AI assistant.")
            return
        if self.path == flow.start_path and flow.private is not None:
            self._send_page(302, redirect=flow.auth_url)
            return
        if self.path == flow.result_path and flow.message:
            flow.closed = True
            self._send_page(200, flow.message + ". You may now close this tab and return to your AI assistant.")
            return
        path, _, query = self.path.partition("?")
        if path != "/callback" or len(self.path) > 4096:
            self._send_page(404, "Not found.")
            return
        if not flow.accept(query):
            self._send_page(400, "Callback verification failed. Do not copy or share this URL.")
            return
        self._send_page(303, redirect=flow.result_path)


def _write_ready_signal(ready_file: str | None, payload: dict) -> None:
    if not ready_file:
        return
    try:
        target = Path(ready_file)
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        pass


def cmd_connect(args) -> None:
    site_cfg = get_site_config(args.site)
    if args.detach and args.no_open:
        raise UserFacingError(
            "`--detach` and `--no-open` cannot be used together: detached mode cannot return "
            "the start URL for a host browser tool. Run foreground `connect --site "
            f"{site_cfg['id']} --no-open` in a persistent terminal session instead.",
            code="invalid_args",
        )

    store = get_store(site_cfg)
    scope = "read" if args.read_only else "read,write"
    existing = store.load()
    if existing and not args.force:
        try:
            username = get_identity(site_cfg, store=store)
        except UserFacingError as e:
            if e.code == "network_error":
                raise UserFacingError(
                    f"Network error while verifying existing credential for {site_cfg['name']}; "
                    f"did not start a new authorization: {e}",
                    code=e.code,
                ) from None
            if e.code == "rate_limited":
                raise UserFacingError(
                    f"Rate limited (HTTP 429) while verifying existing credential for {site_cfg['name']}; "
                    f"retry later without re-authorizing: {e}",
                    code=e.code,
                ) from None
            if e.code == "server_error":
                raise UserFacingError(
                    f"Server error while verifying existing credential for {site_cfg['name']}; "
                    f"retry later without re-authorizing: {e}",
                    code=e.code,
                ) from None
            if e.code == "auth_rejected":
                raise UserFacingError(
                    f"Existing credential for {site_cfg['name']} was rejected by the forum "
                    f"(may be revoked or restricted); kept local credential untouched: {e} "
                    f"Confirm before re-authorizing with `connect --site {site_cfg['id']} --force` or `forget --site {site_cfg['id']}`.",
                    code=e.code,
                ) from None
            raise UserFacingError(
                f"Failed to verify existing credential for {site_cfg['name']}; did not auto re-authorize: {e}",
                code=e.code,
            ) from None

        cur_scope = existing[1]
        print(
            json.dumps(
                {
                    "status": "already_connected",
                    "site": site_cfg["id"],
                    "forum_name": site_cfg["name"],
                    "forum": site_cfg["url"],
                    "username": username,
                    "scope": cur_scope,
                    "message": (
                        f"Already connected to {site_cfg['name']} as @{username} (scope: {cur_scope}). "
                        f"Use `forget --site {site_cfg['id']}` or `--force` to replace."
                    ),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        if cur_scope != scope:
            raise UserFacingError(
                f"Existing credential for {site_cfg['name']} has scope '{cur_scope}', "
                f"which differs from requested '{scope}'. Use `forget --site {site_cfg['id']}` or `--force`.",
                code="scope_mismatch",
            )
        return

    _prepare_crypto(args)
    store.check()

    if _is_port_busy():
        raise UserFacingError(
            "Local port 127.0.0.1:17890 is already in use. Run `status --all` first to check "
            "whether authorization already succeeded, or close the stale listener before retrying.",
            code="port_busy",
        )

    if args.detach:
        fd, ready_path = tempfile.mkstemp(prefix="d5forum_ready_", suffix=".json")
        os.close(fd)
        Path(ready_path).unlink(missing_ok=True)
        cmd = [
            sys.executable,
            "-B",
            str(Path(__file__).resolve()),
            "connect",
            "--site",
            site_cfg["id"],
            "--ready-file",
            ready_path,
        ]
        if args.read_only:
            cmd.append("--read-only")
        if args.force:
            cmd.append("--force")
        popen_kwargs = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = (
                subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            )
        else:
            popen_kwargs["start_new_session"] = True
        proc = subprocess.Popen(cmd, **popen_kwargs)

        signal_data = None
        ready_file_obj = Path(ready_path)
        try:
            for _ in range(40):
                if ready_file_obj.exists():
                    try:
                        signal_data = json.loads(ready_file_obj.read_text(encoding="utf-8"))
                        break
                    except (OSError, ValueError):
                        pass
                if proc.poll() is not None:
                    break
                time.sleep(0.2)
        finally:
            ready_file_obj.unlink(missing_ok=True)

        if not signal_data or not signal_data.get("ready"):
            if proc.poll() is None:
                proc.terminate()
            err_msg = (signal_data or {}).get("error") or (
                "Background authorization listener failed to start. Check `cryptography` and port 17890."
            )
            raise UserFacingError(err_msg, code="detach_failed")

        if not signal_data.get("browser_opened"):
            if proc.poll() is None:
                proc.terminate()
            err_msg = (
                signal_data.get("error")
                or f"Failed to open the system default browser; background listener stopped. "
                f"Run foreground `connect --site {site_cfg['id']} --no-open` in a persistent terminal."
            )
            raise UserFacingError(err_msg, code="browser_open_failed")

        print(
            json.dumps(
                {
                    "status": "waiting_for_browser_auth",
                    "site": site_cfg["id"],
                    "forum_name": site_cfg["name"],
                    "forum": site_cfg["url"],
                    "scope": scope,
                    "browser_opened": True,
                    "timeout_minutes": 15,
                    "message": (
                        f"Started local callback listener for {site_cfg['name']} ({site_cfg['url']}, "
                        f"scope: {scope}, valid for 15 minutes) and opened the browser. "
                        f"Sign in and click Authorize, then run `status --site {site_cfg['id']}`."
                    ),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    try:
        server = _AuthServer(ADDRESS, _AuthHandler)
    except OSError:
        _write_ready_signal(
            args.ready_file,
            {"ready": False, "browser_opened": False, "error": "Cannot bind 127.0.0.1:17890; port is in use."},
        )
        raise UserFacingError("Cannot bind 127.0.0.1:17890; port is in use.", code="port_busy") from None

    with server:
        flow = server.flow = _AuthFlow(site_cfg, scope, store)
        server.timeout = 1
        start_url = LOCAL_BASE + flow.start_path
        try:
            print(
                f"Confirm {APP_NAME} authorization ({scope}) for {site_cfg['name']} ({site_cfg['url']}) "
                "in your browser within 15 minutes.",
                flush=True,
            )
            if args.no_open:
                print(start_url, flush=True)
            else:
                try:
                    opened = bool(webbrowser.open(start_url, new=2))
                except Exception:
                    opened = False
                if args.ready_file:
                    if not opened:
                        _write_ready_signal(
                            args.ready_file,
                            {
                                "ready": True,
                                "browser_opened": False,
                                "error": (
                                    "Failed to open the system default browser; background listener stopped. "
                                    f"Run foreground `connect --site {site_cfg['id']} --no-open` instead."
                                ),
                            },
                        )
                        raise UserFacingError("Failed to open the system default browser.", code="browser_open_failed")
                    _write_ready_signal(args.ready_file, {"ready": True, "browser_opened": True})
                elif not opened:
                    print("Could not open browser automatically. Open this local URL manually:", flush=True)
                    print(start_url, flush=True)
            while not flow.closed and time.monotonic() < flow.deadline:
                server.handle_request()
        finally:
            flow.private = None
        if not flow.ok:
            raise UserFacingError(flow.message or "Authorization timed out without a valid callback.", code="auth_failed")
        print(flow.message)


def _check_one_site_status(site_cfg: dict[str, str]) -> dict:
    store = get_store(site_cfg)
    try:
        cred = store.load()
    except UserFacingError as e:
        return {
            "site": site_cfg["id"],
            "forum_name": site_cfg["name"],
            "forum": site_cfg["url"],
            "connected": False,
            "state": "error",
            "error_code": e.code,
            "error": str(e),
        }
    if not cred:
        return {
            "site": site_cfg["id"],
            "forum_name": site_cfg["name"],
            "forum": site_cfg["url"],
            "connected": False,
            "state": "not_connected",
        }
    try:
        username = get_identity(site_cfg, store=store)
        return {
            "site": site_cfg["id"],
            "forum_name": site_cfg["name"],
            "forum": site_cfg["url"],
            "connected": True,
            "state": "connected",
            "username": username,
            "scope": cred[1],
        }
    except UserFacingError as e:
        return {
            "site": site_cfg["id"],
            "forum_name": site_cfg["name"],
            "forum": site_cfg["url"],
            "connected": False,
            "state": "error",
            "scope": cred[1],
            "error_code": e.code,
            "error": str(e),
        }


def cmd_status(args) -> None:
    if args.all or not args.site:
        sites_status = [_check_one_site_status(SITES[sid]) for sid in ("cn", "global")]
        connected_sites = [s["site"] for s in sites_status if s["connected"]]
        print(
            json.dumps(
                {
                    "connected_sites": connected_sites,
                    "sites": sites_status,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    site_cfg = get_site_config(args.site)
    store = get_store(site_cfg)
    cred = store.load()
    if not cred:
        raise UserFacingError(
            f"No local authorization found for {site_cfg['name']} ({site_cfg['url']}). "
            f"Run `connect --site {site_cfg['id']}` first.",
            code="not_connected",
        )
    username = get_identity(site_cfg, store=store)
    print(
        json.dumps(
            {
                "connected": True,
                "site": site_cfg["id"],
                "forum_name": site_cfg["name"],
                "forum": site_cfg["url"],
                "username": username,
                "scope": cred[1],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def cmd_forget(args) -> None:
    site_cfg = get_site_config(args.site)
    store = get_store(site_cfg)
    store.forget()
    if store.load() is not None:
        raise UserFacingError(
            f"Local credential for {site_cfg['name']} could not be deleted; check permissions.",
            code="forget_failed",
        )
    print(
        json.dumps(
            {
                "disconnected_locally": True,
                "site": site_cfg["id"],
                "forum_name": site_cfg["name"],
                "forum": site_cfg["url"],
                "next_step": (
                    f"Local credential removed. Also revoke the authorized application in your forum "
                    f"security preferences: {site_cfg['url']}/my/preferences/security"
                ),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


# ---------- Read operations ----------

def _fetch_categories_flat(site_cfg: dict[str, str], *, anonymous: bool = False) -> list[dict]:
    data = forum_request(
        site_cfg,
        "/categories.json",
        params={"include_subcategories": "true"},
        anonymous=anonymous,
    )
    cats: list[dict] = []
    for c in (data or {}).get("category_list", {}).get("categories", []):
        cats.append(
            {
                "id": c.get("id"),
                "name": c.get("name"),
                "parent_id": None,
                "slug": c.get("slug"),
                "topic_count": c.get("topic_count"),
                "description": html_to_text(c.get("description") or "")[:120],
            }
        )
        for sc in c.get("subcategory_list") or []:
            cats.append(
                {
                    "id": sc.get("id"),
                    "name": f"{c.get('name')} / {sc.get('name')}",
                    "parent_id": c.get("id"),
                    "slug": sc.get("slug"),
                    "topic_count": sc.get("topic_count"),
                    "description": html_to_text(sc.get("description") or "")[:120],
                }
            )
    return cats


def cmd_categories(args) -> None:
    site_cfg = get_site_config(args.site)
    cats = _fetch_categories_flat(site_cfg, anonymous=args.anonymous)
    print(
        json.dumps(
            {
                "site": site_cfg["id"],
                "forum_name": site_cfg["name"],
                "forum": site_cfg["url"],
                "categories": cats,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def cmd_latest(args) -> None:
    site_cfg = get_site_config(args.site)
    params = {"order": "created", "ascending": "false"} if args.order == "created" else {}
    data = forum_request(site_cfg, "/latest.json", params=params, anonymous=args.anonymous)
    users = {u["id"]: u.get("username") for u in (data or {}).get("users", []) if "id" in u}
    cat_map = {}
    try:
        for c in _fetch_categories_flat(site_cfg, anonymous=args.anonymous):
            cat_map[c.get("id")] = c.get("name")
    except Exception:
        pass

    base_url = site_cfg["url"]
    topics = []
    for t in (data or {}).get("topic_list", {}).get("topics", [])[: args.limit]:
        author_id = (t.get("posters") or [{}])[0].get("user_id")
        item = {
            "id": t.get("id"),
            "title": t.get("title"),
            "author": users.get(author_id, ""),
            "category_id": t.get("category_id"),
            "category": cat_map.get(t.get("category_id"), ""),
            "created_at": t.get("created_at"),
            "bumped_at": t.get("bumped_at"),
            "posts_count": t.get("posts_count"),
            "views": t.get("views"),
            "url": f"{base_url}/t/{t.get('id')}",
        }
        if t.get("excerpt"):
            item["excerpt"] = html_to_text(t["excerpt"])
        topics.append(item)

    print(
        json.dumps(
            {
                "site": site_cfg["id"],
                "forum_name": site_cfg["name"],
                "forum": base_url,
                "order": args.order,
                "timezone": "UTC (ISO-8601)",
                "count": len(topics),
                "topics": topics,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def cmd_search(args) -> None:
    site_cfg = get_site_config(args.site)
    base_url = site_cfg["url"]
    data = forum_request(site_cfg, "/search.json", params={"q": args.query}, anonymous=args.anonymous)
    topics_map = {t["id"]: t for t in (data or {}).get("topics", []) if "id" in t}
    results = []
    for p in (data or {}).get("posts", [])[: args.limit]:
        tid = p.get("topic_id")
        topic = topics_map.get(tid, {})
        results.append(
            {
                "topic_id": tid,
                "post_id": p.get("id"),
                "post_number": p.get("post_number"),
                "title": topic.get("title", ""),
                "author": p.get("username"),
                "created_at": p.get("created_at"),
                "blurb": p.get("blurb", ""),
                "url": f"{base_url}/t/{tid}/{p.get('post_number', 1)}",
            }
        )
    print(
        json.dumps(
            {
                "site": site_cfg["id"],
                "forum_name": site_cfg["name"],
                "forum": base_url,
                "query": args.query,
                "count": len(results),
                "results": results,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def cmd_read_topic(args) -> None:
    site_cfg = get_site_config(args.site)
    base_url = site_cfg["url"]
    data = forum_request(site_cfg, f"/t/{args.topic_id}.json", anonymous=args.anonymous)
    stream = (data or {}).get("post_stream", {})
    posts = stream.get("posts", [])
    seen = {p["id"] for p in posts if "id" in p}
    remaining = [pid for pid in stream.get("stream", []) if pid not in seen]

    if args.all and remaining:
        for i in range(0, len(remaining), 20):
            if i > 0:
                time.sleep(1.5)
            chunk = forum_request(
                site_cfg,
                f"/t/{args.topic_id}/posts.json",
                params={"post_ids[]": remaining[i : i + 20]},
                anonymous=args.anonymous,
            )
            posts.extend((chunk or {}).get("post_stream", {}).get("posts", []))

    formatted_posts = [
        {
            "post_id": p.get("id"),
            "post_number": p.get("post_number"),
            "author": p.get("username"),
            "created_at": p.get("created_at"),
            "text": html_to_text(p.get("cooked", "")),
        }
        for p in posts
    ]

    print(
        json.dumps(
            {
                "site": site_cfg["id"],
                "forum_name": site_cfg["name"],
                "forum": base_url,
                "topic_id": data.get("id"),
                "title": data.get("title"),
                "category_id": data.get("category_id"),
                "created_at": data.get("created_at"),
                "url": f"{base_url}/t/{data.get('id')}",
                "total_posts": data.get("posts_count"),
                "returned_posts": len(formatted_posts),
                "has_more": bool(remaining) and not args.all,
                "posts": formatted_posts,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def cmd_read_post(args) -> None:
    site_cfg = get_site_config(args.site)
    base_url = site_cfg["url"]
    p = forum_request(site_cfg, f"/posts/{args.post_id}.json", anonymous=args.anonymous)
    print(
        json.dumps(
            {
                "site": site_cfg["id"],
                "forum_name": site_cfg["name"],
                "forum": base_url,
                "post_id": p.get("id"),
                "topic_id": p.get("topic_id"),
                "post_number": p.get("post_number"),
                "author": p.get("username"),
                "created_at": p.get("created_at"),
                "raw": p.get("raw"),
                "text": html_to_text(p.get("cooked", "")),
                "url": f"{base_url}/t/{p.get('topic_id')}/{p.get('post_number', 1)}",
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def cmd_notifications(args) -> None:
    site_cfg = get_site_config(args.site)
    base_url = site_cfg["url"]
    data = forum_request(site_cfg, "/notifications.json", require_auth=True)
    raw_items = (data or {}).get("notifications", [])
    unread_total = sum(1 for n in raw_items if not n.get("read"))

    formatted = []
    for n in raw_items:
        ntype_id = n.get("notification_type")
        ntype_name = NOTIFICATION_TYPES.get(ntype_id, f"type_{ntype_id}")
        is_read = bool(n.get("read"))
        if args.unread and is_read:
            continue
        if args.replies_only and ntype_name not in INTERACTION_NOTIFICATION_TYPES:
            continue
        ndata = n.get("data") if isinstance(n.get("data"), dict) else {}
        tid = n.get("topic_id")
        pnum = n.get("post_number")
        formatted.append(
            {
                "id": n.get("id"),
                "type": ntype_name,
                "read": is_read,
                "created_at": n.get("created_at"),
                "topic_id": tid,
                "post_number": pnum,
                "title": ndata.get("topic_title") or n.get("fancy_title") or "",
                "from_user": ndata.get("original_username") or ndata.get("display_username") or "",
                "excerpt": html_to_text(ndata.get("excerpt") or ""),
                "url": f"{base_url}/t/{tid}/{pnum or 1}" if tid else None,
            }
        )
        if len(formatted) >= args.limit:
            break

    print(
        json.dumps(
            {
                "site": site_cfg["id"],
                "forum_name": site_cfg["name"],
                "forum": base_url,
                "unread_only": bool(args.unread),
                "replies_only": bool(args.replies_only),
                "unread_in_fetched": unread_total,
                "count": len(formatted),
                "notifications": formatted,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def cmd_messages(args) -> None:
    site_cfg = get_site_config(args.site)
    base_url = site_cfg["url"]
    username = get_identity(site_cfg)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", username):
        raise UserFacingError("Username returned by forum contains unsupported characters for PM path.", code="invalid_response")

    endpoint = (
        f"/topics/private-messages-sent/{username}.json"
        if args.box == "sent"
        else f"/topics/private-messages/{username}.json"
    )
    data = forum_request(site_cfg, endpoint, require_auth=True)
    users = {u["id"]: u.get("username") for u in (data or {}).get("users", []) if "id" in u}
    raw_topics = (data or {}).get("topic_list", {}).get("topics", [])

    messages = []
    unread_total = 0
    for t in raw_topics:
        unread_posts = int(t.get("unread_posts") or t.get("new_posts") or 0)
        unseen = bool(t.get("unseen"))
        is_unread = unseen or unread_posts > 0
        if is_unread:
            unread_total += 1
        if args.unread and not is_unread:
            continue
        participants = []
        for p in t.get("posters") or []:
            uname = users.get(p.get("user_id"))
            if uname and uname not in participants:
                participants.append(uname)
        tid = t.get("id")
        messages.append(
            {
                "topic_id": tid,
                "title": t.get("title"),
                "participants": participants,
                "last_poster": t.get("last_poster_username") or "",
                "posts_count": t.get("posts_count"),
                "unread": is_unread,
                "unread_posts": unread_posts,
                "created_at": t.get("created_at"),
                "last_posted_at": t.get("last_posted_at") or t.get("bumped_at"),
                "url": f"{base_url}/t/{tid}" if tid else None,
            }
        )
        if len(messages) >= args.limit:
            break

    print(
        json.dumps(
            {
                "site": site_cfg["id"],
                "forum_name": site_cfg["name"],
                "forum": base_url,
                "username": username,
                "box": args.box,
                "unread_only": bool(args.unread),
                "unread_in_fetched": unread_total,
                "count": len(messages),
                "messages": messages,
                "hint": f"Use `read-topic --site {site_cfg['id']} <topic_id>` to read a conversation, or `reply --site {site_cfg['id']} <topic_id>` to preview a reply.",
            },
            ensure_ascii=False,
            indent=2,
        )
    )


# ---------- Write / Edit / Delete operations (preview-only unless --confirm) ----------

def _read_body_arg(raw: str | None, raw_file: str | None) -> str:
    if raw_file:
        content = Path(raw_file).read_text(encoding="utf-8")
    elif raw is not None:
        content = raw
    else:
        raise UserFacingError("Provide post content with `--raw` or `--raw-file`.", code="invalid_args")
    if not content.strip():
        raise UserFacingError("Post body cannot be empty.", code="invalid_args")
    return content


def _classify_post_result(
    site_cfg: dict[str, str],
    res: dict | None,
    *,
    kind: str,
    fallback_topic_id: int | None = None,
) -> dict:
    """Distinguish published, pending_review (enqueued), and unknown states."""
    base_url = site_cfg["url"]
    data = res if isinstance(res, dict) else {}
    action = data.get("action")
    pending_post = data.get("pending_post") if isinstance(data.get("pending_post"), dict) else None

    common = {
        "site": site_cfg["id"],
        "forum_name": site_cfg["name"],
        "forum": base_url,
        "kind": kind,
    }

    if action == "enqueued" or pending_post is not None:
        return {
            **common,
            "status": "pending_review",
            "published": False,
            "action": action or "enqueued",
            "pending_post_id": (pending_post or {}).get("id"),
            "topic_id": data.get("topic_id") or (pending_post or {}).get("topic_id") or fallback_topic_id,
            "post_id": None,
            "url": None,
            "message": "Submission entered the forum moderation queue and is not public yet. Do not resubmit.",
        }

    tid = data.get("topic_id") or fallback_topic_id
    pid = data.get("id")
    pnum = data.get("post_number")
    if isinstance(tid, int) and isinstance(pid, int):
        eff_pnum = pnum if isinstance(pnum, int) else 1
        return {
            **common,
            "status": "published",
            "published": True,
            "topic_id": tid,
            "post_id": pid,
            "post_number": eff_pnum,
            "author": data.get("username"),
            "url": f"{base_url}/t/{tid}/{eff_pnum}",
            "action": action,
        }

    return {
        **common,
        "status": "unknown",
        "published": False,
        "topic_id": tid,
        "post_id": pid,
        "post_number": pnum,
        "author": data.get("username"),
        "url": None,
        "action": action,
        "message": "Forum returned an ambiguous response. Read back the forum before retrying to avoid duplicates.",
    }


def cmd_upload(args) -> None:
    site_cfg = get_site_config(args.site)
    file_path = Path(args.file).expanduser().resolve()
    if not file_path.is_file():
        raise UserFacingError(f"Local file not found: {file_path}", code="invalid_args")
    preview = {
        "action": "upload_image",
        "site": site_cfg["id"],
        "forum_name": site_cfg["name"],
        "forum": site_cfg["url"],
        "file_name": file_path.name,
        "file_size_bytes": file_path.stat().st_size,
    }
    if not args.confirm:
        print(
            json.dumps(
                {
                    "preview_only": True,
                    **preview,
                    "hint": "Show this preview to the user and obtain explicit confirmation before passing --confirm.",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    res = forum_request(
        site_cfg,
        "/uploads.json",
        method="POST",
        upload_file=file_path,
        upload_fields={"type": "composer"},
        require_auth=True,
    )
    print(
        json.dumps(
            {
                "uploaded": True,
                "site": site_cfg["id"],
                "forum_name": site_cfg["name"],
                "forum": site_cfg["url"],
                "original_filename": res.get("original_filename"),
                "short_url": res.get("short_url"),
                "url": res.get("url"),
                "markdown": f"![{file_path.stem}]({res.get('short_url')})",
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def cmd_new_topic(args) -> None:
    site_cfg = get_site_config(args.site)
    raw = _read_body_arg(args.raw, args.raw_file)
    body = {"title": args.title, "raw": raw, "category": args.category}
    if not args.confirm:
        print(
            json.dumps(
                {
                    "preview_only": True,
                    "action": "create_topic",
                    "site": site_cfg["id"],
                    "forum_name": site_cfg["name"],
                    "forum": site_cfg["url"],
                    "payload": body,
                    "hint": "Show the full preview (including target forum and category) and get explicit user confirmation before passing --confirm.",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    res = forum_request(site_cfg, "/posts.json", method="POST", json_body=body, require_auth=True)
    result = _classify_post_result(site_cfg, res, kind="topic")
    print(json.dumps(result, ensure_ascii=False, indent=2))


def cmd_reply(args) -> None:
    site_cfg = get_site_config(args.site)
    raw = _read_body_arg(args.raw, args.raw_file)
    topic_info = forum_request(site_cfg, f"/t/{args.topic_id}.json")
    body = {"topic_id": args.topic_id, "raw": raw}
    if args.floor:
        body["reply_to_post_number"] = args.floor
    if not args.confirm:
        print(
            json.dumps(
                {
                    "preview_only": True,
                    "action": "reply_topic",
                    "site": site_cfg["id"],
                    "forum_name": site_cfg["name"],
                    "forum": site_cfg["url"],
                    "target_topic_title": topic_info.get("title"),
                    "target_url": f"{site_cfg['url']}/t/{args.topic_id}",
                    "payload": body,
                    "hint": "Show the full preview (including target forum and topic) and get explicit user confirmation before passing --confirm.",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    res = forum_request(site_cfg, "/posts.json", method="POST", json_body=body, require_auth=True)
    result = _classify_post_result(site_cfg, res, kind="reply", fallback_topic_id=args.topic_id)
    print(json.dumps(result, ensure_ascii=False, indent=2))


def cmd_edit_post(args) -> None:
    site_cfg = get_site_config(args.site)
    raw = _read_body_arg(args.raw, args.raw_file)
    existing = forum_request(site_cfg, f"/posts/{args.post_id}.json", require_auth=True)
    payload = {"post": {"raw": raw}}
    if args.reason:
        payload["post"]["edit_reason"] = args.reason
    if not args.confirm:
        print(
            json.dumps(
                {
                    "preview_only": True,
                    "action": "edit_post",
                    "site": site_cfg["id"],
                    "forum_name": site_cfg["name"],
                    "forum": site_cfg["url"],
                    "post_id": args.post_id,
                    "topic_id": existing.get("topic_id"),
                    "author": existing.get("username"),
                    "old_text_excerpt": html_to_text(existing.get("cooked", ""))[:200],
                    "new_raw": raw,
                    "edit_reason": args.reason,
                    "hint": "Show the edit diff to the user and obtain explicit confirmation before passing --confirm.",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    res = forum_request(site_cfg, f"/posts/{args.post_id}.json", method="PUT", json_body=payload, require_auth=True)
    post = (res or {}).get("post", {})
    print(
        json.dumps(
            {
                "edited": True,
                "site": site_cfg["id"],
                "forum_name": site_cfg["name"],
                "forum": site_cfg["url"],
                "post_id": post.get("id", args.post_id),
                "topic_id": post.get("topic_id"),
                "post_number": post.get("post_number"),
                "url": f"{site_cfg['url']}/t/{post.get('topic_id')}/{post.get('post_number', 1)}",
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def cmd_edit_topic(args) -> None:
    site_cfg = get_site_config(args.site)
    if not args.title and not args.category:
        raise UserFacingError("Provide at least one of `--title` or `--category`.", code="invalid_args")
    existing = forum_request(site_cfg, f"/t/{args.topic_id}.json", require_auth=True)
    payload = {}
    if args.title:
        payload["title"] = args.title
    if args.category:
        payload["category_id"] = args.category
    if not args.confirm:
        print(
            json.dumps(
                {
                    "preview_only": True,
                    "action": "edit_topic",
                    "site": site_cfg["id"],
                    "forum_name": site_cfg["name"],
                    "forum": site_cfg["url"],
                    "topic_id": args.topic_id,
                    "old_title": existing.get("title"),
                    "old_category_id": existing.get("category_id"),
                    "updates": payload,
                    "hint": "Show the topic edit preview and obtain explicit user confirmation before passing --confirm.",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    res = forum_request(site_cfg, f"/t/-/{args.topic_id}.json", method="PUT", json_body=payload, require_auth=True)
    basic = (res or {}).get("basic_topic", {})
    print(
        json.dumps(
            {
                "edited": True,
                "site": site_cfg["id"],
                "forum_name": site_cfg["name"],
                "forum": site_cfg["url"],
                "topic_id": basic.get("id", args.topic_id),
                "title": basic.get("title", args.title),
                "url": f"{site_cfg['url']}/t/{args.topic_id}",
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def cmd_delete_post(args) -> None:
    site_cfg = get_site_config(args.site)
    existing = forum_request(site_cfg, f"/posts/{args.post_id}.json", require_auth=True)
    summary = {
        "action": "delete_post",
        "site": site_cfg["id"],
        "forum_name": site_cfg["name"],
        "forum": site_cfg["url"],
        "post_id": existing.get("id", args.post_id),
        "topic_id": existing.get("topic_id"),
        "post_number": existing.get("post_number"),
        "author": existing.get("username"),
        "created_at": existing.get("created_at"),
        "excerpt": html_to_text(existing.get("cooked", ""))[:300],
        "url": f"{site_cfg['url']}/t/{existing.get('topic_id')}/{existing.get('post_number', 1)}",
    }
    if not args.confirm:
        print(
            json.dumps(
                {
                    "preview_only": True,
                    **summary,
                    "hint": "Deleting a post is destructive. Show these details to the user and get explicit confirmation before passing --confirm.",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    forum_request(site_cfg, f"/posts/{args.post_id}.json", method="DELETE", require_auth=True)
    print(json.dumps({"deleted": True, **summary}, ensure_ascii=False, indent=2))


def cmd_delete_topic(args) -> None:
    site_cfg = get_site_config(args.site)
    existing = forum_request(site_cfg, f"/t/{args.topic_id}.json", require_auth=True)
    first_post = ((existing or {}).get("post_stream", {}).get("posts") or [{}])[0]
    summary = {
        "action": "delete_topic",
        "site": site_cfg["id"],
        "forum_name": site_cfg["name"],
        "forum": site_cfg["url"],
        "topic_id": existing.get("id", args.topic_id),
        "title": existing.get("title"),
        "author": first_post.get("username", ""),
        "posts_count": existing.get("posts_count"),
        "created_at": existing.get("created_at"),
        "excerpt": html_to_text(first_post.get("cooked", ""))[:300],
        "url": f"{site_cfg['url']}/t/{args.topic_id}",
    }
    if not args.confirm:
        print(
            json.dumps(
                {
                    "preview_only": True,
                    **summary,
                    "hint": "Deleting a topic is destructive and restricted by forum permissions. Show these details and get explicit confirmation before passing --confirm.",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    forum_request(site_cfg, f"/t/{args.topic_id}.json", method="DELETE", require_auth=True)
    print(json.dumps({"deleted": True, **summary}, ensure_ascii=False, indent=2))


def positive_int(value: str) -> int:
    num = int(value)
    if num < 1:
        raise argparse.ArgumentTypeError("ID or limit must be a positive integer.")
    return num


def _add_site_arg(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument(
        "--site",
        choices=tuple(SITES.keys()),
        default=argparse.SUPPRESS,
        help="Target forum site: cn (forum.d5render.cn) or global (forum.d5render.com)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="D5 Forum (China & Global) local Agent CLI tool"
    )
    parser.add_argument(
        "--site",
        choices=tuple(SITES.keys()),
        default=None,
        help="Target forum site: cn (forum.d5render.cn) or global (forum.d5render.com)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("setup", help="Install authorization dependencies in the dedicated environment").set_defaults(func=cmd_setup)

    p_conn = sub.add_parser("connect", allow_abbrev=False, help="Authorize via browser and store credential securely")
    _add_site_arg(p_conn)
    p_conn.add_argument("--install-deps", action="store_true",
                        help="With user consent, install missing authorization dependencies and continue")
    p_conn.add_argument("--deps-checked", action="store_true", help=argparse.SUPPRESS)
    p_conn.add_argument("--read-only", action="store_true", help="Request read-only (read) scope")
    p_conn.add_argument("--detach", action="store_true", help="Start detached background listener and open browser (cannot be combined with --no-open)")
    p_conn.add_argument("--no-open", action="store_true", help="Print local start URL instead of opening browser (use in a persistent foreground terminal)")
    p_conn.add_argument("--force", action="store_true", help="Replace existing local credential (e.g., scope upgrade or after revocation)")
    p_conn.add_argument("--ready-file", help=argparse.SUPPRESS)
    p_conn.set_defaults(func=cmd_connect)

    p_stat = sub.add_parser("status", help="Check local authorization and verify forum identity")
    _add_site_arg(p_stat)
    p_stat.add_argument("--all", action="store_true", help="Inspect both cn and global forum connection states")
    p_stat.set_defaults(func=cmd_status)

    p_forget = sub.add_parser("forget", help="Remove local stored credential for a site")
    _add_site_arg(p_forget)
    p_forget.set_defaults(func=cmd_forget)

    p_cat = sub.add_parser("categories", help="List forum categories and their IDs")
    _add_site_arg(p_cat)
    p_cat.add_argument("--anonymous", action="store_true", help="Read public categories anonymously")
    p_cat.set_defaults(func=cmd_categories)

    p_lat = sub.add_parser("latest", help="List latest topics")
    _add_site_arg(p_lat)
    p_lat.add_argument("--order", choices=("created", "bumped"), default="created", help="created=by creation time, bumped=by latest activity")
    p_lat.add_argument("--limit", type=positive_int, default=10, help="Number of topics to return (default: 10)")
    p_lat.add_argument("--anonymous", action="store_true", help="Read public topics anonymously")
    p_lat.set_defaults(func=cmd_latest)

    p_search = sub.add_parser("search", help="Search forum posts by keyword")
    _add_site_arg(p_search)
    p_search.add_argument("query", help="Search query")
    p_search.add_argument("--limit", type=positive_int, default=10, help="Number of results to return (default: 10)")
    p_search.add_argument("--anonymous", action="store_true", help="Search public posts anonymously")
    p_search.set_defaults(func=cmd_search)

    p_rt = sub.add_parser("read-topic", help="Read a topic and its posts")
    _add_site_arg(p_rt)
    p_rt.add_argument("topic_id", type=positive_int)
    p_rt.add_argument("--all", action="store_true", help="Fetch all posts in the topic")
    p_rt.add_argument("--anonymous", action="store_true", help="Read public topic anonymously")
    p_rt.set_defaults(func=cmd_read_topic)

    p_rp = sub.add_parser("read-post", help="Read a single post by ID")
    _add_site_arg(p_rp)
    p_rp.add_argument("post_id", type=positive_int)
    p_rp.add_argument("--anonymous", action="store_true", help="Read public post anonymously")
    p_rp.set_defaults(func=cmd_read_post)

    p_notif = sub.add_parser("notifications", help="Check your notifications (replies, mentions, PM alerts)")
    _add_site_arg(p_notif)
    p_notif.add_argument("--unread", action="store_true", help="Show only unread notifications")
    p_notif.add_argument("--replies-only", action="store_true", help="Show only replies, mentions, quotes, and PM notifications")
    p_notif.add_argument("--limit", type=positive_int, default=20, help="Number of notifications to return (default: 20)")
    p_notif.set_defaults(func=cmd_notifications)

    p_msg = sub.add_parser("messages", help="List your private message (PM) conversations")
    _add_site_arg(p_msg)
    p_msg.add_argument("--box", choices=("inbox", "sent"), default="inbox", help="Mailbox to inspect (default: inbox)")
    p_msg.add_argument("--unread", action="store_true", help="Show only unread private messages")
    p_msg.add_argument("--limit", type=positive_int, default=20, help="Number of conversations to return (default: 20)")
    p_msg.set_defaults(func=cmd_messages)

    p_up = sub.add_parser("upload", help="Upload a local image and return short_url (preview-only by default)")
    _add_site_arg(p_up)
    p_up.add_argument("file", help="Path to local image file")
    p_up.add_argument("--confirm", action="store_true", help="Confirm and execute upload")
    p_up.set_defaults(func=cmd_upload)

    p_new = sub.add_parser("new-topic", help="Create a new topic (preview-only by default)")
    _add_site_arg(p_new)
    p_new.add_argument("--category", type=positive_int, required=True, help="Category ID on the target site")
    p_new.add_argument("--title", required=True, help="Topic title")
    p_new.add_argument("--raw", help="Markdown body")
    p_new.add_argument("--raw-file", help="Read Markdown body from a UTF-8 file")
    p_new.add_argument("--confirm", action="store_true", help="Confirm and publish topic")
    p_new.set_defaults(func=cmd_new_topic)

    p_rep = sub.add_parser("reply", help="Reply to a topic or specific post number (preview-only by default)")
    _add_site_arg(p_rep)
    p_rep.add_argument("topic_id", type=positive_int)
    p_rep.add_argument("--floor", type=positive_int, help="Reply to a specific post_number")
    p_rep.add_argument("--raw", help="Markdown reply body")
    p_rep.add_argument("--raw-file", help="Read reply body from a UTF-8 file")
    p_rep.add_argument("--confirm", action="store_true", help="Confirm and publish reply")
    p_rep.set_defaults(func=cmd_reply)

    p_ep = sub.add_parser("edit-post", help="Edit an existing post (preview-only by default)")
    _add_site_arg(p_ep)
    p_ep.add_argument("post_id", type=positive_int)
    p_ep.add_argument("--raw", help="Updated Markdown body")
    p_ep.add_argument("--raw-file", help="Read updated body from a UTF-8 file")
    p_ep.add_argument("--reason", help="Optional edit reason")
    p_ep.add_argument("--confirm", action="store_true", help="Confirm and save edit")
    p_ep.set_defaults(func=cmd_edit_post)

    p_et = sub.add_parser("edit-topic", help="Edit a topic's title or category (preview-only by default)")
    _add_site_arg(p_et)
    p_et.add_argument("topic_id", type=positive_int)
    p_et.add_argument("--title", help="New title")
    p_et.add_argument("--category", type=positive_int, help="New category ID on the target site")
    p_et.add_argument("--confirm", action="store_true", help="Confirm and save edit")
    p_et.set_defaults(func=cmd_edit_topic)

    p_dp = sub.add_parser("delete-post", help="Delete a post (reads back and previews by default)")
    _add_site_arg(p_dp)
    p_dp.add_argument("post_id", type=positive_int)
    p_dp.add_argument("--confirm", action="store_true", help="Confirm and delete post")
    p_dp.set_defaults(func=cmd_delete_post)

    p_dt = sub.add_parser("delete-topic", help="Delete a topic (reads back and previews by default)")
    _add_site_arg(p_dt)
    p_dt.add_argument("topic_id", type=positive_int)
    p_dt.add_argument("--confirm", action="store_true", help="Confirm and delete topic")
    p_dt.set_defaults(func=cmd_delete_topic)

    return parser


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    try:
        main()
    except UserFacingError as e:
        status = "confirmation_required" if e.code == "missing_dependency" else "failed"
        print(json.dumps({"status": status, "code": e.code, "error": str(e)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
    except (KeyboardInterrupt, EOFError):
        print(json.dumps({"status": "failed", "code": "cancelled", "error": "Operation cancelled."}, ensure_ascii=False), file=sys.stderr)
        sys.exit(130)
    except Exception as e:
        print(
            json.dumps(
                {
                    "status": "failed",
                    "code": "unexpected_error",
                    "error": (
                        f"Unexpected error ({type(e).__name__}). If a write was in flight, "
                        "read back the forum before retrying to avoid duplicate posts."
                    ),
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        sys.exit(1)
