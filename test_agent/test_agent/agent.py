"""The agent: claims jobs from the hub while this host has room, runs each as a
child process (`test-agent run-job`), keeps the hub informed, uploads results.

Room means ltvm's memory budget less what running clusters use, less a
reserve kept for the host's owner (one VM by default, none on a dedicated
host), plus enough free disk where the VMs live.  The hub hands out first
the configurations whose ltvm images this host already has, so each host
works through its own and takes on others when it runs out.
"""

from __future__ import annotations

import gzip
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import __version__
from .cluster import Ltvm, leftovers
from .config import Config
from .hub import Hub, HubError, validate_job
from .util import log, run

UNSENT_DAYS = 7


def host_arch() -> str:
    m = platform.machine().lower()
    return {"arm64": "aarch64", "amd64": "x86_64"}.get(m, m)


def ltvm_for(conf: Config) -> Ltvm:
    env = dict(os.environ)
    if conf.get("vm_dir"):
        vms = Path(conf["vm_dir"]).expanduser()
        for sub in ("overlays", "sockets", "hosts.d"):
            (vms / sub).mkdir(parents=True, exist_ok=True)
        if not (vms / "claims").exists():
            (vms / "claims").mkdir(parents=True)
            (vms / "claims").chmod(0o1777)
        env["LTVM_VM_DIR"] = str(vms)
    env.setdefault("LTVM_SSH_TIMEOUT", "180")
    tmp = conf.data_dir / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    env["TMPDIR"] = str(tmp)
    return Ltvm(conf.get("ltvm", "ltvm"), env, conf.data_dir, conf.vm,
                peers={h: list(v) for h, v in (conf.get("peers") or {}).items()},
                vfs=list(conf.get("vfs") or []), ib_subnet=conf.get("ib_subnet", "10.199.0.0/24"))


def vm_disk_dir(conf: Config, lt: Ltvm) -> Path:
    for p in (conf.get("vm_dir"), lt.env.get("LTVM_VM_DIR"), "/opt/qemu-vms", str(conf.data_dir)):
        if p and Path(p).expanduser().exists():
            return Path(p).expanduser()
    return conf.data_dir


def local_targets(lt: Ltvm) -> list[str]:
    """ltvm targets with a built image for this host's CPU."""
    r = lt("target", "list", "--json", "local", timeout=300)
    try:
        rows = json.loads(r.out)
    except ValueError:
        return []
    arch = host_arch()
    return sorted({t["name"] for t in rows if isinstance(t, dict) and t.get("built") and t.get("arch") == arch})


def host_info(conf: Config, lt: Ltvm) -> dict:
    info = {"hostname": socket.gethostname(), "system": platform.system(), "release": platform.release(),
            "arch": host_arch(), "page_size": os.sysconf("SC_PAGE_SIZE"), "cpus": os.cpu_count(),
            "python": platform.python_version(), "agent": __version__, "dedicated": bool(conf.get("dedicated")),
            "max_jobs": int(conf.get("max_jobs")), "reserve_mb": conf.reserve_mb}
    osr = Path("/etc/os-release")
    if osr.exists():
        m = re.search(r'^PRETTY_NAME="?([^"\n]*)', osr.read_text(), re.M)
        info["os"] = m.group(1) if m else ""
    elif info["system"] == "Darwin":
        info["os"] = "macOS " + platform.mac_ver()[0]
    r = lt("--version", timeout=60)
    info["ltvm"] = (r.out or r.err).strip().split("\n")[0][:80] if r.ok else f"not working: {(r.err or r.out)[-200:]}"
    t = (lt.totals() or {}).get("totals", {})
    info.update(mem_host_mb=t.get("mem_host_mb"), mem_available_mb=t.get("mem_available_mb"),
                vcpus=t.get("vcpus_available"))
    info["targets"] = local_targets(lt)
    return info


def user_idle_s() -> float | None:
    """Seconds since the last keyboard or mouse input (macOS only)."""
    if platform.system() != "Darwin":
        return None
    m = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', run(["ioreg", "-c", "IOHIDSystem"], timeout=30).out)
    return int(m.group(1)) / 1e9 if m else None


