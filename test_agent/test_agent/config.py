"""The agent's settings: ~/.config/test-agent/config.json (mode 0600, it holds
the hub token), or the file named by TEST_AGENT_CONFIG."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

DEFAULT_PATH = Path("~/.config/test-agent/config.json").expanduser()

DEFAULTS: dict[str, Any] = {
    "hub": "",
    "token": "",
    "data_dir": "~/.local/share/test-agent",
    "ltvm": "ltvm",
    "vm_dir": "",                 # LTVM_VM_DIR for the agent's VMs; empty: ltvm's default
    "vm_prefix": "ta",            # VM names: <prefix><N>-mds1, ...
    "max_jobs": 2,                # clusters at a time, at most
    "dedicated": False,           # a test-only machine: keep no memory back
    "reserve_mb": None,           # memory kept for the host's owner; default one VM (vm.mem_mb)
    "foreign": True,              # also take configurations whose images must be downloaded
    "idle_only_minutes": None,    # macOS: only start jobs after this long without keyboard/mouse input
    "min_free_gb": 20,
    "gb_per_cluster": 12,
    "max_provisioning": 2,
    "lustre_repo": "git://git.whamcloud.com/fs/lustre-release.git",
    "lustre_branch": "master",
    "suite_timeout": 28800,
    "stall_timeout": 2400,
    "max_resumes": 40,
    "keep_clusters": False,
    # clusters across hosts (ltvm cluster create --node-host): the servers run
    # on these hosts, the clients here, all joined over InfiniBand through a VF
    # of each host's HCA; {"host": ["0000:02:00.1", ...]} and this host's VFs
    "peers": {},
    "vfs": [],
    "ib_subnet": "10.199.0.0/24",
    "vm": {"vcpus": 2, "mem_mb": 2560, "mem_mb_zfs": 3584, "disk_size": "1G", "root_size": "12G",
           "create_wait": 3600},
}


def path() -> Path:
    p = os.environ.get("TEST_AGENT_CONFIG")
    return Path(p).expanduser() if p else DEFAULT_PATH


class Config:
    def __init__(self, raw: dict, where: Path):
        self.raw, self.path = raw, where

    def __getitem__(self, k: str) -> Any:
        return self.raw[k]

    def get(self, k: str, default: Any = None) -> Any:
        v = self.raw.get(k)
        return default if v is None else v

    @property
    def data_dir(self) -> Path:
        return Path(self.raw["data_dir"]).expanduser()

    @property
    def vm(self) -> dict:
        return self.raw["vm"]

    @property
    def reserve_mb(self) -> int:
        if self.raw.get("dedicated"):
            return 0
        r = self.raw.get("reserve_mb")
        return int(self.vm["mem_mb"] if r is None else r)

    def as_dict(self, hide_token: bool = True) -> dict:
        d = json.loads(json.dumps(self.raw))
        if hide_token and d.get("token"):
            d["token"] = d["token"][:8] + "..."
        return d


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load(where: Path | None = None, need_hub: bool = True) -> Config:
    where = where or path()
    raw = json.loads(where.read_text()) if where.exists() else {}
    cfg = Config(_merge(DEFAULTS, raw), where)
    if need_hub and not (cfg.get("hub") and cfg.get("token")):
        raise SystemExit(f"{where}: no hub or token; run `test-agent setup --hub URL --token TOKEN` first")
    return cfg


def save(values: dict, where: Path | None = None) -> Path:
    where = where or path()
    raw = json.loads(where.read_text()) if where.exists() else {}
    raw = _merge(raw, {k: v for k, v in values.items() if v is not None})
    where.parent.mkdir(parents=True, exist_ok=True)
    tmp = where.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(raw, f, indent=1)
    os.replace(tmp, where)
    return where
