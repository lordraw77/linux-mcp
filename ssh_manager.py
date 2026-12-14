"""SSH connection manager: loads config from .env and provides helpers for
executing commands and transferring files on remote Linux servers via paramiko.

Connections are pooled per server (one SSH transport, many channels) and
re-established transparently when they drop.
"""

from __future__ import annotations

import atexit
import concurrent.futures
import os
import posixpath
import re
import stat
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator, Optional

import paramiko
from dotenv import load_dotenv

load_dotenv()


# ──────────────────────────────────────────────────────────────────────────────
# Limits
# ──────────────────────────────────────────────────────────────────────────────

CONNECT_TIMEOUT = 30                     # seconds for TCP connect + auth
MAX_OUTPUT_BYTES = 5 * 1024 * 1024       # per stream; the rest is drained and dropped
READ_FILE_MAX_BYTES = 2 * 1024 * 1024    # default cap for read_file
MAX_CHANNELS_PER_SERVER = 8              # sshd MaxSessions defaults to 10
BROADCAST_MAX_WORKERS = 16


# ──────────────────────────────────────────────────────────────────────────────
# Data types / errors
# ──────────────────────────────────────────────────────────────────────────────

class ServerNotFoundError(LookupError):
    """Raised when a server_id is not present in the registry."""


@dataclass
class ServerConfig:
    id: str
    label: str
    host: str
    port: int
    user: str
    password: Optional[str]
    key_path: Optional[str]
    sudo_password: Optional[str]
    vmid: Optional[str]
    tags: Optional[str]

    @property
    def is_root(self) -> bool:
        return self.user == "root"

    @property
    def tag_list(self) -> list[str]:
        """Tags split on ';' (trimmed, empty items dropped)."""
        return [t.strip() for t in (self.tags or "").split(";") if t.strip()]


@dataclass
class CommandResult:
    stdout: str
    stderr: str
    exit_code: int
    timed_out: bool = False
    truncated: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out

    def as_dict(self) -> dict:
        d = {
            "stdout": self.stdout,
            "stderr": self.stderr,
            "exit_code": self.exit_code,
            "ok": self.ok,
        }
        if self.timed_out:
            d["timed_out"] = True
        if self.truncated:
            d["truncated"] = True
        return d


# ──────────────────────────────────────────────────────────────────────────────
# Server registry
# ──────────────────────────────────────────────────────────────────────────────

_HOST_VAR_RE = re.compile(r"^UXMCP_SERVER_(\d+)_HOST$")


def _warn(msg: str) -> None:
    # stdout is the MCP JSON-RPC channel in stdio mode: never print there.
    print(f"[linux-ssh-mcp] WARNING: {msg}", file=sys.stderr, flush=True)


def load_servers() -> dict[str, ServerConfig]:
    """Reads UXMCP_SERVER_N_* variables and builds the server registry.

    Every N with a non-empty UXMCP_SERVER_N_HOST is loaded; gaps in the
    numbering are allowed. Invalid entries are skipped with a warning on stderr.
    """
    indexes = sorted(
        int(m.group(1))
        for key in os.environ
        if (m := _HOST_VAR_RE.match(key)) and os.environ[key].strip()
    )
    servers: dict[str, ServerConfig] = {}
    for i in indexes:
        prefix = f"UXMCP_SERVER_{i}_"
        raw_port = (os.getenv(prefix + "PORT") or "22").strip()
        try:
            port = int(raw_port)
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            _warn(f"{prefix}PORT={raw_port!r} is not a valid port: server {i} skipped")
            continue
        srv_id = str(i)
        servers[srv_id] = ServerConfig(
            id=srv_id,
            label=os.getenv(prefix + "LABEL", f"server-{i}"),
            host=os.environ[prefix + "HOST"].strip(),
            port=port,
            user=os.getenv(prefix + "USER", "root"),
            password=os.getenv(prefix + "PASSWORD") or None,
            key_path=os.getenv(prefix + "KEY_PATH") or None,
            sudo_password=os.getenv(prefix + "SUDO_PASSWORD") or None,
            vmid=(os.getenv(prefix + "VMID") or "").strip() or None,
            tags=(os.getenv(prefix + "TAGS") or "").strip() or None,
        )
    return servers


SERVERS: dict[str, ServerConfig] = load_servers()


def _get_config(server_id: str) -> ServerConfig:
    cfg = SERVERS.get(str(server_id))
    if cfg is None:
        raise ServerNotFoundError(
            f"Server '{server_id}' not found. Available: {list(SERVERS.keys())}"
        )
    return cfg


# ──────────────────────────────────────────────────────────────────────────────
# Connection pool
# ──────────────────────────────────────────────────────────────────────────────

_POOL: dict[str, paramiko.SSHClient] = {}
_POOL_LOCK = threading.Lock()
_SERVER_LOCKS: dict[str, threading.Lock] = {}
_SERVER_SEMAPHORES: dict[str, threading.BoundedSemaphore] = {}


def _per_server(server_id: str) -> tuple[threading.Lock, threading.BoundedSemaphore]:
    with _POOL_LOCK:
        if server_id not in _SERVER_LOCKS:
            _SERVER_LOCKS[server_id] = threading.Lock()
            _SERVER_SEMAPHORES[server_id] = threading.BoundedSemaphore(MAX_CHANNELS_PER_SERVER)
        return _SERVER_LOCKS[server_id], _SERVER_SEMAPHORES[server_id]


def _connect(cfg: ServerConfig) -> paramiko.SSHClient:
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    kwargs: dict = {
        "hostname": cfg.host,
        "port": cfg.port,
        "username": cfg.user,
        "timeout": CONNECT_TIMEOUT,
        "banner_timeout": CONNECT_TIMEOUT,
        "auth_timeout": CONNECT_TIMEOUT,
        "allow_agent": True,
        "look_for_keys": cfg.key_path is None,
    }
    if cfg.key_path:
        kwargs["key_filename"] = cfg.key_path
    if cfg.password:
        kwargs["password"] = cfg.password
    client.connect(**kwargs)
    transport = client.get_transport()
    if transport is not None:
        transport.set_keepalive(30)
    return client


def _is_alive(client: paramiko.SSHClient) -> bool:
    transport = client.get_transport()
    if transport is None or not transport.is_active():
        return False
    try:
        transport.send_ignore()  # cheap probe: raises if the socket is dead
        return True
    except (paramiko.SSHException, EOFError, OSError):
        return False


def _get_client(cfg: ServerConfig) -> paramiko.SSHClient:
    lock, _ = _per_server(cfg.id)
    with lock:
        client = _POOL.get(cfg.id)
        if client is not None and _is_alive(client):
            return client
        if client is not None:
            client.close()
        client = _connect(cfg)
        _POOL[cfg.id] = client
        return client


def _drop_client(server_id: str, client: paramiko.SSHClient) -> None:
    lock, _ = _per_server(server_id)
    with lock:
        if _POOL.get(server_id) is client:
            del _POOL[server_id]
    client.close()


def close_all() -> None:
    """Close every pooled SSH connection."""
    with _POOL_LOCK:
        clients = list(_POOL.values())
        _POOL.clear()
    for c in clients:
        try:
            c.close()
        except Exception:  # noqa: BLE001
            pass


atexit.register(close_all)


