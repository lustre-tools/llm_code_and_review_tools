"""test-agent: lend this host's spare capacity to a Lustre test hub.

The agent claims baseline test jobs from the hub (a Lustre configuration, its
suites and a commit), runs each on ltvm VMs on this host while there is room
-- keeping one VM's worth of memory free for you unless the host is
dedicated -- and uploads the results.  Prerequisite: a working ltvm.

\b
    test-agent setup --hub URL --token TOKEN   # once; the hub's operator gives you the token
    test-agent service install                 # run it in the background (systemd --user / launchd)
    test-agent status                          # what it is doing
    test-agent pause | resume                  # stop / restart taking new jobs
"""

from __future__ import annotations

import json
import logging
import re
import sys
import time
from pathlib import Path

import click
from llm_tool_common.click_group import JsonErrorGroup
from llm_tool_common.envelope import format_json, success_response
from llm_tool_common.errors import ErrorCode, ToolError
from llm_tool_common.version import version_option

from . import config as cfgmod
from . import service

TOOL_NAME = "test-agent"


def _emit(data, command: str, next_actions: list[str] | None = None) -> None:
    click.echo(format_json(success_response(data, TOOL_NAME, command, next_actions=next_actions)))


def _logging(verbose: bool = False) -> None:
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")


class Group(JsonErrorGroup):
    tool_name = TOOL_NAME


@click.group(cls=Group, help=__doc__)
@version_option(TOOL_NAME)
def main() -> None:
    pass


_BDF = re.compile(r"^[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]$")
_HOST = re.compile(r"^(?:[A-Za-z_][A-Za-z0-9_.-]{0,31}@)?[A-Za-z0-9][A-Za-z0-9.-]{0,252}$")


def _multi_host_settings(peers, vfs, no_peers, ib_subnet) -> dict:
    """The peers/vfs/ib_subnet settings setup was given, checked."""
    if no_peers:
        if peers or vfs:
            raise ToolError(ErrorCode.INVALID_INPUT, "--no-peers with --peer or --vf")
        return {"peers": {}, "vfs": []}
    out: dict = {}
    if peers:
        table: dict[str, list[str]] = {}
        for item in peers:
            host, sep, rest = item.partition("=")
            bdfs = [b.strip().lower() for b in rest.split(",") if b.strip()]
            if not sep or not _HOST.match(host) or not bdfs or not all(_BDF.match(b) for b in bdfs):
                raise ToolError(ErrorCode.INVALID_INPUT, f"--peer {item!r}: expected HOST=VF[,VF...], "
                                                         f"VF a PCI address like 0000:02:00.1")
            table.setdefault(host, [])
            table[host] += [b for b in bdfs if b not in table[host]]
        out["peers"] = table
    if vfs:
        bad = [v for v in vfs if not _BDF.match(v)]
        if bad:
            raise ToolError(ErrorCode.INVALID_INPUT, f"--vf {bad[0]!r}: not a PCI address like 0000:02:00.1")
        out["vfs"] = list(dict.fromkeys(v.lower() for v in vfs))
    if peers and not vfs and not cfgmod.load(need_hub=False).get("vfs"):
        raise ToolError(ErrorCode.INVALID_INPUT, "--peer needs this host's VFs too (--vf), for the client nodes")
    if ib_subnet:
        import ipaddress
        try:
            net = ipaddress.ip_network(ib_subnet, strict=True)
        except ValueError as e:
            raise ToolError(ErrorCode.INVALID_INPUT, f"--ib-subnet: {e}") from None
        if net.version != 4 or net.num_addresses < 8:
            raise ToolError(ErrorCode.INVALID_INPUT, "--ib-subnet: an IPv4 subnet of at least 8 addresses")
        out["ib_subnet"] = str(net)
    return out


def _peer_ltvm(host: str) -> str:
    """ltvm's version on a peer, as this user reaches it."""
    from .util import run
    r = run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, "ltvm --version"], timeout=60)
    if r.ok and r.out.strip():
        return r.out.strip().splitlines()[-1]
    return f"not working: {(r.err or r.out).strip()[-200:]}"


