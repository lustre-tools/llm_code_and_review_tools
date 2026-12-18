"""One job's Lustre cluster: ltvm VMs on this host, built, deployed and mounted."""

from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from .util import SSH_OPTS, Result, log, named_lock, run, ssh

TESTS_DIR = "/usr/lib64/lustre/tests"

# packages an ltvm image lacks but multi-node test-framework runs need;
# installed from the host (VMs have no outside network)
NODE_PACKAGES = {
    "rocky10": [{"command": "pdsh", "rpms": [
        "https://dl.fedoraproject.org/pub/epel/10/Everything/x86_64/Packages/p/pdsh-2.36-3.el10_3.x86_64.rpm",
        "https://dl.fedoraproject.org/pub/epel/10/Everything/x86_64/Packages/p/pdsh-rcmd-ssh-2.36-3.el10_3.x86_64.rpm",
    ]}],
}


@dataclass
class Node:
    name: str
    roles: list[str]
    target: str
    spec: str = ""
    ip: str = ""
    kernel: str = ""
    host: str = ""      # ssh destination of the host it runs on; "" for this one
    vf: str = ""        # PCI address of the InfiniBand VF it gets (multi-host)


@dataclass
class Ltvm:
    """How to call ltvm, and where this agent keeps its own files."""
    exe: str
    env: dict
    state: Path              # locks, cluster-name reservations, caches, build trees
    vm: dict = field(default_factory=dict)   # vcpus, mem_mb, mem_mb_zfs, disk_size, root_size, create_wait
    peers: dict = field(default_factory=dict)  # multi-host: host -> its VFs
    vfs: list = field(default_factory=list)    # multi-host: this host's VFs
    ib_subnet: str = "10.199.0.0/24"

    @property
    def multi_host(self) -> bool:
        return bool(self.peers)

    def __call__(self, *args: str, timeout: float | None = None, log_to: Path | None = None) -> Result:
        r = run([self.exe, *args], timeout=timeout, env=self.env)
        if log_to:
            log_to.parent.mkdir(parents=True, exist_ok=True)
            with open(log_to, "a") as f:
                f.write(f"$ ltvm {' '.join(args)}\nrc={r.rc}\n{r.out}\n{r.err}\n")
        return r

    def mem_for(self, plan: dict) -> int:
        return self.vm["mem_mb_zfs"] if plan["fstype"] == "zfs" else self.vm["mem_mb"]

    def totals(self) -> dict | None:
        r = self("list", "--json", timeout=120)
        try:
            return json.loads(r.out)
        except ValueError:
            return None