@contextmanager
def _session(server_id: str) -> Iterator[tuple[ServerConfig, paramiko.SSHClient]]:
    """Yields (config, pooled client). Limits concurrent channels per server and
    drops the pooled connection if it died during use."""
    cfg = _get_config(server_id)
    _, sem = _per_server(cfg.id)
    with sem:
        client = _get_client(cfg)
        try:
            yield cfg, client
        except Exception:
            if not _is_alive(client):
                _drop_client(cfg.id, client)
            raise


# ──────────────────────────────────────────────────────────────────────────────
# Low-level execution
# ──────────────────────────────────────────────────────────────────────────────

def _shell_quote(s: str) -> str:
    """Wraps a string in single quotes, escaping any embedded single quotes."""
    return "'" + s.replace("'", "'\\''") + "'"


def _run_channel(
    client: paramiko.SSHClient,
    command: str,
    timeout: float,
    stdin_data: Optional[bytes] = None,
) -> tuple[bytes, bytes, int, bool, bool]:
    """Runs *command* on a new channel (no PTY).

    stdout/stderr are drained continuously (no window-full deadlock) and the
    wall-clock *timeout* is enforced.
    Returns (stdout, stderr, exit_code, timed_out, truncated).
    """
    transport = client.get_transport()
    if transport is None:
        raise paramiko.SSHException("SSH transport not available")
    chan = transport.open_session(timeout=CONNECT_TIMEOUT)
    out, err = bytearray(), bytearray()
    truncated = False
    try:
        chan.exec_command(command)
        if stdin_data:
            chan.sendall(stdin_data)
        chan.shutdown_write()  # EOF on remote stdin

        deadline = time.monotonic() + timeout
        while True:
            progressed = False
            while chan.recv_ready():
                chunk = chan.recv(65536)
                progressed = True
                if len(out) < MAX_OUTPUT_BYTES:
                    out += chunk
                else:
                    truncated = True
            while chan.recv_stderr_ready():
                chunk = chan.recv_stderr(65536)
                progressed = True
                if len(err) < MAX_OUTPUT_BYTES:
                    err += chunk
                else:
                    truncated = True
            if (
                chan.exit_status_ready()
                and (chan.eof_received or chan.closed)
                and not chan.recv_ready()
                and not chan.recv_stderr_ready()
            ):
                break
            if time.monotonic() >= deadline:
                err += f"\n[timeout: command still running after {timeout}s, channel closed]".encode()
                return bytes(out), bytes(err), 124, True, truncated
            if not progressed:
                time.sleep(0.02)
        return bytes(out), bytes(err), chan.recv_exit_status(), False, truncated
    finally:
        chan.close()


def _sudo_prepare(
    client: paramiko.SSHClient, cfg: ServerConfig, command: str
) -> tuple[str, Optional[bytes]]:
    """Returns (wrapped_command, stdin_prefix) to run *command* through sudo.

    The password is sent on stdin (no PTY, so it is never echoed back) and
    only when sudo actually asks for one.
    """
    inner = f"sh -c {_shell_quote(command)}"
    _, _, rc, _, _ = _run_channel(client, "sudo -n true", 15)
    if rc == 0:
        return f"sudo -n {inner}", None
    password = cfg.sudo_password or cfg.password
    if not password:
        raise PermissionError(
            f"sudo on server {cfg.id} requires a password but neither "
            f"UXMCP_SERVER_{cfg.id}_SUDO_PASSWORD nor _PASSWORD is set"
        )
    return f"sudo -S -p '' {inner}", (password + "\n").encode()


def _effective_sudo(cfg: ServerConfig, use_sudo: bool) -> bool:
    return bool(use_sudo) and not cfg.is_root


# ──────────────────────────────────────────────────────────────────────────────
# Core: command execution & file transfer
# ──────────────────────────────────────────────────────────────────────────────

def execute_command(
    server_id: str,
    command: str,
    use_sudo: bool = False,
    timeout: int = 60,
    stdin_data: Optional[bytes] = None,
) -> CommandResult:
    """Executes *command* on the specified server.

    When use_sudo=True and the user is not root the command runs as
    ``sudo sh -c '<command>'``; the sudo password (or SSH password) is fed on
    stdin only if sudo requires it. *stdin_data* is passed to the command's
    stdin. *timeout* is a hard wall-clock limit in seconds.
    """
    if not command or not command.strip():
        raise ValueError("command must not be empty")
    timeout = max(1, int(timeout))
    with _session(server_id) as (cfg, client):
        if _effective_sudo(cfg, use_sudo):
            wrapped, prefix = _sudo_prepare(client, cfg, command)
            data = (prefix or b"") + (stdin_data or b"")
            out, err, rc, timed_out, truncated = _run_channel(client, wrapped, timeout, data or None)
        else:
            out, err, rc, timed_out, truncated = _run_channel(client, command, timeout, stdin_data)

    return CommandResult(
        stdout=out.decode("utf-8", errors="replace"),
        stderr=err.decode("utf-8", errors="replace"),
        exit_code=rc,
        timed_out=timed_out,
        truncated=truncated,
    )


def read_file(server_id: str, remote_path: str, max_bytes: int = READ_FILE_MAX_BYTES) -> str:
    """Reads a remote text file via SFTP (at most *max_bytes*).

    Binary files are not decoded: a short notice is returned instead.
    """
    max_bytes = max(1, int(max_bytes))
    with _session(server_id) as (_, client):
        with client.open_sftp() as sftp:
            size = sftp.stat(remote_path).st_size or 0
            with sftp.open(remote_path, "rb") as fh:
                data = fh.read(max_bytes)
    if b"\x00" in data[:8192]:
        return (f"[binary file: {remote_path} ({size} bytes) — "
                f"use download_file to fetch it]")
    text = data.decode("utf-8", errors="replace")
    if size > len(data):
        text += (f"\n[... truncated: file is {size} bytes, "
                 f"showing first {len(data)} — raise max_bytes or use tail_log/grep_logs]")
    return text


def write_file(server_id: str, remote_path: str, content: str) -> None:
    """Writes *content* to the remote file *remote_path* via SFTP."""
    with _session(server_id) as (_, client):
        with client.open_sftp() as sftp:
            with sftp.open(remote_path, "wb") as fh:
                fh.write(content.encode("utf-8"))


def upload_file(server_id: str, local_path: str, remote_path: str) -> dict:
    """Uploads a local file to the remote server via SFTP.

    *local_path* is resolved on the machine where this server runs.
    Returns file size in bytes.
    """
    if not os.path.isfile(local_path):
        raise FileNotFoundError(f"Local file not found: {local_path}")
    with _session(server_id) as (_, client):
        with client.open_sftp() as sftp:
            sftp.put(local_path, remote_path)
            remote_attr = sftp.stat(remote_path)
    return {"local_path": local_path, "remote_path": remote_path, "size": remote_attr.st_size}


def download_file(server_id: str, remote_path: str, local_path: str) -> dict:
    """Downloads a remote file to the local filesystem via SFTP.

    Returns file size in bytes. If *local_path* is a directory the original
    filename is preserved inside it.
    """
    if os.path.isdir(local_path):
        local_path = os.path.join(local_path, posixpath.basename(remote_path))
    with _session(server_id) as (_, client):
        with client.open_sftp() as sftp:
            sftp.get(remote_path, local_path)
    return {"remote_path": remote_path, "local_path": local_path,
            "size": os.path.getsize(local_path)}


