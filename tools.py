"""Single source of truth for the tools exposed by the MCP server (server.py)
and the interactive agent (agent.py).

Each ToolSpec carries its JSON schema, a handler that calls ssh_manager, and
a `mutating` flag/predicate used by the agent to ask for confirmation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Union

import paramiko

import ssh_manager as ssh


class ToolInputError(ValueError):
    """Invalid or missing tool arguments."""


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    properties: dict
    required: list[str]
    handler: Callable[[dict], Any]
    # True / False, or a predicate on the (normalized) arguments
    mutating: Union[bool, Callable[[dict], bool]] = False
    schema: dict = field(init=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "schema", {
            "type": "object",
            "properties": self.properties,
            "required": list(self.required),
        })

    def is_mutating(self, args: dict) -> bool:
        return self.mutating(args) if callable(self.mutating) else bool(self.mutating)


# ──────────────────────────────────────────────────────────────────────────────
# Schema helpers
# ──────────────────────────────────────────────────────────────────────────────

SID = {"type": "string", "description": "Server ID from list_servers."}


def _s(desc: str = "", **extra) -> dict:
    d = {"type": "string", **extra}
    if desc:
        d["description"] = desc
    return d


def _i(desc: str = "", **extra) -> dict:
    d = {"type": "integer", **extra}
    if desc:
        d["description"] = desc
    return d


def _b(default: bool, desc: str = "") -> dict:
    d = {"type": "boolean", "default": default}
    if desc:
        d["description"] = desc
    return d


def _enum(values: list[str], default: str | None = None, desc: str = "") -> dict:
    d: dict = {"type": "string", "enum": values}
    if default is not None:
        d["default"] = default
    if desc:
        d["description"] = desc
    return d


def _action_not_in(*readonly: str) -> Callable[[dict], bool]:
    return lambda a: a.get("action") not in readonly


def _res(r: ssh.CommandResult) -> dict:
    return r.as_dict()


# ──────────────────────────────────────────────────────────────────────────────
# Registry
# ──────────────────────────────────────────────────────────────────────────────

TOOLS: list[ToolSpec] = [
    # ── Core ──────────────────────────────────────────────────────────────────
    ToolSpec(
        "list_servers",
        "List all configured SSH servers (id, label, host, port, user, auth type, "
        "vmid, tags). Optionally filter by tag. No credentials are returned.",
        {"tag": _s("Only return servers having this tag (case-insensitive).")},
        [],
        lambda a: ssh.list_servers(a.get("tag"))
        or "No servers found (check .env or the tag filter).",
    ),
    ToolSpec(
        "execute_command",
        "Execute a shell command on a remote server via SSH. Set use_sudo=true to "
        "run with sudo (ignored for root users). Returns stdout, stderr, exit_code.",
        {"server_id": SID,
         "command": _s("Shell command to execute."),
         "use_sudo": _b(False),
         "timeout": _i("Hard timeout in seconds.", default=60)},
        ["server_id", "command"],
        lambda a: _res(ssh.execute_command(a["server_id"], a["command"], a["use_sudo"], a["timeout"])),
        mutating=True,
    ),

    # ── File operations ───────────────────────────────────────────────────────
    ToolSpec(
        "read_file",
        "Read a remote text file via SFTP (truncated after max_bytes; binary files are not decoded).",
        {"server_id": SID,
         "path": _s("Absolute remote path."),
         "max_bytes": _i("Maximum bytes to read.", default=ssh.READ_FILE_MAX_BYTES)},
        ["server_id", "path"],
        lambda a: ssh.read_file(a["server_id"], a["path"], a["max_bytes"]),
    ),
    ToolSpec(
        "write_file",
        "Write (overwrite) a remote file via SFTP. Creates the file if it does not exist.",
        {"server_id": SID, "path": _s(), "content": _s()},
        ["server_id", "path", "content"],
        lambda a: (ssh.write_file(a["server_id"], a["path"], a["content"])
                   or {"ok": True, "path": a["path"]}),
        mutating=True,
    ),
    ToolSpec(
        "get_file_stat",
        "Return detailed metadata for a remote path: size, permissions, owner UID/GID, timestamps.",
        {"server_id": SID, "path": _s()},
        ["server_id", "path"],
        lambda a: ssh.get_file_stat(a["server_id"], a["path"]),
    ),
    ToolSpec(
        "delete_path",
        "Delete a file or directory on the remote server (absolute path). Set "
        "recursive=true to remove a non-empty directory. Protected system paths "
        "are refused, and so are top-level directories when recursive.",
        {"server_id": SID,
         "path": _s("Absolute path to delete."),
         "recursive": _b(False),
         "use_sudo": _b(False)},
        ["server_id", "path"],
        lambda a: _res(ssh.delete_path(a["server_id"], a["path"], a["recursive"], a["use_sudo"])),
        mutating=True,
    ),
    ToolSpec(
        "create_directory",
        "Create a directory (and all parent directories) on the remote server.",
        {"server_id": SID, "path": _s(), "use_sudo": _b(False)},
        ["server_id", "path"],
        lambda a: _res(ssh.create_directory(a["server_id"], a["path"], a["use_sudo"])),
        mutating=True,
    ),
    ToolSpec(
        "upload_file",
        "Upload a local file to the remote server via SFTP. 'local_path' is "
        "resolved on the machine running this MCP server.",
        {"server_id": SID,
         "local_path": _s("Absolute local path."),
         "remote_path": _s("Absolute remote destination path.")},
        ["server_id", "local_path", "remote_path"],
        lambda a: ssh.upload_file(a["server_id"], a["local_path"], a["remote_path"]),
        mutating=True,
    ),
    ToolSpec(
        "download_file",
        "Download a remote file to the local filesystem via SFTP. If 'local_path' "
        "is a directory the original filename is preserved.",
        {"server_id": SID,
         "remote_path": _s(),
         "local_path": _s("Absolute local destination path or directory.")},
        ["server_id", "remote_path", "local_path"],
        lambda a: ssh.download_file(a["server_id"], a["remote_path"], a["local_path"]),
        mutating=True,
    ),
    ToolSpec(
        "list_directory",
        "List entries in a remote directory via SFTP. Returns name, type, size, permissions.",
        {"server_id": SID, "path": _s(default="/")},
        ["server_id"],
        lambda a: ssh.list_directory(a["server_id"], a["path"]),
    ),

    # ── File search ───────────────────────────────────────────────────────────
    ToolSpec(
        "search_files",
        "Search for files under a remote path using 'find'. Supports glob "
        "patterns, type filter, and modification date filter.",
        {"server_id": SID,
         "path": _s("Base directory to search in."),
         "name_pattern": _s("Shell glob (e.g. '*.log').", default="*"),
         "file_type": _enum(["file", "directory", "any"], "any"),
         "modified_within_days": _i("If > 0, only files modified in the last N days.", default=0),
         "max_results": _i("Maximum results (capped at 500).", default=100)},
        ["server_id", "path"],
        lambda a: ssh.search_files(a["server_id"], a["path"], a["name_pattern"], a["file_type"],
                                   a["modified_within_days"], a["max_results"]),
    ),
    ToolSpec(
        "grep_files",
        "Recursively search for a text pattern inside files under a remote directory.",
        {"server_id": SID,
         "path": _s(),
         "pattern": _s("Regex (basic grep syntax) or literal string to search."),
         "file_glob": _s("File name filter (e.g. '*.conf').", default="*"),
         "case_insensitive": _b(False),
         "max_results": _i(default=100)},
        ["server_id", "path", "pattern"],
        lambda a: ssh.grep_files(a["server_id"], a["path"], a["pattern"], a["file_glob"],
                                 a["case_insensitive"], a["max_results"]),
    ),

    # ── System information ────────────────────────────────────────────────────
    ToolSpec(
        "get_system_info",
        "Collect system information: hostname, uname, uptime, CPU cores, memory, disk usage, OS release.",
        {"server_id": SID}, ["server_id"],
        lambda a: ssh.get_system_info(a["server_id"]),
    ),
    ToolSpec(
        "get_network_info",
        "Return network configuration: IP addresses, listening ports (ss -tlnp), "
        "routing table, DNS resolvers.",
        {"server_id": SID}, ["server_id"],
        lambda a: ssh.get_network_info(a["server_id"]),
    ),
    ToolSpec(
        "check_port",
        "Check whether a TCP port is reachable from the remote server (uses nc or bash /dev/tcp).",
        {"server_id": SID,
         "host": _s("Target hostname or IP. Use 'localhost' for local services."),
         "port": _i(minimum=1, maximum=65535),
         "timeout": _i(default=5, minimum=1, maximum=60)},
        ["server_id", "host", "port"],
        lambda a: ssh.check_port(a["server_id"], a["host"], a["port"], a["timeout"]),
    ),

    # ── Process management ────────────────────────────────────────────────────
    ToolSpec(
        "list_processes",
        "List running processes, optionally filtered by a case-insensitive "
        "substring of the command line.",
        {"server_id": SID, "pattern": _s("Optional substring filter.", default="")},
        ["server_id"],
        lambda a: ssh.list_processes(a["server_id"], a["pattern"]),
    ),
    ToolSpec(
        "kill_process",
        "Send a signal to a process. If 'target' is a number it is treated as a "
        "PID; otherwise pkill -f is used. Signals: TERM (default), KILL, HUP, INT, "
        "USR1, USR2, STOP, CONT.",
        {"server_id": SID,
         "target": _s("PID (number) or process name pattern."),
         "signal": _enum(["TERM", "KILL", "HUP", "INT", "USR1", "USR2", "STOP", "CONT"], "TERM"),
         "use_sudo": _b(False)},
        ["server_id", "target"],
        lambda a: _res(ssh.kill_process(a["server_id"], a["target"], a["signal"], a["use_sudo"])),
        mutating=True,
    ),

    # ── Service management ────────────────────────────────────────────────────
    ToolSpec(
        "service_control",
        "Control a systemd service. Actions: start, stop, restart, reload, enable, "
        "disable, status, is-active, is-enabled, mask, unmask.",
        {"server_id": SID,
         "service": _s("Service name (e.g. 'nginx', 'postgresql')."),
         "action": _enum(["start", "stop", "restart", "reload", "enable", "disable",
                          "status", "is-active", "is-enabled", "mask", "unmask"]),
         "use_sudo": _b(True)},
        ["server_id", "service", "action"],
        lambda a: _res(ssh.service_control(a["server_id"], a["service"], a["action"], a["use_sudo"])),
        mutating=_action_not_in("status", "is-active", "is-enabled"),
    ),
    ToolSpec(
        "list_services",
        "List systemd services filtered by state.",
        {"server_id": SID, "state": _enum(["all", "running", "failed", "inactive"], "all")},
        ["server_id"],
        lambda a: ssh.list_services(a["server_id"], a["state"]),
    ),

    # ── Log management ────────────────────────────────────────────────────────
    ToolSpec(
        "tail_log",
        "Read the last N lines of a log file or a systemd journal. Provide 'path' "
        "for a file or 'unit' for a systemd service (e.g. 'nginx').",
        {"server_id": SID,
         "path": _s("Absolute path to a log file.", default=""),
         "unit": _s("Systemd service name for journalctl.", default=""),
         "lines": _i(default=50, minimum=1, maximum=5000)},
        ["server_id"],
        lambda a: ssh.tail_log(a["server_id"], a["path"], a["lines"], a["unit"]),
    ),
    ToolSpec(
        "grep_logs",
        "Search for a pattern inside a remote log file. Returns matching lines.",
        {"server_id": SID,
         "path": _s(),
         "pattern": _s(),
         "case_insensitive": _b(False),
         "max_lines": _i(default=200, minimum=1, maximum=2000)},
        ["server_id", "path", "pattern"],
        lambda a: ssh.grep_logs(a["server_id"], a["path"], a["pattern"],
                                a["case_insensitive"], a["max_lines"]),
    ),

    # ── Docker ────────────────────────────────────────────────────────────────
    ToolSpec(
        "docker_ps",
        "List Docker containers. Set all_containers=true to include stopped containers.",
        {"server_id": SID, "all_containers": _b(False)},
        ["server_id"],
        lambda a: ssh.docker_ps(a["server_id"], a["all_containers"]),
    ),
    ToolSpec(
        "docker_logs",
        "Return the last N log lines of a Docker container.",
        {"server_id": SID,
         "container": _s("Container name or ID."),
         "lines": _i(default=50, minimum=1, maximum=5000),
         "use_sudo": _b(False)},
        ["server_id", "container"],
        lambda a: ssh.docker_logs(a["server_id"], a["container"], a["lines"], a["use_sudo"]),
    ),
    ToolSpec(
        "docker_control",
        "Control a Docker container. Actions: start, stop, restart, pause, unpause, kill, rm.",
        {"server_id": SID,
         "container": _s(),
         "action": _enum(["start", "stop", "restart", "pause", "unpause", "kill", "rm"]),
         "use_sudo": _b(False)},
        ["server_id", "container", "action"],
        lambda a: _res(ssh.docker_control(a["server_id"], a["container"], a["action"], a["use_sudo"])),
        mutating=True,
    ),

    # ── Package management ────────────────────────────────────────────────────
    ToolSpec(
        "list_packages",
        "List installed packages. Auto-detects the package manager "
        "(dnf/yum/apt/apk/zypper/pacman). Optional pattern filter.",
        {"server_id": SID, "pattern": _s(default="")},
        ["server_id"],
        lambda a: ssh.list_packages(a["server_id"], a["pattern"]),
    ),
    ToolSpec(
        "package_control",
        "Install, remove, or update a package. Actions: install, remove, update "
        "(specific package), upgrade (all packages). Auto-detects the package manager.",
        {"server_id": SID,
         "package": _s("Package name. Required except for action=upgrade.", default=""),
         "action": _enum(["install", "remove", "update", "upgrade"]),
         "use_sudo": _b(True)},
        ["server_id", "action"],
        lambda a: _res(ssh.package_control(a["server_id"], a["package"], a["action"], a["use_sudo"])),
        mutating=True,
    ),

    # ── Monitoring ────────────────────────────────────────────────────────────
    ToolSpec(
        "watch_metrics",
        "Collect CPU load, memory, and disk samples at regular intervals. "
        "Returns a list of time-stamped data points.",
        {"server_id": SID,
         "samples": _i("Number of samples to collect (1-10).", default=3, minimum=1, maximum=10),
         "interval": _i("Seconds between samples (1-30).", default=2, minimum=1, maximum=30)},
        ["server_id"],
        lambda a: ssh.watch_metrics(a["server_id"], a["samples"], a["interval"]),
    ),
    ToolSpec(
        "top_processes",
        "Return the top-N processes sorted by CPU or memory usage.",
        {"server_id": SID,
         "count": _i(default=10, minimum=1, maximum=100),
         "sort_by": _enum(["cpu", "mem"], "cpu")},
        ["server_id"],
        lambda a: ssh.top_processes(a["server_id"], a["count"], a["sort_by"]),
    ),

    # ── Firewall ──────────────────────────────────────────────────────────────
    ToolSpec(
        "firewall_rules",
        "Return current firewall rules from ufw, firewalld, iptables and nftables "
        "(whichever is available). Needs root: sudo is used by default.",
        {"server_id": SID, "use_sudo": _b(True)},
        ["server_id"],
        lambda a: ssh.firewall_rules(a["server_id"], a["use_sudo"]),
    ),
    ToolSpec(
        "firewall_control",
        "Open ('allow') or close ('deny') a TCP/UDP port using the available "
        "firewall manager (ufw / firewall-cmd / iptables).",
        {"server_id": SID,
         "action": _enum(["allow", "deny"]),
         "port": _i(minimum=1, maximum=65535),
         "protocol": _enum(["tcp", "udp"], "tcp"),
         "use_sudo": _b(True)},
        ["server_id", "action", "port"],
        lambda a: _res(ssh.firewall_control(a["server_id"], a["action"], a["port"],
                                            a["protocol"], a["use_sudo"])),
        mutating=True,
    ),

    # ── Network tools ─────────────────────────────────────────────────────────
    ToolSpec(
        "ping_host",
        "Ping a host from the remote server.",
        {"server_id": SID, "host": _s(), "count": _i(default=4, minimum=1, maximum=20)},
        ["server_id", "host"],
        lambda a: ssh.ping_host(a["server_id"], a["host"], a["count"]),
    ),
    ToolSpec(
        "traceroute_host",
        "Run traceroute (or tracepath) from the remote server to a host.",
        {"server_id": SID, "host": _s(), "max_hops": _i(default=20, minimum=1, maximum=30)},
        ["server_id", "host"],
        lambda a: ssh.traceroute_host(a["server_id"], a["host"], a["max_hops"]),
    ),

    # ── User management ───────────────────────────────────────────────────────
    ToolSpec(
        "list_users",
        "Return all local users from /etc/passwd.",
        {"server_id": SID}, ["server_id"],
        lambda a: ssh.list_users(a["server_id"]),
    ),
    ToolSpec(
        "user_control",
        "Manage a local user account. Actions: add, remove, lock, unlock, passwd.",
        {"server_id": SID,
         "username": _s(),
         "action": _enum(["add", "remove", "lock", "unlock", "passwd"]),
         "password": _s("Optional for action=add, required for action=passwd.", default=""),
         "shell": _s("Login shell for action=add.", default=""),
         "use_sudo": _b(True)},
        ["server_id", "username", "action"],
        lambda a: _res(ssh.user_control(a["server_id"], a["username"], a["action"],
                                        a["password"], a["shell"], a["use_sudo"])),
        mutating=True,
    ),
    ToolSpec(
        "list_groups",
        "Return all local groups and their members from /etc/group.",
        {"server_id": SID}, ["server_id"],
        lambda a: ssh.list_groups(a["server_id"]),
    ),

    # ── Disk and storage ──────────────────────────────────────────────────────
    ToolSpec(
        "disk_usage",
        "Return disk usage for a path: df output and top-20 subdirectory sizes (du -sh).",
        {"server_id": SID, "path": _s(default="/")},
        ["server_id"],
        lambda a: ssh.disk_usage(a["server_id"], a["path"]),
    ),
    ToolSpec(
        "list_mounts",
        "Return mounted filesystems: lsblk output and /proc/mounts entries.",
        {"server_id": SID}, ["server_id"],
        lambda a: ssh.list_mounts(a["server_id"]),
    ),
    ToolSpec(
        "mount_control",
        "Mount or unmount a filesystem.",
        {"server_id": SID,
         "action": _enum(["mount", "umount"]),
         "device": _s("Block device or remote share (required for mount).", default=""),
         "mountpoint": _s("Mount point path.", default=""),
         "fstype": _s(default=""),
         "options": _s(default=""),
         "use_sudo": _b(True)},
        ["server_id", "action"],
        lambda a: _res(ssh.mount_control(a["server_id"], a["action"], a["device"], a["mountpoint"],
                                         a["fstype"], a["options"], a["use_sudo"])),
        mutating=True,
    ),

    # ── Cron ──────────────────────────────────────────────────────────────────
    ToolSpec(
        "list_crontabs",
        "List crontab entries for a user (or the SSH user) and files under /etc/cron.d.",
        {"server_id": SID,
         "user": _s(default=""),
         "use_sudo": {"type": "boolean",
                      "description": "Default: true when 'user' is given (needs root)."}},
        ["server_id"],
        lambda a: ssh.list_crontabs(a["server_id"], a["user"], a.get("use_sudo")),
    ),
    ToolSpec(
        "add_cron_job",
        "Append a new cron job to a user's crontab. schedule must have exactly 5 "
        "fields (e.g. '0 2 * * *') or be an @-macro (@daily, @reboot, ...).",
        {"server_id": SID,
         "schedule": _s("5-field cron schedule (e.g. '*/5 * * * *')."),
         "command": _s("Single-line command."),
         "user": _s(default=""),
         "use_sudo": {"type": "boolean",
                      "description": "Default: true when 'user' is given (needs root)."}},
        ["server_id", "schedule", "command"],
        lambda a: _res(ssh.add_cron_job(a["server_id"], a["schedule"], a["command"],
                                        a["user"], a.get("use_sudo"))),
        mutating=True,
    ),
    ToolSpec(
        "remove_cron_job",
        "Remove all crontab lines containing a literal substring from a user's crontab.",
        {"server_id": SID,
         "pattern": _s("Literal substring to match (must not be empty)."),
         "user": _s(default=""),
         "use_sudo": {"type": "boolean",
                      "description": "Default: true when 'user' is given (needs root)."}},
        ["server_id", "pattern"],
        lambda a: _res(ssh.remove_cron_job(a["server_id"], a["pattern"], a["user"], a.get("use_sudo"))),
        mutating=True,
    ),

    # ── SSL / TLS ─────────────────────────────────────────────────────────────
    ToolSpec(
        "check_cert",
        "Check TLS certificate details (subject, issuer, expiry, fingerprint). "
        "target is a hostname or an absolute path to a PEM file.",
        {"server_id": SID,
         "target": _s("Hostname (e.g. 'example.com') or PEM file path."),
         "port": _i("TCP port (used only for hostname targets).", default=443, minimum=1, maximum=65535)},
        ["server_id", "target"],
        lambda a: ssh.check_cert(a["server_id"], a["target"], a["port"]),
    ),

    # ── Git ───────────────────────────────────────────────────────────────────
    ToolSpec(
        "git_status",
        "Return branch, short status, remotes, and ahead/behind counts for a remote git repository.",
        {"server_id": SID, "repo_path": _s("Absolute path to the git repository on the server.")},
        ["server_id", "repo_path"],
        lambda a: ssh.git_status(a["server_id"], a["repo_path"]),
    ),
    ToolSpec(
        "git_pull",
        "Run git pull on a remote repository.",
        {"server_id": SID, "repo_path": _s(),
         "remote": _s(default="origin"), "branch": _s(default="")},
        ["server_id", "repo_path"],
        lambda a: _res(ssh.git_pull(a["server_id"], a["repo_path"], a["remote"], a["branch"])),
        mutating=True,
    ),
    ToolSpec(
        "git_log",
        "Return the last N commits of a remote git repository.",
        {"server_id": SID, "repo_path": _s(), "count": _i(default=10, minimum=1, maximum=100)},
        ["server_id", "repo_path"],
        lambda a: ssh.git_log(a["server_id"], a["repo_path"], a["count"]),
    ),

    # ── Web servers ───────────────────────────────────────────────────────────
    ToolSpec(
        "nginx_control",
        "Control Nginx or inspect its configuration. Actions: status, reload, "
        "restart, stop, start, test, list-vhosts.",
        {"server_id": SID,
         "action": _enum(["status", "reload", "restart", "stop", "start", "test", "list-vhosts"]),
         "use_sudo": _b(True)},
        ["server_id", "action"],
        lambda a: ssh.nginx_control(a["server_id"], a["action"], a["use_sudo"]),
        mutating=_action_not_in("status", "test", "list-vhosts"),
    ),
    ToolSpec(
        "apache_control",
        "Control Apache (httpd/apache2) or inspect its configuration. Actions: "
        "status, reload, restart, stop, start, test, list-vhosts.",
        {"server_id": SID,
         "action": _enum(["status", "reload", "restart", "stop", "start", "test", "list-vhosts"]),
         "use_sudo": _b(True)},
        ["server_id", "action"],
        lambda a: ssh.apache_control(a["server_id"], a["action"], a["use_sudo"]),
        mutating=_action_not_in("status", "test", "list-vhosts"),
    ),

    # ── Multi-server ──────────────────────────────────────────────────────────
    ToolSpec(
        "broadcast_command",
        "Run the same shell command on multiple servers in parallel and return aggregated results.",
        {"server_ids": {"type": "array", "items": {"type": "string"},
                        "description": "List of server IDs to target."},
         "command": _s(),
         "use_sudo": _b(False),
         "timeout": _i(default=60)},
        ["server_ids", "command"],
        lambda a: ssh.broadcast_command(a["server_ids"], a["command"], a["use_sudo"], a["timeout"]),
        mutating=True,
    ),
]

TOOLS_BY_NAME: dict[str, ToolSpec] = {t.name: t for t in TOOLS}
assert len(TOOLS_BY_NAME) == len(TOOLS), "duplicate tool names"


# ──────────────────────────────────────────────────────────────────────────────
# Argument normalization & execution
# ──────────────────────────────────────────────────────────────────────────────

def _coerce(name: str, value: Any, prop: dict) -> Any:
    """Best-effort coercion of LLM-provided values to the schema type."""
    typ = prop.get("type")
    try:
        if typ == "integer" and not isinstance(value, bool):
            return int(value)
        if typ == "boolean" and isinstance(value, str):
            low = value.strip().lower()
            if low in ("true", "1", "yes", "y"):
                return True
            if low in ("false", "0", "no", "n", ""):
                return False
            raise ValueError
        if typ == "string" and isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
        if typ == "array" and isinstance(value, str):
            return [v.strip() for v in value.split(",") if v.strip()]
    except (TypeError, ValueError):
        raise ToolInputError(f"Argument '{name}' must be of type {typ}") from None
    if "enum" in prop and value not in prop["enum"]:
        raise ToolInputError(f"Argument '{name}' must be one of {prop['enum']}")
    return value


def normalize_args(spec: ToolSpec, args: dict | None) -> dict:
    """Validates required args, fills schema defaults, coerces types.
    Unknown arguments are dropped."""
    args = dict(args or {})
    missing = [r for r in spec.required if args.get(r) in (None, "")]
    if missing:
        raise ToolInputError(f"Missing required argument(s): {', '.join(missing)}")
    out: dict = {}
    for name, prop in spec.properties.items():
        if name in args and args[name] is not None:
            out[name] = _coerce(name, args[name], prop)
        elif "default" in prop:
            out[name] = prop["default"]
    return out


def call_tool(name: str, args: dict | None) -> Any:
    """Runs a tool synchronously and returns JSON-serializable data.
    Raises ToolInputError for unknown tools / bad arguments; any other
    exception comes from the tool itself (see format_error)."""
    spec = TOOLS_BY_NAME.get(name)
    if spec is None:
        raise ToolInputError(f"Unknown tool: '{name}'")
    return spec.handler(normalize_args(spec, args))


def format_error(exc: BaseException) -> str:
    """Human/LLM-friendly error message for a tool failure."""
    if isinstance(exc, (ToolInputError, ssh.ServerNotFoundError, PermissionError)):
        return str(exc)
    if isinstance(exc, ValueError):
        return f"Invalid argument: {exc}"
    if isinstance(exc, paramiko.AuthenticationException):
        return f"SSH authentication failed: {exc}"
    if isinstance(exc, paramiko.SSHException):
        return f"SSH error: {exc}"
    if isinstance(exc, FileNotFoundError):
        return f"File not found: {exc.filename or exc}"
    if isinstance(exc, TimeoutError):
        return f"Connection timed out: {exc}"
    if isinstance(exc, OSError):
        return f"I/O or network error: {exc}"
    if isinstance(exc, RuntimeError):
        return str(exc)
    return f"{type(exc).__name__}: {exc}"


def to_openai_tools() -> list[dict]:
    """Tool definitions in OpenAI function-calling format."""
    return [
        {"type": "function",
         "function": {"name": t.name, "description": t.description, "parameters": t.schema}}
        for t in TOOLS
    ]
