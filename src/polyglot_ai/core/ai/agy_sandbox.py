"""Launch the Linux Antigravity chat process with an isolated filesystem.

Only the CLI is executable from the host's bin directories. The session
bus proxy exposes the Secret Service for sign-in, not the full desktop.
From the real home it sees one read-only marker file that says a
sign-in exists, and nothing it can write to. The CLI still needs
network access to reach the provider.
"""

from __future__ import annotations

import os
import select
import subprocess
import sys
from pathlib import Path


# What the CLI needs from the real home to know that someone is signed
# in: a marker file. The token itself is in the keyring. Named one by
# one, never by pattern: whatever else is in that folder stays out.
_SIGN_IN_MARKERS = ("antigravity-unified-session",)


def _sign_in_mounts(home):
    """Read-only mounts of the sign-in markers that exist as plain files.

    Nothing is mounted writable. The CLI's logs, cache and conversation
    history for the run are written to the sandbox's temporary home and
    are gone when it exits; the real ``~/.gemini/antigravity-cli`` is
    never touched. A link is refused wherever it points: following one
    is how a file from elsewhere would be let in under a trusted name.
    """
    state = home / ".gemini"
    if state.is_symlink() or not state.is_dir():
        return []
    args = []
    for name in _SIGN_IN_MARKERS:
        entry = state / name
        if entry.is_symlink() or not entry.is_file():
            continue
        args.extend(["--ro-bind", str(entry), f"/home/chat/.gemini/{name}"])
    return args


# Where the CLI looks for the MCP servers it may list tools from.
_TOOL_SERVERS = "/home/chat/.gemini/config/mcp_config.json"
# Names the file that says where Polyglot AI lists its own tools.
TOOL_SERVERS_ENV = "POLYGLOT_AI_TOOL_SERVERS"


def _tool_server_mounts(listing):
    """A read-only mount of ``listing`` as the CLI's only MCP configuration.

    The user's own ``~/.gemini/config`` is not in the sandbox, so the
    servers configured there are never started for a chat.
    """
    if not listing:
        return []
    entry = Path(listing)
    if entry.is_symlink() or not entry.is_file():
        return []
    return ["--ro-bind", str(entry), _TOOL_SERVERS]


def command(cli, socket=None, tool_servers=None):
    args = [
        "/usr/bin/bwrap",
        "--die-with-parent",
        "--new-session",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--cap-drop",
        "ALL",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--dir",
        "/work",
        "--chdir",
        "/work",
        "--dir",
        "/home/chat",
        "--setenv",
        "HOME",
        "/home/chat",
        "--setenv",
        "PATH",
        "/bin",
        "--ro-bind",
        str(Path(cli).resolve()),
        "/bin/agy",
    ]
    for path in (
        "/usr/lib",
        "/usr/lib64",
        "/lib",
        "/lib64",
        "/etc/ssl/certs",
        "/etc/pki",
        "/etc/resolv.conf",
        "/etc/hosts",
        "/etc/nsswitch.conf",
        "/etc/ld.so.cache",
        "/usr/share/ca-certificates",
        "/usr/share/zoneinfo",
        "/etc/passwd",
        "/etc/group",
    ):
        if Path(path).exists():
            args.extend(["--ro-bind", path, path])
    args.extend(_sign_in_mounts(Path.home()))
    args.extend(_tool_server_mounts(tool_servers))
    if socket:
        args.extend(
            [
                "--ro-bind",
                socket,
                "/run/secret-bus",
                "--setenv",
                "DBUS_SESSION_BUS_ADDRESS",
                "unix:path=/run/secret-bus",
            ]
        )
    return args + ["--", "/bin/agy"]


def main():
    cli, *args = sys.argv[1:]
    bus = os.environ.pop("DBUS_SESSION_BUS_ADDRESS", "")
    tool_servers = os.environ.pop(TOOL_SERVERS_ENV, "")
    if not Path("/usr/bin/bwrap").exists() or (
        bus and not Path("/usr/bin/xdg-dbus-proxy").exists()
    ):
        raise SystemExit("Install bubblewrap and xdg-dbus-proxy for isolated Google account chat.")
    if not bus:
        os.execv("/usr/bin/bwrap", command(cli, tool_servers=tool_servers) + args)
    socket = str(Path.cwd() / "secret-bus")
    # Keep the proxy's lifetime tied to the sandbox process via a pipe.
    read, write = os.pipe()
    with subprocess.Popen(
        [
            "/usr/bin/xdg-dbus-proxy",
            f"--fd={write}",
            bus,
            socket,
            "--filter",
            "--talk=org.freedesktop.secrets",
        ],
        pass_fds=(write,),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
    ) as proxy:
        os.close(write)
        try:
            if not select.select([read], [], [], 5)[0] or not os.read(read, 1):
                raise SystemExit("Could not connect to the desktop keyring.")
            raise SystemExit(subprocess.call(command(cli, socket, tool_servers) + args))
        finally:
            os.close(read)
            proxy.terminate()


if __name__ == "__main__":
    main()