def list_directory(server_id: str, remote_path: str) -> list[dict]:
    """Returns directory entries for *remote_path* via SFTP."""
    with _session(server_id) as (_, client):
        with client.open_sftp() as sftp:
            attrs = sftp.listdir_attr(remote_path)
    entries = []
    for attr in attrs:
        mode = attr.st_mode
        is_dir = stat.S_ISDIR(mode) if mode else False
        is_link = stat.S_ISLNK(mode) if mode else False
        entries.append({
            "name": attr.filename,
            "type": "directory" if is_dir else ("symlink" if is_link else "file"),
            "size": attr.st_size,
            "permissions": oct(stat.S_IMODE(mode)) if mode else None,
        })
    return sorted(entries, key=lambda e: (e["type"] != "directory", e["name"]))


def get_file_stat(server_id: str, remote_path: str) -> dict:
    """Returns detailed stat information for a remote path (size, permissions,
    owner UID/GID, timestamps) via SFTP plus ``ls -la`` / ``stat`` output."""
    q = _shell_quote(remote_path)
    with _session(server_id) as (_, client):
        with client.open_sftp() as sftp:
            attr = sftp.stat(remote_path)
        out, _, _, _, _ = _run_channel(
            client, f"ls -lad -- {q} 2>/dev/null; stat -- {q} 2>/dev/null", 30
        )
    mode = attr.st_mode
    return {
        "path": remote_path,
        "size": attr.st_size,
        "uid": attr.st_uid,
        "gid": attr.st_gid,
        "permissions": oct(stat.S_IMODE(mode)) if mode else None,
        "is_dir": stat.S_ISDIR(mode) if mode else False,
        "atime": attr.st_atime,
        "mtime": attr.st_mtime,
        "stat_output": out.decode("utf-8", errors="replace").strip(),
    }


# ── Path safety ───────────────────────────────────────────────────────────────

_PROTECTED_PATHS = {
    "/", "/bin", "/boot", "/dev", "/etc", "/home", "/lib", "/lib32", "/lib64",
    "/libx32", "/opt", "/proc", "/root", "/run", "/sbin", "/srv", "/sys", "/usr",
    "/usr/bin", "/usr/lib", "/usr/lib64", "/usr/local", "/usr/sbin", "/usr/share",
    "/var", "/var/lib", "/var/log", "/var/spool",
}


def _normalize_abs_path(path: str) -> str:
    if not path or not path.startswith("/"):
        raise ValueError(f"Path must be absolute: {path!r}")
    # collapse '//' (posixpath.normpath keeps a leading '//') and resolve '.'/'..'
    return posixpath.normpath(re.sub(r"/+", "/", path))


def _guard_dangerous_path(path: str, *, refuse_top_level: bool = False) -> str:
    """Returns the normalized absolute path, or raises ValueError if it is a
    protected system path (or any top-level directory when *refuse_top_level*).

    Note: symlinks are not resolved on the remote side."""
    norm = _normalize_abs_path(path)
    if norm in _PROTECTED_PATHS or (refuse_top_level and norm.count("/") == 1):
        raise ValueError(f"Refusing to operate on protected path: {path!r} (→ {norm})")
    return norm


def delete_path(
    server_id: str,
    remote_path: str,
    recursive: bool = False,
    use_sudo: bool = False,
) -> CommandResult:
    """Deletes a file or directory on the remote server.

    The path must be absolute. Protected system paths are refused and, with
    *recursive=True*, so is every top-level directory (e.g. /data, /tmp).
    """
    norm = _guard_dangerous_path(remote_path, refuse_top_level=recursive)
    flags = "-rf" if recursive else "-f"
    return execute_command(server_id, f"rm {flags} -- {_shell_quote(norm)}", use_sudo=use_sudo)


def create_directory(server_id: str, remote_path: str, use_sudo: bool = False) -> CommandResult:
    """Creates a directory (and all parent directories) on the remote server."""
    return execute_command(
        server_id, f"mkdir -p -- {_shell_quote(remote_path)}", use_sudo=use_sudo
    )


# ──────────────────────────────────────────────────────────────────────────────
# Validation helpers
# ──────────────────────────────────────────────────────────────────────────────

_HOST_RE = re.compile(r"^[A-Za-z0-9_][\w.\-:]*$")      # hostname / IPv4 / IPv6
_NAME_RE = re.compile(r"^[A-Za-z0-9_][\w.\-]*$")        # user, container, ...


def _validate_host(host: str) -> str:
    if not _HOST_RE.match(host or ""):
        raise ValueError(f"Invalid host: {host!r}")
    return host


def _int_in_range(name: str, value, lo: int, hi: int) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be an integer") from None
    if not lo <= v <= hi:
        raise ValueError(f"{name} must be between {lo} and {hi}")
    return v


def _no_leading_dash(name: str, value: str) -> str:
    if value.startswith("-"):
        raise ValueError(f"{name} must not start with '-': {value!r}")
    return value


# ──────────────────────────────────────────────────────────────────────────────
# System information
# ──────────────────────────────────────────────────────────────────────────────

def _run_sections(server_id: str, commands: dict[str, str], use_sudo: bool = False) -> dict:
    """Runs several commands in ONE ssh exec, split by unique markers."""
    marker = "__UXMCP_SECTION__"
    script = "; ".join(f"echo {marker}{key}; {{ {cmd} ; }} 2>&1" for key, cmd in commands.items())
    result = execute_command(server_id, script, use_sudo=use_sudo)
    info: dict = {key: "" for key in commands}
    current = None
    buf: list[str] = []
    for line in result.stdout.splitlines():
        if line.startswith(marker):
            if current is not None:
                info[current] = "\n".join(buf).strip()
            current, buf = line[len(marker):], []
        else:
            buf.append(line)
    if current is not None:
        info[current] = "\n".join(buf).strip()
    return info


def get_system_info(server_id: str) -> dict:
    """Collects basic system information: hostname, uname, uptime, CPU, memory, disk, OS."""
    return _run_sections(server_id, {
        "hostname": "hostname -f 2>/dev/null || hostname",
        "uname": "uname -a",
        "uptime": "uptime -p 2>/dev/null || uptime",
        "cpu_cores": "nproc",
        "memory": "free -h",
        "disk": "df -h --output=source,size,used,avail,pcent,target 2>/dev/null || df -h",
        "os_release": "head -6 /etc/os-release 2>/dev/null",
    })


def get_network_info(server_id: str) -> dict:
    """Returns network configuration: interfaces, listening ports, and routing table."""
    return _run_sections(server_id, {
        "interfaces": "ip -o addr show 2>/dev/null || ifconfig -a 2>/dev/null",
        "listening_ports": "ss -tlnp 2>/dev/null || netstat -tlnp 2>/dev/null",
        "routing_table": "ip route show 2>/dev/null || route -n 2>/dev/null",
        "dns": "cat /etc/resolv.conf 2>/dev/null",
    })


