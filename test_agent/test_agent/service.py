"""Run the agent as a per-user service: systemd --user on Linux, launchd on macOS."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

LABEL = "com.lustre-tools.test-agent"
UNIT = "test-agent.service"


def _exe() -> str:
    return shutil.which("test-agent") or f"{sys.executable} -m test_agent.cli"


def unit_text(config: Path) -> str:
    path = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    return f"""[Unit]
Description=Lustre test agent: runs hub jobs on ltvm VMs on this host
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart={_exe()} run
Environment=TEST_AGENT_CONFIG={config}
# ltvm, podman, git and ssh must be found as in a login shell
Environment=PATH={path}
Restart=on-failure
RestartSec=60
# on stop the agent interrupts its jobs, which destroy their VMs
KillMode=mixed
KillSignal=SIGTERM
TimeoutStopSec=20min

[Install]
WantedBy=default.target
"""


def plist_text(config: Path, logdir: Path) -> str:
    exe = _exe().split()
    args = "".join(f"<string>{a}</string>" for a in [*exe, "run"])
    path = os.environ.get("PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
 <key>Label</key><string>{LABEL}</string>
 <key>ProgramArguments</key><array>{args}</array>
 <key>EnvironmentVariables</key><dict>
  <key>TEST_AGENT_CONFIG</key><string>{config}</string>
  <key>PATH</key><string>{path}</string>
 </dict>
 <key>RunAtLoad</key><true/>
 <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
 <key>ExitTimeOut</key><integer>1200</integer>
 <key>StandardOutPath</key><string>{logdir}/agent.log</string>
 <key>StandardErrorPath</key><string>{logdir}/agent.log</string>
</dict></plist>
"""


def _run(*cmd: str) -> dict:
    p = subprocess.run(cmd, capture_output=True, text=True)
    return {"cmd": " ".join(cmd), "rc": p.returncode, "out": (p.stdout + p.stderr).strip()[-500:]}


def install(config: Path, logdir: Path) -> dict:
    logdir.mkdir(parents=True, exist_ok=True)
    if platform.system() == "Darwin":
        f = Path(f"~/Library/LaunchAgents/{LABEL}.plist").expanduser()
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(plist_text(config, logdir))
        dom = f"gui/{os.getuid()}"
        _run("launchctl", "bootout", f"{dom}/{LABEL}")
        steps = [_run("launchctl", "bootstrap", dom, str(f))]
        return {"service": "launchd", "file": str(f), "steps": steps, "logs": str(logdir / "agent.log")}
    f = Path("~/.config/systemd/user").expanduser() / UNIT
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(unit_text(config))
    steps = [_run("systemctl", "--user", "daemon-reload"), _run("systemctl", "--user", "enable", "--now", UNIT)]
    linger = _run("loginctl", "show-user", os.environ.get("USER", ""), "-p", "Linger")
    out = {"service": "systemd --user", "file": str(f), "steps": steps,
           "logs": f"journalctl --user -u {UNIT}"}
    if "Linger=yes" not in linger["out"]:
        out["warning"] = ("lingering is off: the agent stops when you log out and does not start at boot. "
                          f"Turn it on with: sudo loginctl enable-linger {os.environ.get('USER', '$USER')}")
    return out


def uninstall() -> dict:
    if platform.system() == "Darwin":
        f = Path(f"~/Library/LaunchAgents/{LABEL}.plist").expanduser()
        steps = [_run("launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}")]
        f.unlink(missing_ok=True)
        return {"service": "launchd", "removed": str(f), "steps": steps}
    f = Path("~/.config/systemd/user").expanduser() / UNIT
    steps = [_run("systemctl", "--user", "disable", "--now", UNIT)]
    f.unlink(missing_ok=True)
    steps.append(_run("systemctl", "--user", "daemon-reload"))
    return {"service": "systemd --user", "removed": str(f), "steps": steps}


def state() -> str:
    if platform.system() == "Darwin":
        r = _run("launchctl", "print", f"gui/{os.getuid()}/{LABEL}")
        return "running" if "state = running" in r["out"] else ("loaded" if r["rc"] == 0 else "not installed")
    r = _run("systemctl", "--user", "is-active", UNIT)
    return r["out"].splitlines()[-1] if r["out"] else "unknown"