class Cluster:
    def __init__(self, lt: Ltvm, name: str, plan: dict, commit: str, logdir: Path):
        self.lt, self.name, self.plan, self.commit, self.logdir = lt, name, plan, commit, logdir
        self.nodes: list[Node] = []

    def _log(self, what: str) -> Path:
        return self.logdir / f"ltvm-{what}.log"

    # -- layout ---------------------------------------------------------------
    @property
    def mixed(self) -> bool:
        p = self.plan
        return (p["server_target"], p.get("server_kernel")) != (p["client_target"], p.get("client_kernel"))

    @property
    def build_name(self) -> str:
        """One build tree per OS target + kernel; a mixed cluster gets its own
        (a tree that changes kernel is rebuilt from scratch)."""
        p = self.plan
        name = f"{p['server_target']}-{p.get('server_kernel') or 'default'}"
        if self.mixed:
            name += f"+{p['client_target']}-{p.get('client_kernel') or 'default'}"
        return name

    def layout(self) -> list[Node]:
        t, p, n = self.plan["topology"], self.plan, self.name
        nodes = []
        for i in range(t["mds_nodes"]):
            roles = ["mgs", "mds"] if i == 0 else ["mds"]
            nodes.append(Node(f"{n}-mds{i + 1}", roles, p["server_target"],
                              spec=f"{'+'.join(roles)}:{n}-mds{i + 1}:{t['mdts_per_mds']}"))
        for i in range(t["oss_nodes"]):
            nodes.append(Node(f"{n}-oss{i + 1}", ["oss"], p["server_target"],
                              spec=f"oss:{n}-oss{i + 1}:{t['osts_per_oss']}"))
        for i in range(t["clients"]):
            nodes.append(Node(f"{n}-client{i + 1}", ["client"], p["client_target"], spec=f"client:{n}-client{i + 1}"))
        if self.lt.multi_host:
            # servers on the peers in turn, clients here: test-framework runs
            # on the first client, which the agent reaches directly
            peers = sorted(self.lt.peers)
            servers = [x for x in nodes if "client" not in x.roles]
            for i, node in enumerate(servers):
                node.host = peers[i % len(peers)]
        return nodes

    def by_role(self, role: str) -> list[Node]:
        return [n for n in self.nodes if role in n.roles]

    @property
    def test_node(self) -> Node:
        """The node test-framework treats as local: the first client."""
        return (self.by_role("client") or self.nodes)[0]

    # -- provisioning ---------------------------------------------------------
    def ensure_targets(self) -> None:
        """Fetch prebuilt kernel + image for every target the plan uses."""
        p = self.plan
        for target, kernel in sorted({(p["server_target"], p.get("server_kernel") or ""),
                                      (p["client_target"], p.get("client_kernel") or "")}):
            if self._have_target(target, kernel):
                continue
            with named_lock(self.lt.state / "locks", f"fetch-{target}"):
                if self._have_target(target, kernel):
                    continue
                log.info("ltvm target fetch %s %s", target, kernel)
                r = self.lt("target", "fetch", target, *(["--kernel", kernel] if kernel else []),
                            timeout=7200, log_to=self._log("fetch"))
                if not r.ok:
                    raise RuntimeError(f"ltvm target fetch {target} failed: {(r.err or r.out)[-2000:]}")

    def _have_target(self, target: str, kernel: str) -> bool:
        # `target fetch` asks the GitHub API (60 anonymous calls an hour): only when needed
        r = self.lt("target", "show", target, "--json", timeout=120)
        try:
            info = json.loads(r.out)
        except ValueError:
            return False
        want = kernel or info.get("default_kernel")
        return any(k.get("kernel") == want and k.get("built") for k in info.get("kernels", []))

    def create(self) -> None:
        self.nodes = self.layout()
        p, vm = self.plan, self.lt.vm
        args = ["cluster", "create", self.name, "--vcpus", str(vm["vcpus"]), "--mem", str(self.lt.mem_for(p)),
                "--disk-size", vm["disk_size"], "--root-size", vm["root_size"], "--wait", str(vm["create_wait"]),
                "--target", p["server_target"]]
        if p.get("server_kernel"):
            args += ["--kernel", p["server_kernel"]]
        if self.mixed:
            for node in self.by_role("client"):
                args += ["--node-target", f"{node.name}={p['client_target']}"]
                if p.get("client_kernel"):
                    args += ["--node-kernel", f"{node.name}={p['client_kernel']}"]
        if self.lt.multi_host:
            reserve_vfs(self.lt, self.name, self.nodes)
            for node in self.nodes:
                if node.host:
                    args += ["--node-host", f"{node.name}={node.host}"]
                args += ["--node-nic", f"{node.name}=passthrough:{node.vf}"]
            args += ["--cluster-subnet", self.lt.ib_subnet]
        args += [node.spec for node in self.nodes]
        log.info("creating cluster %s (%d nodes%s)", self.name, len(self.nodes),
                 f", servers on {', '.join(sorted({n.host for n in self.nodes if n.host}))}"
                 if self.lt.multi_host else "")
        r = self.lt(*args, timeout=vm["create_wait"] + 1800, log_to=self._log("create"))
        if not r.ok:
            raise RuntimeError(f"ltvm cluster create failed: {(r.err or r.out)[-2000:]}")
        self.refresh()
        if not self.lt.multi_host:
            # across hosts ltvm writes them, with the nodes' InfiniBand addresses
            self.write_hosts()
        self.install_node_packages()

    def install_node_packages(self) -> None:
        cache = self.lt.state / "cache" / "rpms"
        for n in self.nodes:
            for item in NODE_PACKAGES.get(n.target, []):
                if self.ssh(n, f"command -v {item['command']}", timeout=30).ok:
                    continue
                if n.host:
                    raise RuntimeError(f"{n.name} on {n.host} lacks {item['command']}")
                files = []
                for url in item["rpms"]:
                    f = cache / url.rsplit("/", 1)[-1]
                    if not f.exists():
                        cache.mkdir(parents=True, exist_ok=True)
                        r = run(["curl", "-sfL", "--retry", "3", "-o", f"{f}.part", url], timeout=600)
                        if not r.ok:
                            raise RuntimeError(f"cannot download {url}: {r.err}")
                        Path(f"{f}.part").rename(f)
                    files.append(f)
                log.info("%s: installing %s", n.name, item["command"])
                ssh(n.name, "mkdir -p /var/tmp/test-agent-rpms", timeout=30)
                r = run(["scp", *SSH_OPTS, *map(str, files), f"{n.name}:/var/tmp/test-agent-rpms/"], timeout=300)
                names = " ".join(f"/var/tmp/test-agent-rpms/{f.name}" for f in files)
                r = ssh(n.name, f"rpm -Uvh --replacepkgs {names} && command -v {item['command']}", timeout=300) \
                    if r.ok else r
                if not r.ok:
                    raise RuntimeError(f"cannot install {item['command']} on {n.name}: {(r.err or r.out)[-800:]}")

    def write_hosts(self) -> None:
        """Every node resolves every other by name (test-framework uses pdsh by
        hostname; this does not depend on the host's dnsmasq)."""
        block = "".join(f"{n.ip}\t{n.name}\n" for n in self.nodes if n.ip)
        script = ("sed -i '/# test-agent-begin/,/# test-agent-end/d' /etc/hosts && "
                  "{ echo '# test-agent-begin'; cat; echo '# test-agent-end'; } >> /etc/hosts")
        for n in self.nodes:
            r = ssh(n.name, script, timeout=60, stdin=block)
            if not r.ok:
                raise RuntimeError(f"cannot write /etc/hosts on {n.name}: {r.err or r.out}")

    def deploy(self, clone: Path) -> None:
        """Build Lustre for this cluster's kernel, install it, mount it."""
        from .lustre import build_tree
        p, fstype = self.plan, self.plan["fstype"]
        kernel = ["--kernel", p["server_kernel"]] if p.get("server_kernel") else []
        # one build flavour per kernel: both OSDs (--zfs), backend chosen with
        # --fstype, so ldiskfs and zfs jobs on one kernel share a build; where
        # ZFS does not build, ldiskfs jobs fall back to an ldiskfs-only build
        flavours = [["--zfs"]] + ([[]] if fstype == "ldiskfs" else [])
        extra: list[str] = []
        if self.mixed:
            flavours = [["--zfs"]] if fstype == "zfs" else [[]]
            extra = ["--configure=--with-o2ib=no"]
        r = None
        with named_lock(self.lt.state / "locks", f"tree-{self.build_name}"):
            tree = build_tree(clone, self.lt.state / "trees", self.build_name, self.commit)
            for flavour in flavours:
                log.info("building Lustre in %s (%s)", tree.name, " ".join(flavour) or "ldiskfs only")
                build = ["build", "lustre", p["server_target"], *kernel, *flavour, *extra, "--lustre-tree", str(tree)]
                r = self.lt(*build, timeout=4 * 3600, log_to=self._log("build"))
                missing = missing_container(r.err + r.out)
                if missing:
                    # a host's first build for this target: make ltvm's build container, then retry
                    self.build_container(missing)
                    r = self.lt(*build, timeout=4 * 3600, log_to=self._log("build"))
                if r.ok:
                    break
                log.warning("build %s failed: %s", " ".join(flavour), (r.err or r.out)[-300:])
            if not r.ok:
                raise RuntimeError(f"ltvm build lustre failed: {(r.err or r.out)[-3000:]}")
            args = ["cluster", "deploy", self.name, "--build", str(tree), "--ip-family",
                    p.get("ip_family", "ipv4"), *flavour, *extra, "--fstype", fstype]
            for attempt in (1, 2):
                # installing is disk-heavy and ltvm gives each node step 60 s:
                # one cluster installs at a time
                with named_lock(self.lt.state / "locks", "install"):
                    log.info("installing Lustre on %s (%s)", self.name, fstype)
                    r = self.lt(*args, timeout=2 * 3600, log_to=self._log("deploy"))
                if r.ok:
                    break
                log.warning("install attempt %d on %s failed: %s", attempt, self.name, (r.err or r.out)[-300:])
        if not r.ok:
            raise RuntimeError(f"ltvm cluster deploy failed: {(r.err or r.out)[-3000:]}")
        self.refresh()
        if not self.mount():
            raise RuntimeError(f"llmount.sh failed after deploy; see {self._log('mount')}")

    def build_container(self, target: str) -> None:
        with named_lock(self.lt.state / "locks", f"container-{target}"):
            log.info("ltvm build container %s (once per target on this host)", target)
            r = self.lt("build", "container", target, timeout=3 * 3600, log_to=self._log("container"))
            if not r.ok:
                raise RuntimeError(f"ltvm build container {target} failed: {(r.err or r.out)[-2000:]}")

    # -- keeping it usable -----------------------------------------------------
    def mount(self, timeout: int = 2400) -> bool:
        r = ssh(self.test_node.name, f"cd {TESTS_DIR} && timeout {timeout} bash llmount.sh 2>&1 | tail -n 60; "
                                     f"mount -t lustre | grep -q . && echo TA_MOUNTED", timeout=timeout + 120)
        self._log("mount").write_text(r.out + r.err)
        return "TA_MOUNTED" in r.out

    def healthy(self) -> bool:
        r = ssh(self.test_node.name, "mount -t lustre | grep -q . && timeout 60 lfs df >/dev/null 2>&1 && echo OK",
                timeout=90)
        return "OK" in r.out

    def heal(self) -> None:
        """After a crash or hang: remount, else power-cycle and mount."""
        log.warning("remounting Lustre on %s", self.name)
        self.lt("cluster", "llumount", self.name, timeout=900, log_to=self._log("heal"))
        if self.mount():
            return
        log.warning("remount failed, rebooting cluster %s", self.name)
        self.lt("cluster", "stop", self.name, timeout=900, log_to=self._log("heal"))
        r = self.lt("cluster", "start", self.name, "--wait", "1800", timeout=3600, log_to=self._log("heal"))
        if r.ok:
            self.refresh()
            if not self.lt.multi_host:
                self.write_hosts()
            if self.mount():
                return
        raise RuntimeError("could not bring the cluster back after a failure")

    def refresh(self) -> None:
        data = self.lt.totals() or {}
        vms = {v["name"]: v for v in data.get("vms", [])}
        for n in self.nodes:
            v = vms.get(n.name, {})
            n.ip = v.get("ip", n.ip)
            k = self.ssh(n, "uname -r", timeout=30)
            n.kernel = k.out.strip() if k.ok else v.get("kver", n.kernel)

    def ssh(self, node: Node, script: str, timeout: float = 120) -> Result:
        """Run a snippet on a node: directly here, through ltvm on another host."""
        if not node.host:
            return ssh(node.name, script, timeout=timeout)
        return self.lt("vm", "exec", node.name, "--timeout", str(int(timeout)), "--", script,
                       timeout=timeout + 60)

    def destroy(self) -> None:
        r = self.lt("cluster", "destroy", self.name, timeout=900, log_to=self._log("destroy"))
        if not r.ok:
            log.warning("cluster destroy %s: %s", self.name, (r.err or r.out)[-500:])
        release_vfs(self.lt, self.name)

    def describe(self) -> list[dict]:
        return [{"name": n.name, "roles": n.roles, "ip": n.ip, "kernel": n.kernel, "target": n.target,
                 **({"host": n.host} if n.host else {}), **({"vf": n.vf} if n.vf else {})}
                for n in self.nodes]