def check_port(server_id: str, host: str, port: int, timeout: int = 5) -> dict:
    """Checks whether a TCP port is reachable from the remote server.

    Uses ``nc -z`` when available, otherwise bash's /dev/tcp.
    *host* can be 'localhost' to check a local service.
    """
    host = _validate_host(host)
    port = _int_in_range("port", port, 1, 65535)
    timeout = _int_in_range("timeout", timeout, 1, 60)
    cmd = (
        "if command -v nc >/dev/null 2>&1; then "
        f"  nc -z -w {timeout} {host} {port} >/dev/null 2>&1 && echo __OPEN__ || echo __CLOSED__; echo __VIA_NC__; "
        "else "
        f"  timeout {timeout} bash -c 'exec 3<>/dev/tcp/{host}/{port}' >/dev/null 2>&1 "
        "  && echo __OPEN__ || echo __CLOSED__; echo __VIA_DEVTCP__; "
        "fi"
    )
    result = execute_command(server_id, cmd, timeout=timeout + 15)
    out = result.stdout
    return {
        "host": host,
        "port": port,
        "state": "open" if "__OPEN__" in out else "closed",
        "method": "nc" if "__VIA_NC__" in out else "bash /dev/tcp",
    }


# ──────────────────────────────────────────────────────────────────────────────
# Process management
# ──────────────────────────────────────────────────────────────────────────────

def list_processes(server_id: str, pattern: str = "") -> list[dict]:
    """Returns running processes, optionally filtered by *pattern*
    (case-insensitive substring of the command line)."""
    cmd = "ps -eo user,pid,%cpu,%mem,vsz,rss,stat,args --no-headers"
    result = execute_command(server_id, cmd)
    needle = pattern.lower()
    processes = []
    for line in result.stdout.splitlines():
        parts = line.split(None, 7)
        if len(parts) < 8:
            continue
        if needle and needle not in parts[7].lower():
            continue
        processes.append({
            "user": parts[0], "pid": parts[1], "cpu": parts[2], "mem": parts[3],
            "vsz": parts[4], "rss": parts[5], "stat": parts[6], "command": parts[7],
        })
    return processes


def kill_process(
    server_id: str,
    target: str,
    signal: str = "TERM",
    use_sudo: bool = False,
) -> CommandResult:
    """Sends *signal* to a process identified by PID or name.

    *target* is treated as a PID if it is a number, otherwise ``pkill -f``
    is used to match against the full command line.
    """
    allowed_signals = {"TERM", "KILL", "HUP", "INT", "USR1", "USR2", "STOP", "CONT"}
    signal = signal.upper()
    if signal not in allowed_signals:
        raise ValueError(f"Signal '{signal}' not allowed. Use one of: {sorted(allowed_signals)}")
    target = str(target).strip()
    if not target:
        raise ValueError("target must not be empty")
    if target.isdigit():
        cmd = f"kill -{signal} {target}"
    else:
        cmd = f"pkill -{signal} -f -- {_shell_quote(target)}"
    return execute_command(server_id, cmd, use_sudo=use_sudo)


# ──────────────────────────────────────────────────────────────────────────────
# Service management (systemd)
# ──────────────────────────────────────────────────────────────────────────────

def service_control(server_id: str, service: str, action: str, use_sudo: bool = True) -> CommandResult:
    """Controls a systemd service.

    *action*: start, stop, restart, reload, enable, disable, status,
    is-active, is-enabled, mask, unmask.
    """
    valid_actions = {"start", "stop", "restart", "reload", "enable", "disable",
                     "status", "is-active", "is-enabled", "mask", "unmask"}
    if action not in valid_actions:
        raise ValueError(f"Action '{action}' not valid. Use: {sorted(valid_actions)}")
    if not re.match(r"^[\w@:.\-]+$", service) or service.startswith("-"):
        raise ValueError(f"Invalid service name: {service!r}")
    return execute_command(server_id, f"systemctl {action} --no-pager {service}", use_sudo=use_sudo)


def list_services(server_id: str, state: str = "all") -> list[dict]:
    """Lists systemd services filtered by *state* ('all', 'running', 'failed', 'inactive')."""
    state_filter = {
        "running": "--state=running",
        "failed": "--state=failed",
        "inactive": "--state=inactive",
    }.get(state, "")
    cmd = f"systemctl list-units --type=service --all {state_filter} --no-pager --no-legend --plain 2>/dev/null"
    result = execute_command(server_id, cmd)
    services = []
    for line in result.stdout.splitlines():
        parts = line.lstrip("●* ").split(None, 4)
        if len(parts) >= 4:
            services.append({
                "unit": parts[0], "load": parts[1], "active": parts[2], "sub": parts[3],
                "description": parts[4] if len(parts) > 4 else "",
            })
    return services


# ──────────────────────────────────────────────────────────────────────────────
# Log management
# ──────────────────────────────────────────────────────────────────────────────

def tail_log(server_id: str, path: str = "", lines: int = 50, unit: str = "") -> str:
    """Returns the last *lines* of a log file or a systemd unit journal."""
    lines = _int_in_range("lines", lines, 1, 5000)
    if unit:
        cmd = f"journalctl -u {_shell_quote(unit)} -n {lines} --no-pager 2>&1"
    elif path:
        cmd = f"tail -n {lines} -- {_shell_quote(path)}"
    else:
        raise ValueError("Provide either 'path' or 'unit'")
    result = execute_command(server_id, cmd)
    return result.stdout if result.ok else f"[error: {(result.stderr or result.stdout).strip()}]"


def grep_logs(
    server_id: str,
    path: str,
    pattern: str,
    case_insensitive: bool = False,
    max_lines: int = 200,
) -> list[str]:
    """Searches for *pattern* in a log file and returns matching lines (up to *max_lines*)."""
    max_lines = _int_in_range("max_lines", max_lines, 1, 2000)
    flags = "-i " if case_insensitive else ""
    cmd = (f"grep {flags}-e {_shell_quote(pattern)} -- {_shell_quote(path)} "
           f"| head -n {max_lines}")
    return execute_command(server_id, cmd).stdout.splitlines()


# ──────────────────────────────────────────────────────────────────────────────
# File search
# ──────────────────────────────────────────────────────────────────────────────

def search_files(
    server_id: str,
    path: str,
    name_pattern: str = "*",
    file_type: str = "any",
    modified_within_days: int = 0,
    max_results: int = 100,
) -> list[str]:
    """Searches for files under *path* using ``find`` (max 500 results)."""
    max_results = max(1, min(int(max_results), 500))
    modified_within_days = int(modified_within_days)
    _no_leading_dash("path", path)
    type_flag = {"file": "-type f", "directory": "-type d"}.get(file_type, "")
    mtime_flag = f"-mtime -{modified_within_days}" if modified_within_days > 0 else ""
    cmd = (
        f"find {_shell_quote(path)} -name {_shell_quote(name_pattern)} "
        f"{type_flag} {mtime_flag} 2>/dev/null | head -n {max_results}"
    )
    result = execute_command(server_id, cmd)
    return [line for line in result.stdout.splitlines() if line.strip()]


def grep_files(
    server_id: str,
    path: str,
    pattern: str,
    file_glob: str = "*",
    case_insensitive: bool = False,
    max_results: int = 100,
) -> list[dict]:
    """Recursively searches for *pattern* inside files under *path*.

    Returns a list of {'file': ..., 'line': ..., 'match': ...} dicts.
    """
    max_results = max(1, min(int(max_results), 500))
    flags = "-rni" if case_insensitive else "-rn"
    cmd = (
        f"grep {flags} -I --include={_shell_quote(file_glob)} "
        f"-e {_shell_quote(pattern)} -- {_shell_quote(path)} 2>/dev/null | head -n {max_results}"
    )
    result = execute_command(server_id, cmd)
    matches = []
    for line in result.stdout.splitlines():
        parts = line.split(":", 2)  # filepath:linenum:content
        if len(parts) == 3:
            matches.append({"file": parts[0], "line": parts[1], "match": parts[2]})
        elif len(parts) == 2:
            matches.append({"file": parts[0], "line": parts[1], "match": ""})
    return matches