@main.command()
@click.option("--hub", required=True, help="the hub's address, e.g. https://hub.example.org")
@click.option("--token", envvar="TEST_AGENT_TOKEN",
              help="this host's token, from the hub's operator (or $TEST_AGENT_TOKEN, kept out of `ps`); "
                   "not needed again once saved")
@click.option("--max-jobs", type=int, help="clusters at a time, at most (default 2)")
@click.option("--dedicated/--shared", default=None, help="a test-only machine keeps no memory back for its user")
@click.option("--reserve-mb", type=int, help="memory kept free for you (default: one VM, 2560)")
@click.option("--vm-dir", help="where the agent's VM disks go (LTVM_VM_DIR; default: ltvm's own)")
@click.option("--ltvm", "ltvm_path", help="the ltvm command (default: ltvm on PATH)")
@click.option("--data-dir", help="the agent's clone, build trees and logs (default ~/.local/share/test-agent)")
@click.option("--idle-only-minutes", type=int, help="macOS: start jobs only after this long without input")
@click.option("--min-free-gb", type=int, help="disk to leave free where the VMs live, besides each cluster's 12 GB "
                                             "(default 20)")
@click.option("--local-only", is_flag=True, default=None,
              help="only configurations whose ltvm images this host already has")
@click.option("--peer", "peers", multiple=True, metavar="HOST=VF[,VF...]",
              help="multi-host clusters: run servers on HOST (an ssh destination with ltvm, reached with "
                   "your key), each with one of these InfiniBand VFs of its HCA; repeat for more hosts")
@click.option("--vf", "vfs", multiple=True, metavar="VF",
              help="multi-host clusters: a VF of this host's HCA for a client node (PCI address); repeat")
@click.option("--no-peers", is_flag=True, help="drop the multi-host settings: clusters on this host only")
@click.option("--ib-subnet", help="multi-host clusters: IPv4 subnet for the nodes' IPoIB addresses "
                                  "(default 10.199.0.0/24)")
def setup(hub, token, max_jobs, dedicated, reserve_mb, vm_dir, ltvm_path, data_dir, idle_only_minutes, min_free_gb,
          local_only, peers, vfs, no_peers, ib_subnet):
    """Save the hub, token and limits; check that ltvm and the token work."""
    from .agent import host_info, ltvm_for
    from .hub import Hub, HubError
    if not token and not cfgmod.load(need_hub=False).get("token"):
        raise ToolError(ErrorCode.AUTH_MISSING, "no token: pass --token or set TEST_AGENT_TOKEN")
    multi = _multi_host_settings(peers, vfs, no_peers, ib_subnet)
    where = cfgmod.save({"hub": hub.rstrip("/"), "token": token, "max_jobs": max_jobs, "dedicated": dedicated,
                         "reserve_mb": reserve_mb, "vm_dir": vm_dir, "ltvm": ltvm_path, "data_dir": data_dir,
                         "idle_only_minutes": idle_only_minutes, "min_free_gb": min_free_gb,
                         "foreign": False if local_only else None, **multi})
    conf = cfgmod.load(where)
    conf.data_dir.mkdir(parents=True, exist_ok=True)
    info = host_info(conf, ltvm_for(conf))
    if info["ltvm"].startswith("not working"):
        raise ToolError(ErrorCode.CONFIG_ERROR, f"ltvm does not run here: {info['ltvm']}")
    warning = None
    try:
        me = Hub(conf["hub"], conf["token"]).whoami()
    except HubError as e:
        if e.status in (401, 403):
            raise ToolError(ErrorCode.AUTH_FAILED, f"the hub did not accept the token: {e}") from None
        me, warning = {}, f"could not check the token: {e}; the agent keeps trying once it runs"
    out = {"config": str(where), "hub_host": me.get("host"), "host": info, "settings": conf.as_dict()}
    peers_seen = {h: _peer_ltvm(h) for h in sorted(conf.get("peers") or {})}
    if peers_seen:
        out["peers"] = peers_seen
        bad = [h for h, v in peers_seen.items() if v.startswith("not working")]
        if bad:
            warning = "; ".join(filter(None, [warning, f"ltvm not reachable on {', '.join(bad)}"]))
    if warning:
        out["warning"] = warning
    _emit(out, "setup", next_actions=["test-agent service install", "test-agent status"])