def missing_container(output: str) -> str | None:
    """The target whose build container ltvm reports missing, if any."""
    m = re.search(r"build container ltvm-build-(\S+) not found", output)
    return m.group(1) if m and TARGET_NAME.match(m.group(1)) else None


TARGET_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")


# -- InfiniBand VFs (multi-host) --------------------------------------------------
def _vf_dir(lt: Ltvm) -> Path:
    return lt.state / "vfs"


def free_vfs(lt: Ltvm) -> dict[str, list[str]]:
    """Per host ("" for this one), the VFs no live job holds."""
    held = set()
    d = _vf_dir(lt)
    if d.exists():
        for slot in d.iterdir():
            if _alive(slot):
                held.add(slot.name)
            else:
                shutil.rmtree(slot, ignore_errors=True)
    pools = {"": list(lt.vfs), **{h: list(v) for h, v in lt.peers.items()}}
    return {h: [vf for vf in vfs if _vf_slot(h, vf) not in held] for h, vfs in pools.items()}


def _vf_slot(host: str, vf: str) -> str:
    return f"{host or 'local'}_{vf}".replace(":", "-").replace("@", "-")


def vfs_needed(lt: Ltvm, nodes: list[Node]) -> dict[str, int]:
    need: dict[str, int] = {}
    for n in nodes:
        need[n.host] = need.get(n.host, 0) + 1
    return need