# ──────────────────────────────────────────────────────────────────────────────
# Docker
# ──────────────────────────────────────────────────────────────────────────────

def docker_ps(server_id: str, all_containers: bool = False) -> list[dict]:
    """Returns Docker containers (id, name, image, status, ports, created)."""
    flag = "-a " if all_containers else ""
    fmt = "{{.ID}}|{{.Names}}|{{.Image}}|{{.Status}}|{{.Ports}}|{{.CreatedAt}}"
    result = execute_command(server_id, f"docker ps {flag}--format {_shell_quote(fmt)} 2>/dev/null")
    containers = []
    for line in result.stdout.splitlines():
        parts = line.split("|")
        if len(parts) == 6:
            containers.append({
                "id": parts[0], "name": parts[1], "image": parts[2],
                "status": parts[3], "ports": parts[4], "created": parts[5],
            })
    return containers


def _validate_container(container: str) -> str:
    if not _NAME_RE.match(container or ""):
        raise ValueError(f"Invalid container name/id: {container!r}")
    return container


def docker_logs(server_id: str, container: str, lines: int = 50, use_sudo: bool = False) -> str:
    """Returns the last *lines* log lines of a Docker container."""
    lines = _int_in_range("lines", lines, 1, 5000)
    container = _validate_container(container)
    result = execute_command(server_id, f"docker logs --tail {lines} {container} 2>&1", use_sudo=use_sudo)
    return result.stdout


def docker_control(server_id: str, container: str, action: str, use_sudo: bool = False) -> CommandResult:
    """Controls a Docker container: start, stop, restart, pause, unpause, kill, rm."""
    valid_actions = {"start", "stop", "restart", "pause", "unpause", "kill", "rm"}
    if action not in valid_actions:
        raise ValueError(f"Action '{action}' not valid. Use: {sorted(valid_actions)}")
    container = _validate_container(container)
    return execute_command(server_id, f"docker {action} {container}", use_sudo=use_sudo)


# ──────────────────────────────────────────────────────────────────────────────
# Package management
# ──────────────────────────────────────────────────────────────────────────────

_PACKAGE_MANAGERS = ("dnf", "yum", "apt-get", "apk", "zypper", "pacman")


def _detect_package_manager(server_id: str) -> str:
    """Detects the available package manager with a single remote command."""
    loop = " ".join(_PACKAGE_MANAGERS)
    result = execute_command(
        server_id,
        f"for pm in {loop}; do command -v $pm >/dev/null 2>&1 && {{ echo $pm; break; }}; done",
    )
    pm = result.stdout.strip().splitlines()[0] if result.stdout.strip() else ""
    if pm not in _PACKAGE_MANAGERS:
        raise RuntimeError(f"No supported package manager found ({'/'.join(_PACKAGE_MANAGERS)})")
    return pm


def list_packages(server_id: str, pattern: str = "") -> list[dict]:
    """Lists installed packages (name, version), optionally filtered by *pattern*."""
    pm = _detect_package_manager(server_id)
    if pm in ("dnf", "yum"):
        cmd = "rpm -qa --queryformat '%{NAME} %{VERSION}-%{RELEASE}\\n'"
    elif pm == "apt-get":
        cmd = "dpkg-query -W -f='${Package} ${Version}\\n'"
    elif pm == "apk":
        cmd = "apk info -v 2>/dev/null"
    elif pm == "zypper":
        cmd = "rpm -qa --queryformat '%{NAME} %{VERSION}-%{RELEASE}\\n'"
    else:  # pacman
        cmd = "pacman -Q"
    if pattern:
        cmd += f" | grep -i -e {_shell_quote(pattern)}"
    result = execute_command(server_id, cmd)
    packages = []
    for line in result.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if parts:
            packages.append({"name": parts[0], "version": parts[1] if len(parts) > 1 else ""})
    return sorted(packages, key=lambda p: p["name"])


_PKG_COMMANDS: dict[str, dict[str, str]] = {
    # {pkg} is replaced with the (validated) package name
    "dnf":     {"install": "dnf -y install {pkg}", "remove": "dnf -y remove {pkg}",
                "update": "dnf -y upgrade {pkg}", "upgrade": "dnf -y upgrade"},
    "yum":     {"install": "yum -y install {pkg}", "remove": "yum -y remove {pkg}",
                "update": "yum -y update {pkg}", "upgrade": "yum -y update"},
    "apt-get": {"install": "apt-get -y install {pkg}", "remove": "apt-get -y remove {pkg}",
                "update": "apt-get -y install --only-upgrade {pkg}",
                "upgrade": "apt-get update && apt-get -y upgrade"},
    "apk":     {"install": "apk add {pkg}", "remove": "apk del {pkg}",
                "update": "apk add -u {pkg}", "upgrade": "apk update && apk upgrade"},
    "zypper":  {"install": "zypper -n install {pkg}", "remove": "zypper -n remove {pkg}",
                "update": "zypper -n update {pkg}", "upgrade": "zypper -n update"},
    "pacman":  {"install": "pacman -S --noconfirm --needed {pkg}", "remove": "pacman -R --noconfirm {pkg}",
                "update": "pacman -S --noconfirm {pkg}", "upgrade": "pacman -Syu --noconfirm"},
}


def package_control(server_id: str, package: str, action: str, use_sudo: bool = True) -> CommandResult:
    """Installs, removes, or updates a package.

    *action*: 'install', 'remove', 'update' (one package), 'upgrade' (all packages).
    """
    if action not in ("install", "remove", "update", "upgrade"):
        raise ValueError("action must be one of: install, remove, update, upgrade")
    package = (package or "").strip()
    if action != "upgrade":
        if not package:
            raise ValueError(f"package is required for action={action}")
        if not re.match(r"^[A-Za-z0-9_][\w.\-+:]*$", package):
            raise ValueError(f"Invalid package name: {package!r}")
    pm = _detect_package_manager(server_id)
    cmd = _PKG_COMMANDS[pm][action].format(pkg=package)
    if pm == "apt-get":
        cmd = "export DEBIAN_FRONTEND=noninteractive; " + cmd
    return execute_command(server_id, cmd, use_sudo=use_sudo, timeout=1800)


# ──────────────────────────────────────────────────────────────────────────────
# Monitoring
# ──────────────────────────────────────────────────────────────────────────────