@main.command()
@click.option("-v", "--verbose", is_flag=True)
def run(verbose):
    """Run the agent in the foreground (what the service runs)."""
    from .agent import Agent
    _logging(verbose)
    Agent(cfgmod.load()).serve()


@main.command("run-job", hidden=True)
@click.argument("workdir", type=click.Path(exists=True, file_okay=False, path_type=Path))
def run_job(workdir):
    """One job, in its own process (the agent starts these)."""
    from .agent import ltvm_for
    from .session import Session
    _logging()
    conf = cfgmod.load()
    job = json.loads((workdir / "job.json").read_text())
    conf_d = dict(conf.raw, data_dir=str(conf.data_dir))
    result = Session(ltvm_for(conf), conf_d, job, workdir).run()
    sys.exit(0 if result["session"]["status"] == "done" else 1)


@main.command()
def status():
    """The settings, this host as the hub sees it, and the jobs here."""
    from .agent import host_info, ltvm_for
    from .hub import Hub, HubError
    conf = cfgmod.load()
    out = {"service": service.state(), "paused": (conf.data_dir / "PAUSE").exists(), "settings": conf.as_dict()}
    try:
        out["hub"] = Hub(conf["hub"], conf["token"]).whoami()
    except HubError as e:
        out["hub"] = {"error": str(e)}
    out["host"] = host_info(conf, ltvm_for(conf))
    jobs = []
    for d in sorted((conf.data_dir / "jobs").glob("*"), key=lambda p: p.stat().st_mtime, reverse=True)[:10]:
        item = {"job": d.name}
        for name in ("progress.json", "result.json"):
            try:
                data = json.loads((d / name).read_text())
            except (OSError, ValueError):
                continue
            if name == "result.json":
                s = data["session"]
                runs = data["test_runs"]
                item["result"] = {"status": s["status"], "error": s.get("error"), "config": s["config_key"],
                                  "finished": s.get("finished_at"),
                                  **{k: sum(1 for r in runs if r.get("status") == k) for k in ("PASS", "FAIL", "SKIP")}}
            else:
                item["progress"] = data
                item["progress"]["age_s"] = int(time.time() - data.get("time", 0))
        jobs.append(item)
    out["jobs"] = jobs
    out["unsent"] = len(list((conf.data_dir / "unsent").glob("job-*.json.gz")))
    _emit(out, "status")


@main.command()
def pause():
    """Take no new jobs (running ones finish)."""
    conf = cfgmod.load()
    conf.data_dir.mkdir(parents=True, exist_ok=True)
    (conf.data_dir / "PAUSE").touch()
    _emit({"paused": True}, "pause", next_actions=["test-agent resume"])


@main.command()
def resume():
    """Take jobs again."""
    conf = cfgmod.load()
    (conf.data_dir / "PAUSE").unlink(missing_ok=True)
    _emit({"paused": False}, "resume")


@main.group("service")
def service_group():
    """Run the agent in the background: systemd --user (Linux) or launchd (macOS)."""


@service_group.command("install")
def service_install():
    conf = cfgmod.load()
    _emit(service.install(conf.path, conf.data_dir / "logs"), "service install", next_actions=["test-agent status"])


@service_group.command("uninstall")
def service_uninstall():
    _emit(service.uninstall(), "service uninstall")


@service_group.command("status")
def service_status():
    _emit({"service": service.state()}, "service status")


if __name__ == "__main__":
    main()