def reserve_vfs(lt: Ltvm, cluster: str, nodes: list[Node]) -> None:
    """Give every node a VF of its host, held by this process until release_vfs."""
    with named_lock(lt.state / "locks", "vfs"):
        free = free_vfs(lt)
        for n in nodes:
            pool = free.get(n.host, [])
            if not pool:
                raise RuntimeError(f"no free InfiniBand VF on {n.host or 'this host'} for {n.name}")
            n.vf = pool.pop(0)
            slot = _vf_dir(lt) / _vf_slot(n.host, n.vf)
            slot.mkdir(parents=True, exist_ok=True)
            (slot / "pid").write_text(str(os.getpid()))
            (slot / "cluster").write_text(cluster)


def release_vfs(lt: Ltvm, cluster: str) -> None:
    d = _vf_dir(lt)
    if not d.exists():
        return
    for slot in d.iterdir():
        try:
            mine = (slot / "cluster").read_text() == cluster
        except OSError:
            mine = False
        if mine:
            shutil.rmtree(slot, ignore_errors=True)


# -- cluster names --------------------------------------------------------------
def reserve_name(lt: Ltvm, prefix: str) -> str:
    """The next unused <prefix><N>, claimed with an atomic mkdir (jobs start
    concurrently); a reservation whose process is gone is dropped."""
    data = lt.totals() or {}
    used = set()
    names = [v["name"] for v in data.get("vms", [])] + [c.get("name", "") for c in data.get("clusters", [])]
    for name in names:
        m = re.match(rf"{re.escape(prefix)}(\d+)(-|$)", name)
        if m:
            used.add(int(m.group(1)))
    slots = lt.state / "slots"
    slots.mkdir(parents=True, exist_ok=True)
    for held in slots.iterdir():
        if not _alive(held):
            shutil.rmtree(held, ignore_errors=True)
    n = 1
    while True:
        if n not in used:
            try:
                (slots / f"{prefix}{n}").mkdir()
                (slots / f"{prefix}{n}" / "pid").write_text(str(os.getpid()))
                return f"{prefix}{n}"
            except FileExistsError:
                pass
        n += 1


def release_name(lt: Ltvm, name: str) -> None:
    shutil.rmtree(lt.state / "slots" / name, ignore_errors=True)


def _alive(slot: Path) -> bool:
    try:
        os.kill(int((slot / "pid").read_text()), 0)
        return True
    except (OSError, ValueError):
        return False


def leftovers(lt: Ltvm, prefix: str) -> list[str]:
    """This agent's clusters that no live job owns (the agent was killed)."""
    data = lt.totals() or {}
    names = {c.get("name", "") for c in data.get("clusters", [])}
    names |= {re.sub(r"-(mds|oss|client)\d+$", "", v["name"]) for v in data.get("vms", [])}
    return sorted(n for n in names if re.fullmatch(rf"{re.escape(prefix)}\d+", n)
                  and not _alive(lt.state / "slots" / n))
