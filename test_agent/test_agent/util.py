"""Subprocess, ssh, locking and time helpers."""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import logging
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("test-agent")

SSH_OPTS = [
    "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
    "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=6",
    "-o", "StrictHostKeyChecking=no", "-o", "LogLevel=ERROR",
]


def now() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Result:
    rc: int
    out: str
    err: str
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.rc == 0 and not self.timed_out


def run(cmd: list[str], timeout: float | None = None, env=None, cwd=None, stdin: str | None = None) -> Result:
    log.debug("run: %s", shlex.join(cmd))
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                           timeout=timeout, env=env, cwd=cwd, input=stdin)
        return Result(p.returncode, p.stdout, p.stderr)
    except subprocess.TimeoutExpired as e:
        def dec(b):
            return b.decode(errors="replace") if isinstance(b, bytes) else (b or "")
        return Result(124, dec(e.stdout), dec(e.stderr), timed_out=True)
    except FileNotFoundError as e:
        return Result(127, "", str(e))


def ssh(node: str, script: str, timeout: float | None = 120, stdin: str | None = None) -> Result:
    """Run a shell snippet on a VM as root (ltvm maintains ~/.ssh/config)."""
    return run(["ssh", *SSH_OPTS, node, script], timeout=timeout, stdin=stdin)


def clip(text: str, limit: int) -> str:
    """Head and tail of an over-long text."""
    if not text or len(text) <= limit:
        return text
    return text[: limit // 2] + f"\n[... {len(text) - limit} bytes cut ...]\n" + text[-limit // 2:]


@contextlib.contextmanager
def named_lock(lockdir: Path, name: str):
    """One holder at a time across the agent's sessions (a build tree, ...)."""
    lockdir.mkdir(parents=True, exist_ok=True)
    with open(lockdir / f"{name}.lock", "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log.info("waiting for %s (in use by another session)", name)
            fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)