def watch_metrics(server_id: str, samples: int = 3, interval: int = 2) -> list[dict]:
    """Collects CPU load, memory, and disk samples at regular intervals."""
    samples = _int_in_range("samples", samples, 1, 10)
    interval = _int_in_range("interval", interval, 1, 30)
    cmd = (
        f"for i in $(seq 1 {samples}); do "
        f"echo ---SAMPLE---; "
        f"date +%s; "
        f"cat /proc/loadavg; "
        f"free -m | awk 'NR==2{{print $2,$3,$4}}'; "
        f"df -h / | awk 'NR==2{{print $2,$3,$4,$5}}'; "
        f"if [ $i -lt {samples} ]; then sleep {interval}; fi; "
        f"done"
    )
    result = execute_command(server_id, cmd, timeout=samples * interval + 15)
    samples_data: list[dict] = []
    cur: dict = {}
    stage = 0
    for line in result.stdout.splitlines():
        line = line.strip()
        if line == "---SAMPLE---":
            if cur:
                samples_data.append(cur)
            cur, stage = {}, 1
            continue
        parts = line.split()
        if stage == 1:
            try:
                cur["timestamp"] = int(line)
            except ValueError:
                pass
            stage = 2
        elif stage == 2:
            if len(parts) >= 3:
                cur["load_1m"], cur["load_5m"], cur["load_15m"] = parts[0], parts[1], parts[2]
            stage = 3
        elif stage == 3:
            if len(parts) >= 3:
                cur["mem_total_mb"], cur["mem_used_mb"], cur["mem_free_mb"] = parts[0], parts[1], parts[2]
            stage = 4
        elif stage == 4:
            if len(parts) >= 4:
                cur["disk_total"], cur["disk_used"], cur["disk_avail"], cur["disk_pct"] = parts[:4]
            stage = 0
    if cur:
        samples_data.append(cur)
    return samples_data


def top_processes(server_id: str, count: int = 10, sort_by: str = "cpu") -> list[dict]:
    """Returns the top-N processes sorted (numerically) by CPU or memory usage."""
    count = _int_in_range("count", count, 1, 100)
    if sort_by not in ("cpu", "mem"):
        raise ValueError("sort_by must be 'cpu' or 'mem'")
    key = "-%cpu" if sort_by == "cpu" else "-%mem"
    cmd = f"ps -eo user,pid,%cpu,%mem,args --no-headers --sort={key} | head -n {count}"
    result = execute_command(server_id, cmd)
    procs = []
    for line in result.stdout.splitlines():
        parts = line.split(None, 4)
        if len(parts) == 5:
            procs.append({
                "user": parts[0], "pid": parts[1],
                "cpu_pct": parts[2], "mem_pct": parts[3], "command": parts[4],
            })
    return procs


# ──────────────────────────────────────────────────────────────────────────────
# Firewall
# ──────────────────────────────────────────────────────────────────────────────

def firewall_rules(server_id: str, use_sudo: bool = True) -> dict:
    """Returns current firewall rules from ufw, firewalld, and iptables (needs root)."""
    sections = _run_sections(server_id, {
        "ufw": "command -v ufw >/dev/null 2>&1 && ufw status verbose",
        "firewalld": "command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --list-all",
        "iptables": "command -v iptables >/dev/null 2>&1 && iptables -L -n -v",
        "nftables": "command -v nft >/dev/null 2>&1 && nft list ruleset",
    }, use_sudo=use_sudo)
    return {k: v for k, v in sections.items() if v}


def firewall_control(
    server_id: str,
    action: str,
    port: int,
    protocol: str = "tcp",
    use_sudo: bool = True,
) -> CommandResult:
    """Opens ('allow') or closes ('deny') a port with the first available
    manager (ufw → firewalld → iptables).

    deny semantics: ufw adds a deny rule; firewalld removes the port from the
    default zone (closed by default); iptables removes any ACCEPT rule for the
    port and inserts a DROP rule. iptables rules are not persisted.
    """
    if action not in ("allow", "deny"):
        raise ValueError("action must be 'allow' or 'deny'")
    if protocol not in ("tcp", "udp"):
        raise ValueError("protocol must be 'tcp' or 'udp'")
    port = _int_in_range("port", port, 1, 65535)
    spec = f"INPUT -p {protocol} --dport {port}"
    if action == "allow":
        ipt = (f"while iptables -D {spec} -j DROP 2>/dev/null; do :; done; "
               f"iptables -C {spec} -j ACCEPT 2>/dev/null || iptables -I {spec} -j ACCEPT")
        fw = f"firewall-cmd --permanent --add-port={port}/{protocol} && firewall-cmd --reload"
    else:
        ipt = (f"while iptables -D {spec} -j ACCEPT 2>/dev/null; do :; done; "
               f"iptables -C {spec} -j DROP 2>/dev/null || iptables -I {spec} -j DROP")
        fw = f"firewall-cmd --permanent --remove-port={port}/{protocol} && firewall-cmd --reload"
    cmd = (
        "if command -v ufw >/dev/null 2>&1; then "
        f"ufw {action} {port}/{protocol}; "
        "elif command -v firewall-cmd >/dev/null 2>&1; then "
        f"{fw}; "
        "else "
        f"{ipt}; "
        "fi"
    )
    return execute_command(server_id, cmd, use_sudo=use_sudo)


# ──────────────────────────────────────────────────────────────────────────────
# Network tools
# ──────────────────────────────────────────────────────────────────────────────

def ping_host(server_id: str, host: str, count: int = 4) -> dict:
    """Runs ping from the remote server to a host."""
    count = _int_in_range("count", count, 1, 20)
    host = _validate_host(host)
    result = execute_command(server_id, f"ping -c {count} -W 3 {host} 2>&1", timeout=count * 5 + 10)
    return {"host": host, "output": result.stdout.strip(), "ok": result.ok}


def traceroute_host(server_id: str, host: str, max_hops: int = 20) -> str:
    """Runs traceroute (or tracepath) from the remote server to a host."""
    host = _validate_host(host)
    max_hops = _int_in_range("max_hops", max_hops, 1, 30)
    cmd = (f"traceroute -m {max_hops} {host} 2>/dev/null || "
           f"tracepath -m {max_hops} {host} 2>/dev/null")
    result = execute_command(server_id, cmd, timeout=max_hops * 5 + 10)
    return result.stdout.strip() or result.stderr.strip()


# ──────────────────────────────────────────────────────────────────────────────
# User management
# ──────────────────────────────────────────────────────────────────────────────

def list_users(server_id: str) -> list[dict]:
    """Returns all local users from /etc/passwd."""
    result = execute_command(server_id, "cat /etc/passwd")
    users = []
    for line in result.stdout.splitlines():
        parts = line.split(":")
        if len(parts) >= 7:
            users.append({
                "username": parts[0], "uid": parts[2], "gid": parts[3],
                "comment": parts[4], "home": parts[5], "shell": parts[6],
            })
    return users


def user_control(
    server_id: str,
    username: str,
    action: str,
    password: str = "",
    shell: str = "",
    use_sudo: bool = True,
) -> CommandResult:
    """Manages a local user account: add, remove, lock, unlock, passwd.

    Passwords are passed to ``chpasswd`` on stdin, never on the command line.
    """
    valid_actions = {"add", "remove", "lock", "unlock", "passwd"}
    if action not in valid_actions:
        raise ValueError(f"action must be one of: {sorted(valid_actions)}")
    if not _NAME_RE.match(username or ""):
        raise ValueError(f"Invalid username: {username!r}")
    if password and ("\n" in password or "\r" in password):
        raise ValueError("password must not contain newlines")
    stdin_data: Optional[bytes] = None
    if action == "add":
        shell_flag = f" -s {_shell_quote(shell)}" if shell else ""
        cmd = f"useradd -m{shell_flag} {username}"
        if password:
            cmd += " && chpasswd"
            stdin_data = f"{username}:{password}\n".encode()
    elif action == "remove":
        cmd = f"userdel -r {username} 2>/dev/null || userdel {username}"
    elif action == "lock":
        cmd = f"usermod -L {username}"
    elif action == "unlock":
        cmd = f"usermod -U {username}"
    else:  # passwd
        if not password:
            raise ValueError("password is required for action=passwd")
        cmd = "chpasswd"
        stdin_data = f"{username}:{password}\n".encode()
    return execute_command(server_id, cmd, use_sudo=use_sudo, stdin_data=stdin_data)