def room_for(conf: Config, lt: Ltvm, plan: dict, starting: int, provisioning: int) -> str | None:
    """None if a cluster for plan fits now, else why not."""
    if provisioning >= conf.get("max_provisioning", 2):
        return "clusters are still being set up"
    data = lt.totals()
    if not data or "totals" not in data:
        return "ltvm list failed"
    t = data["totals"]
    topo = plan["topology"]
    here = topo["mds_nodes"] + topo["oss_nodes"] + topo["clients"]
    if getattr(lt, "multi_host", False):
        # servers go to the peers (their own ltvm checks their memory); every
        # node needs a free VF on its host
        from .cluster import free_vfs
        free = free_vfs(lt)
        servers = topo["mds_nodes"] + topo["oss_nodes"]
        if len(free.get("", [])) < topo["clients"]:
            return f"InfiniBand: {topo['clients']} VFs needed here, {len(free.get('', []))} free"
        if sum(len(v) for h, v in free.items() if h) < servers:
            return f"InfiniBand: {servers} VFs needed on the peers"
        here = topo["clients"]
    need = here * lt.mem_for(plan)
    # newer ltvm reports its own budget (host RAM less its reserve); older ones
    # report host RAM, and 10% is kept back
    budget = t["mem_available_mb"] if "mem_budget" in t else t["mem_available_mb"] * 9 // 10
    budget -= conf.reserve_mb
    if t.get("mem_used_mb", 0) + need * (starting + 1) > budget:
        return f"memory: {need} MB more would leave less than the {conf.reserve_mb} MB reserve"
    st = shutil.disk_usage(vm_disk_dir(conf, lt))
    free_gb = st.free / 2**30
    if free_gb - conf.get("gb_per_cluster", 12) * (starting + 1) < conf.get("min_free_gb", 20):
        return f"disk: {free_gb:.0f} GB free where the VMs live"
    return None


class Child:
    def __init__(self, job: dict, proc: subprocess.Popen, workdir: Path):
        self.job, self.proc, self.workdir = job, proc, workdir
        self.started = time.time()
        self.cancelled = False

    def progress(self) -> dict:
        try:
            return json.loads((self.workdir / "progress.json").read_text())
        except (OSError, ValueError):
            return {"stage": "starting"}


