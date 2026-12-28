"""The `bwrap` sandbox of the MCP server of the tools, for `triage work` on Linux.

The tools read hostile data, and `claude` starts them as its own user. In the sandbox, a file is
there only if `prefix` names it. So the database, the Claude login, the key of the GitHub App and
the other processes are out of reach, also for code that runs in the tools. The `claude` process is
outside: it needs its login, and the tools must not have it.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import triage_mcp

from . import claude, docs, store
from .config import Config

TIMEOUT = 60
# Run in the sandbox: exit with an error that names each path of the arguments that exists.
PROBE = """
import os, sys, triage_mcp.server
if found := [p for p in sys.argv[1:] if os.path.lexists(p)]:
    sys.exit(f"these paths are visible: {found}")
"""


def prefix(cfg: Config, directory: Path) -> list[str]:
    """Return the start of a command that runs in the sandbox. It can write only to `directory`.

    It has the network, for GitHub, and no `/proc`.
    """
    # Python with its packages, git, the certificates and the DNS server.
    code = {sys.prefix, sys.base_prefix, str(Path(triage_mcp.__file__).parents[1])}
    read = sorted({"/usr", "/etc/ssl", "/etc/resolv.conf"} | code)
    data = [str(cfg.var / "git"), str(docs.store_path(cfg.var))]
    return [
        # The CLI can give its environment to the server.
        *["/usr/bin/env", "-u", claude.LOGIN_VARIABLE],
        *["bwrap", "--unshare-all", "--share-net", "--die-with-parent"],
        *["--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64"],
        *["--dev", "/dev", "--tmpfs", "/tmp"],
        *[arg for path in read for arg in ("--ro-bind", path, path)],
        # A new server has no docs and no mirrors yet.
        *[arg for path in data for arg in ("--ro-bind-try", path, path)],
        *["--bind", str(directory), str(directory), "--"],
    ]


def check(cfg: Config) -> None:
    """Raise `SystemExit` if the sandbox does not start, if the server does not load in it, or if a
    secret is visible in it."""
    secrets = [store.path(cfg), os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"]
    secrets += filter(None, [os.environ.get("TRIAGE_APP_KEY_FILE")])
    hidden = ["/proc", *map(os.path.realpath, secrets)]
    with tempfile.TemporaryDirectory(prefix="triage-overseer-") as directory:
        cmd = [*prefix(cfg, Path(directory)), sys.executable, "-I", "-c", PROBE, *hidden]
        try:
            done = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT)
        except (OSError, subprocess.SubprocessError) as e:
            raise SystemExit(f"the sandbox of the tools does not work: {e}") from e
    if done.returncode != 0:
        raise SystemExit(f"the sandbox of the tools does not work: {done.stderr[-500:].strip()}")