def list_groups(server_id: str) -> list[dict]:
    """Returns all local groups from /etc/group."""
    result = execute_command(server_id, "cat /etc/group")
    groups = []
    for line in result.stdout.splitlines():
        parts = line.split(":")
        if len(parts) >= 4:
            groups.append({
                "group": parts[0], "gid": parts[2],
                "members": [m for m in parts[3].split(",") if m],
            })
    return groups


# ──────────────────────────────────────────────────────────────────────────────
# Disk and storage
# ──────────────────────────────────────────────────────────────────────────────

def disk_usage(server_id: str, path: str = "/") -> dict:
    """Returns df output and top-20 subdirectory sizes for a path."""
    q = _shell_quote(path.rstrip("/") or "/")
    sections = _run_sections(server_id, {
        "df": f"df -h -- {q} 2>/dev/null",
        "du_top": f"du -xsh -- {q}/* 2>/dev/null | sort -rh | head -20",
    })
    return sections


def list_mounts(server_id: str) -> dict:
    """Returns mounted filesystems (lsblk output and /proc/mounts entries)."""
    sections = _run_sections(server_id, {
        "lsblk": "lsblk -o NAME,SIZE,TYPE,MOUNTPOINT,FSTYPE 2>/dev/null",
        "mounts": "cat /proc/mounts 2>/dev/null",
    })
    mounts = []
    for line in sections["mounts"].splitlines():
        parts = line.split()
        if len(parts) >= 4 and not parts[0].startswith("#"):
            mounts.append({"device": parts[0], "mountpoint": parts[1],
                           "fstype": parts[2], "options": parts[3]})
    return {"lsblk": sections["lsblk"], "mounts": mounts}


def mount_control(
    server_id: str,
    action: str,
    device: str = "",
    mountpoint: str = "",
    fstype: str = "",
    options: str = "",
    use_sudo: bool = True,
) -> CommandResult:
    """Mounts or unmounts a filesystem."""
    if action not in ("mount", "umount"):
        raise ValueError("action must be 'mount' or 'umount'")
    if action == "umount":
        target = mountpoint or device
        if not target:
            raise ValueError("Provide mountpoint or device for umount")
        if target.startswith("/"):
            target = _guard_dangerous_path(target)
        cmd = f"umount -- {_shell_quote(target)}"
    else:
        if not device or not mountpoint:
            raise ValueError("device and mountpoint are required for mount")
        _no_leading_dash("device", device)
        mountpoint = _guard_dangerous_path(mountpoint)
        fstype_flag = f" -t {_shell_quote(fstype)}" if fstype else ""
        opts_flag = f" -o {_shell_quote(options)}" if options else ""
        cmd = f"mount{fstype_flag}{opts_flag} -- {_shell_quote(device)} {_shell_quote(mountpoint)}"
    return execute_command(server_id, cmd, use_sudo=use_sudo)


# ──────────────────────────────────────────────────────────────────────────────
# Cron
# ──────────────────────────────────────────────────────────────────────────────

def _cron_user(user: str) -> str:
    if user and not _NAME_RE.match(user):
        raise ValueError(f"Invalid username: {user!r}")
    return f"-u {user} " if user else ""


def _cron_sudo(user: str, use_sudo: Optional[bool]) -> bool:
    # Managing another user's crontab requires root: default to sudo in that case.
    return bool(user) if use_sudo is None else bool(use_sudo)


def list_crontabs(server_id: str, user: str = "", use_sudo: Optional[bool] = None) -> dict:
    """Lists crontab entries for a user and files under /etc/cron.d."""
    uf = _cron_user(user)
    sections = _run_sections(server_id, {
        "user_crontab": f"crontab {uf}-l 2>/dev/null",
        "cron_d": "for f in /etc/cron.d/*; do [ -f \"$f\" ] && echo \"# == $f\" && cat \"$f\"; done 2>/dev/null",
    }, use_sudo=_cron_sudo(user, use_sudo))
    return {
        "user_crontab": sections["user_crontab"] or "(empty)",
        "cron_d": sections["cron_d"] or "(empty)",
    }


def add_cron_job(
    server_id: str,
    schedule: str,
    command: str,
    user: str = "",
    use_sudo: Optional[bool] = None,
) -> CommandResult:
    """Appends a new cron job to a user's crontab.

    *schedule* must have exactly 5 fields (e.g. '0 2 * * *') or be an @-macro
    (@reboot, @daily, ...).
    """
    uf = _cron_user(user)
    fields = schedule.strip().split()
    if not (len(fields) == 5 or (len(fields) == 1 and fields[0].startswith("@"))):
        raise ValueError("schedule must have exactly 5 fields (e.g. '0 2 * * *') or be an @-macro")
    if not command.strip() or "\n" in command or "\r" in command:
        raise ValueError("command must be a single non-empty line")
    entry = f"{' '.join(fields)} {command.strip()}"
    cmd = f"(crontab {uf}-l 2>/dev/null; echo {_shell_quote(entry)}) | crontab {uf}-"
    return execute_command(server_id, cmd, use_sudo=_cron_sudo(user, use_sudo))


def remove_cron_job(
    server_id: str,
    pattern: str,
    user: str = "",
    use_sudo: Optional[bool] = None,
) -> CommandResult:
    """Removes all crontab lines containing *pattern* (literal substring)."""
    uf = _cron_user(user)
    if not pattern or not pattern.strip():
        raise ValueError("pattern must not be empty (it would remove every cron job)")
    q = _shell_quote(pattern)
    cmd = (
        f"cur=$(crontab {uf}-l 2>/dev/null) || {{ echo 'no crontab'; exit 0; }}; "
        f"n=$(printf '%s\\n' \"$cur\" | grep -cF -e {q}); "
        f"[ \"$n\" -eq 0 ] && {{ echo 'removed 0 lines'; exit 0; }}; "
        f"printf '%s\\n' \"$cur\" | grep -vF -e {q} | crontab {uf}- && echo \"removed $n lines\""
    )
    return execute_command(server_id, cmd, use_sudo=_cron_sudo(user, use_sudo))


# ──────────────────────────────────────────────────────────────────────────────
# SSL / TLS
# ──────────────────────────────────────────────────────────────────────────────