class Agent:
    def __init__(self, conf: Config):
        self.conf = conf
        self.lt = ltvm_for(conf)
        self.hub = Hub(conf["hub"], conf["token"])
        self.children: dict[int, Child] = {}
        self.stop = threading.Event()
        self.targets: list[str] = []
        self.next_hello = 0.0
        self.quiet_until = 0.0
        self.quick_fails = 0
        (conf.data_dir / "jobs").mkdir(parents=True, exist_ok=True)
        (conf.data_dir / "unsent").mkdir(parents=True, exist_ok=True)

    def _hub(self, fn, *a, default=None):
        try:
            return fn(*a)
        except HubError as e:
            if e.status == 401:
                raise SystemExit("the hub does not accept this host's token (revoked or mistyped)") from None
            log.warning("%s", e)
            return default

    # -- capacity -----------------------------------------------------------------
    def why_not(self) -> str | None:
        if self.stop.is_set():
            return "stopping"
        if (self.conf.data_dir / "PAUSE").exists():
            return "paused (test-agent resume)"
        if len(self.children) >= int(self.conf.get("max_jobs")):
            return "max_jobs reached"
        if time.time() < self.quiet_until:
            return "waiting before asking again"
        idle_min = self.conf.get("idle_only_minutes")
        if idle_min:
            idle = user_idle_s()
            if idle is not None and idle < float(idle_min) * 60:
                return "the host's user is active"
        return None

    def caps(self) -> dict:
        commits = {c.job["commit"] for c in self.children.values()}
        return {"archs": [host_arch()], "networks": ["tcp", "o2ib"] if self.lt.multi_host else ["tcp"],
                "multi_host": self.lt.multi_host, "targets": self.targets,
                "foreign": bool(self.conf.get("foreign", True)), "commit": next(iter(commits), None)}

    # -- jobs -----------------------------------------------------------------------
    def start_one(self) -> bool:
        raw = self._hub(self.hub.claim, self.caps())
        if not raw:
            self.quiet_until = time.time() + 300
            return False
        try:
            job = validate_job(raw)
        except ValueError as e:
            log.error("%s", e)
            if isinstance(raw, dict) and isinstance(raw.get("id"), int):
                self._hub(self.hub.release, raw["id"], str(raw.get("claim", "")), str(e))
            self.quiet_until = time.time() + 600
            return False
        starting = sum(1 for c in self.children.values() if c.progress().get("stage") != "running")
        why = room_for(self.conf, self.lt, job["config"]["plan"], starting, starting)
        if why:
            log.info("job %s does not fit now (%s); giving it back", job["id"], why)
            self._hub(self.hub.release, job["id"], job["claim"], f"no room: {why}")
            self.quiet_until = time.time() + 180
            return False
        workdir = self.conf.data_dir / "jobs" / str(job["id"])
        shutil.rmtree(workdir, ignore_errors=True)
        workdir.mkdir(parents=True)
        (workdir / "job.json").write_text(json.dumps(job))
        logf = open(workdir / "agent-job.log", "a")
        proc = subprocess.Popen([sys.executable, "-m", "test_agent.cli", "run-job", str(workdir)],
                                stdout=logf, stderr=subprocess.STDOUT, start_new_session=True,
                                env=dict(os.environ, TEST_AGENT_CONFIG=str(self.conf.path)))
        self.children[job["id"]] = Child(job, proc, workdir)
        log.info("job %s: %s%s started (%d running)", job["id"], job["key"],
                 f" shard {job['shard']}" if job["shard"] else "", len(self.children))
        return True

    def tend(self) -> None:
        for jid, c in list(self.children.items()):
            if c.proc.poll() is None:
                if not c.cancelled:
                    p = c.progress()
                    text = p.get("stage", "")
                    if p.get("tests"):
                        text += f": {p['done']}/{p['tests']} tests, {p['failed']} failed"
                    if self._hub(self.hub.heartbeat, jid, c.job["claim"], text, default=True) is False:
                        log.warning("job %s: the hub took it back; stopping it", jid)
                        c.cancelled = True
                        _interrupt(c.proc)
                continue
            del self.children[jid]
            res = c.workdir / "result.json"
            if c.cancelled:
                log.info("job %s: stopped", jid)
            elif not res.exists():
                log.error("job %s: ended without a result (rc=%s); see %s", jid, c.proc.returncode,
                          c.workdir / "agent-job.log")
                self._hub(self.hub.release, jid, c.job["claim"], f"agent child failed (rc={c.proc.returncode})")
                self.quiet_until = time.time() + 600
            else:
                result = json.loads(res.read_text())
                if result.get("interrupted"):
                    self._hub(self.hub.release, jid, c.job["claim"], "interrupted on the agent host")
                    continue
                quick = time.time() - c.started < 900 and result["session"]["status"] != "done"
                self.quick_fails = self.quick_fails + 1 if quick else 0
                if self.quick_fails >= 3:
                    # the host, not the job, is the problem (disk, network, ltvm)
                    log.warning("three jobs failed within minutes; pausing 30 min")
                    self.quiet_until = time.time() + 1800
                    self.quick_fails = 0
                spool = self.conf.data_dir / "unsent" / f"job-{jid}.json.gz"
                spool.write_bytes(gzip.compress(json.dumps(
                    {"claim": c.job["claim"], "session": result["session"], "test_runs": result["test_runs"]}).encode()))
                self.send_unsent()

    def send_unsent(self) -> None:
        for f in sorted((self.conf.data_dir / "unsent").glob("job-*.json.gz")):
            jid = int(f.name.split("-")[1].split(".")[0])
            payload = json.loads(gzip.decompress(f.read_bytes()))
            try:
                ok = self.hub.result(jid, payload)
            except HubError as e:
                if e.status and 400 <= e.status < 500 and e.status != 429:
                    log.error("job %s: the hub refused the result (%s); kept as %s.refused", jid, e, f.name)
                    f.rename(f.with_name(f.name + ".refused"))
                    continue
                if time.time() - f.stat().st_mtime > UNSENT_DAYS * 86400:
                    f.rename(f.with_name(f.name + ".expired"))
                log.warning("job %s: result not sent yet (%s)", jid, e)
                return
            s = payload["session"]
            log.info("job %s: %s %s uploaded%s", jid, s["config_key"], s["status"],
                     "" if ok else " but not accepted: the claim had lapsed")
            f.unlink()

    def hello(self) -> None:
        info = host_info(self.conf, self.lt)
        self.targets = info.get("targets", [])
        r = self._hub(self.hub.hello, info, list(self.children))
        if r:
            log.info("hub: this is host %s; %d local ltvm targets", r.get("host"), len(self.targets))
        self.next_hello = time.time() + 600

    # -- the service -------------------------------------------------------------------
    def serve(self) -> None:
        signal.signal(signal.SIGTERM, lambda *_: self.stop.set())
        signal.signal(signal.SIGINT, lambda *_: self.stop.set())
        for name in leftovers(self.lt, self.conf["vm_prefix"]):
            log.warning("destroying leftover cluster %s", name)
            self.lt("cluster", "destroy", name, timeout=900)
        self.hello()
        log.info("test-agent %s: hub %s, up to %s jobs, reserve %s MB", __version__, self.conf["hub"],
                 self.conf.get("max_jobs"), self.conf.reserve_mb)
        while not self.stop.is_set():
            if time.time() >= self.next_hello:
                self.hello()
            self.tend()
            self.send_unsent()
            while self.why_not() is None and self.start_one():
                self.stop.wait(45)                    # stagger cluster creation
            self.stop.wait(60)
        self.shutdown()

    def shutdown(self) -> None:
        """Interrupt running jobs (each destroys its cluster) and give them back."""
        if not self.children:
            return
        log.info("stopping %d job(s)", len(self.children))
        for c in self.children.values():
            c.cancelled = True
            _interrupt(c.proc)
            self._hub(self.hub.release, c.job["id"], c.job["claim"], "the agent was stopped")
        deadline = time.time() + 900
        for c in self.children.values():
            try:
                c.proc.wait(max(1, deadline - time.time()))
            except subprocess.TimeoutExpired:
                os.killpg(c.proc.pid, signal.SIGKILL)


def _interrupt(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGINT)
    except ProcessLookupError:
        pass
