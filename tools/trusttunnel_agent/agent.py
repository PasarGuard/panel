"""Restricted local control agent for one TrustTunnel endpoint.

Run this service as the same unprivileged OS user as trusttunnel_endpoint. Expose
it only on a private HTTPS network to the billing backend. It accepts a narrow
credential upsert/revoke API; it never accepts shell commands or file paths.
"""

import hmac
import json
import os
import re
import signal
import subprocess
import tempfile
import tomllib
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, Header, HTTPException, status
from pydantic import BaseModel, Field

app = FastAPI(title="TrustTunnel Access Agent", docs_url=None, redoc_url=None, openapi_url=None)
USERNAME_PATTERN = re.compile(r"^planb_[a-f0-9]{24}$")
MAX_CREDENTIAL_FILE_BYTES = 4 * 1024 * 1024


def _required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} is required")
    return value


def _agent_token() -> str:
    token = _required_env("TRUSTTUNNEL_AGENT_TOKEN")
    if len(token) < 32:
        raise RuntimeError("TRUSTTUNNEL_AGENT_TOKEN must have at least 32 characters")
    return token


def _authorized(value: str | None) -> None:
    expected = "Bearer " + _agent_token()
    if not value or not hmac.compare_digest(value, expected):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Unauthorized")


class CredentialInput(BaseModel):
    username: str = Field(pattern=USERNAME_PATTERN.pattern)
    password: str = Field(min_length=32, max_length=160, pattern=r"^[A-Za-z0-9_-]+$")


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _encode_credentials(clients: list[dict[str, str]]) -> bytes:
    rows = []
    for client in clients:
        if set(client) != {"username", "password"}:
            raise ValueError("Unsupported credential fields")
        rows.extend(("[[client]]", f"username = {_toml_string(client['username'])}", f"password = {_toml_string(client['password'])}", ""))
    return ("\n".join(rows).rstrip() + "\n").encode("utf-8")


def _atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".credentials.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


@contextmanager
def _file_lock(credentials_file: Path):
    import fcntl

    lock_path = credentials_file.with_suffix(credentials_file.suffix + ".planb.lock")
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def _read_clients(path: Path) -> list[dict[str, str]]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return []
    if len(raw) > MAX_CREDENTIAL_FILE_BYTES:
        raise RuntimeError("TrustTunnel credential file is too large")
    try:
        parsed = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise RuntimeError("TrustTunnel credential file is invalid") from None
    if set(parsed) - {"client"}:
        raise RuntimeError("TrustTunnel credential file has unsupported top-level settings")
    clients = parsed.get("client", [])
    if not isinstance(clients, list):
        raise RuntimeError("TrustTunnel credential file has invalid client records")
    result = []
    names: set[str] = set()
    for item in clients:
        if (not isinstance(item, dict) or set(item) != {"username", "password"}
                or not all(isinstance(item[key], str) for key in ("username", "password"))):
            raise RuntimeError("TrustTunnel credential file has unsupported client records")
        if item["username"] in names:
            raise RuntimeError("TrustTunnel credential file has duplicate usernames")
        names.add(item["username"])
        result.append({"username": item["username"], "password": item["password"]})
    return result


def _reload_endpoint() -> None:
    binary = Path(_required_env("TRUSTTUNNEL_ENDPOINT_BINARY")).resolve()
    settings = Path(_required_env("TRUSTTUNNEL_SETTINGS_FILE")).resolve()
    hosts = Path(_required_env("TRUSTTUNNEL_HOSTS_FILE")).resolve()
    subscription_address = _required_env("TRUSTTUNNEL_SUBSCRIPTION_ADDRESS")
    parsed = urlparse("https://" + subscription_address)
    if not parsed.hostname or parsed.path or parsed.username or parsed.password:
        raise RuntimeError("TRUSTTUNNEL_SUBSCRIPTION_ADDRESS must be a host or host:port")
    # Locate the exact configured process without shell parsing or user-controlled args.
    expected_binary = str(binary).encode()
    pids = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            command = (entry / "cmdline").read_bytes().split(b"\0", 1)[0]
            if command and Path(os.fsdecode(command)).resolve() == binary:
                pids.append(int(entry.name))
        except (OSError, RuntimeError, ValueError):
            continue
    if len(pids) != 1:
        raise RuntimeError("Could not identify exactly one TrustTunnel endpoint process")
    os.kill(pids[0], signal.SIGHUP)


def _export_deeplink(username: str) -> str:
    binary = _required_env("TRUSTTUNNEL_ENDPOINT_BINARY")
    settings = _required_env("TRUSTTUNNEL_SETTINGS_FILE")
    hosts = _required_env("TRUSTTUNNEL_HOSTS_FILE")
    address = _required_env("TRUSTTUNNEL_SUBSCRIPTION_ADDRESS")
    result = subprocess.run(
        [binary, settings, hosts, "--client_config", username, "--address", address,
         "--format", "deeplink", "--subscription-only"],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
        shell=False,
        env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
    )
    if result.returncode != 0:
        # Never return stdout/stderr because a bad CLI invocation could print secrets.
        raise RuntimeError("TrustTunnel failed to export the client link")
    links = [line.strip() for line in result.stdout.splitlines() if line.strip().startswith("tt://")]
    if len(links) != 1 or len(links[0]) > 8192 or any(char.isspace() for char in links[0]):
        raise RuntimeError("TrustTunnel returned an invalid client link")
    return links[0]


def _change_credential(username: str, password: str | None) -> None:
    if not USERNAME_PATTERN.fullmatch(username):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Invalid username")
    path = Path(_required_env("TRUSTTUNNEL_CREDENTIALS_FILE")).resolve()
    with _file_lock(path):
        old_payload = path.read_bytes() if path.exists() else b""
        clients = _read_clients(path)
        matches = [client for client in clients if client["username"] == username]
        if len(matches) > 1:
            raise RuntimeError("Duplicate managed TrustTunnel credential")
        clients = [client for client in clients if client["username"] != username]
        if password is not None:
            clients.append({"username": username, "password": password})
        updated = _encode_credentials(clients)
        _atomic_write(path, updated)
        try:
            _reload_endpoint()
        except Exception:
            _atomic_write(path, old_payload)
            try:
                _reload_endpoint()
            except Exception:
                pass
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "TrustTunnel reload failed") from None


@app.post("/v1/credentials")
def upsert_credential(payload: CredentialInput, authorization: str | None = Header(default=None)):
    _authorized(authorization)
    _change_credential(payload.username, payload.password)
    try:
        deeplink = _export_deeplink(payload.username)
    except Exception:
        # The credential is active, but the backend receives no secret link and will retry.
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "TrustTunnel link export failed") from None
    return {"ok": True, "deeplink": deeplink}


@app.delete("/v1/credentials/{username}")
def revoke_credential(username: str, authorization: str | None = Header(default=None)):
    _authorized(authorization)
    _change_credential(username, None)
    return {"ok": True}