def check_cert(server_id: str, target: str, port: int = 443) -> dict:
    """Checks TLS certificate details.

    *target* is a hostname (connects via openssl s_client) or an absolute path
    to a PEM file.
    """
    port = _int_in_range("port", port, 1, 65535)
    if target.startswith("/"):
        cmd = (f"openssl x509 -in {_shell_quote(target)} -noout "
               f"-subject -issuer -dates -fingerprint 2>&1")
    else:
        target = _validate_host(target)
        cmd = (f"echo | openssl s_client -connect {target}:{port} "
               f"-servername {target} 2>/dev/null "
               f"| openssl x509 -noout -subject -issuer -dates -fingerprint 2>&1")
    result = execute_command(server_id, cmd, timeout=20)
    info: dict = {"target": target, "port": port, "raw": result.stdout.strip()}
    for line in result.stdout.splitlines():
        ll = line.lower()
        if ll.startswith("subject"):
            info.setdefault("subject", line.strip())
        elif ll.startswith("issuer"):
            info.setdefault("issuer", line.strip())
        elif ll.startswith("notbefore"):
            info["not_before"] = line.strip()
        elif ll.startswith("notafter"):
            info["not_after"] = line.strip()
        elif "fingerprint" in ll:
            info["fingerprint"] = line.strip()
    return info


# ──────────────────────────────────────────────────────────────────────────────
# Git
# ──────────────────────────────────────────────────────────────────────────────

def git_status(server_id: str, repo_path: str) -> dict:
    """Returns branch, status, remotes, and ahead/behind counts for a repo."""
    g = f"git -C {_shell_quote(repo_path)}"
    return _run_sections(server_id, {
        "branch": f"{g} branch --show-current",
        "status": f"{g} status --short",
        "remote": f"{g} remote -v",
        "ahead_behind": f"{g} rev-list --count --left-right @{{upstream}}...HEAD 2>/dev/null || echo 'no upstream'",
    })


def git_pull(server_id: str, repo_path: str, remote: str = "origin", branch: str = "") -> CommandResult:
    """Runs git pull on a remote repository."""
    _no_leading_dash("remote", remote)
    if branch:
        _no_leading_dash("branch", branch)
    branch_arg = f" {_shell_quote(branch)}" if branch else ""
    cmd = f"git -C {_shell_quote(repo_path)} pull {_shell_quote(remote)}{branch_arg} 2>&1"
    return execute_command(server_id, cmd, timeout=120)


def git_log(server_id: str, repo_path: str, count: int = 10) -> list[dict]:
    """Returns the last *count* commits of a remote repository."""
    count = _int_in_range("count", count, 1, 100)
    fmt = "%H|%an|%ae|%ai|%s"
    cmd = f"git -C {_shell_quote(repo_path)} log -n {count} --pretty=format:{_shell_quote(fmt)} 2>&1"
    result = execute_command(server_id, cmd)
    commits = []
    for line in result.stdout.splitlines():
        parts = line.split("|", 4)
        if len(parts) == 5:
            commits.append({"hash": parts[0], "author": parts[1], "email": parts[2],
                            "date": parts[3], "message": parts[4]})
    return commits


# ──────────────────────────────────────────────────────────────────────────────
# Web servers
# ──────────────────────────────────────────────────────────────────────────────

_WEB_ACTIONS = {"status", "reload", "restart", "stop", "start", "test", "list-vhosts"}


def nginx_control(server_id: str, action: str, use_sudo: bool = True) -> dict:
    """Controls Nginx or inspects its configuration."""
    if action not in _WEB_ACTIONS:
        raise ValueError(f"action must be one of: {sorted(_WEB_ACTIONS)}")
    if action == "test":
        r = execute_command(server_id, "nginx -t 2>&1", use_sudo=use_sudo)
        return {"action": action, "output": r.stdout.strip() or r.stderr.strip(), "ok": r.ok}
    if action == "list-vhosts":
        r = execute_command(
            server_id,
            "ls /etc/nginx/sites-enabled/ 2>/dev/null; "
            "ls /etc/nginx/conf.d/ 2>/dev/null; "
            "grep -r 'server_name' /etc/nginx/ 2>/dev/null | grep -v '#'",
        )
        return {"action": action, "output": r.stdout.strip()}
    if action == "status":
        r = execute_command(server_id, "systemctl status --no-pager nginx 2>&1 || service nginx status 2>&1")
        return {"action": action, "output": r.stdout.strip(), "ok": r.ok}
    r = execute_command(
        server_id,
        f"systemctl {action} nginx 2>&1 || service nginx {action} 2>&1",
        use_sudo=use_sudo,
    )
    return {"action": action, "output": r.stdout.strip() or r.stderr.strip(), "ok": r.ok}


def apache_control(server_id: str, action: str, use_sudo: bool = True) -> dict:
    """Controls Apache (httpd/apache2) or inspects its configuration."""
    if action not in _WEB_ACTIONS:
        raise ValueError(f"action must be one of: {sorted(_WEB_ACTIONS)}")
    svc = "$(command -v apache2 >/dev/null 2>&1 && echo apache2 || echo httpd)"
    if action == "test":
        r = execute_command(server_id, "apache2ctl -t 2>&1 || apachectl -t 2>&1 || httpd -t 2>&1",
                            use_sudo=use_sudo)
        return {"action": action, "output": r.stdout.strip() or r.stderr.strip(), "ok": r.ok}
    if action == "list-vhosts":
        r = execute_command(server_id, "apache2ctl -S 2>&1 || apachectl -S 2>&1 || httpd -S 2>&1")
        return {"action": action, "output": r.stdout.strip() or r.stderr.strip()}
    if action == "status":
        r = execute_command(server_id, f"systemctl status --no-pager {svc} 2>&1 || service {svc} status 2>&1")
        return {"action": action, "output": r.stdout.strip(), "ok": r.ok}
    r = execute_command(server_id, f"systemctl {action} {svc} 2>&1 || service {svc} {action} 2>&1",
                        use_sudo=use_sudo)
    return {"action": action, "output": r.stdout.strip() or r.stderr.strip(), "ok": r.ok}


# ──────────────────────────────────────────────────────────────────────────────
# Multi-server
# ──────────────────────────────────────────────────────────────────────────────

def broadcast_command(
    server_ids: list[str],
    command: str,
    use_sudo: bool = False,
    timeout: int = 60,
) -> list[dict]:
    """Runs the same shell command on multiple servers in parallel
    (at most BROADCAST_MAX_WORKERS at a time). Duplicate IDs are ignored."""
    ids = list(dict.fromkeys(str(s) for s in server_ids))
    if not ids:
        raise ValueError("server_ids must not be empty")

    def _one(sid: str) -> dict:
        try:
            r = execute_command(sid, command, use_sudo=use_sudo, timeout=timeout)
            return {"server_id": sid, **r.as_dict()}
        except Exception as exc:  # noqa: BLE001
            return {"server_id": sid, "error": f"{type(exc).__name__}: {exc}", "ok": False}

    workers = max(1, min(len(ids), BROADCAST_MAX_WORKERS))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(_one, ids))


# ──────────────────────────────────────────────────────────────────────────────
# Server registry (public)
# ──────────────────────────────────────────────────────────────────────────────

def list_servers(tag: Optional[str] = None) -> list[dict]:
    """Returns the list of configured servers without credentials.
    If *tag* is given, only servers having that tag (case-insensitive) are returned."""
    wanted = tag.strip().lower() if tag else None
    return [
        {
            "id": cfg.id,
            "label": cfg.label,
            "host": cfg.host,
            "port": cfg.port,
            "user": cfg.user,
            "auth": "key" if cfg.key_path else "password",
            "is_root": cfg.is_root,
            "vmid": cfg.vmid,
            "tags": cfg.tag_list,
        }
        for cfg in SERVERS.values()
        if not wanted or wanted in (t.lower() for t in cfg.tag_list)
    ]
