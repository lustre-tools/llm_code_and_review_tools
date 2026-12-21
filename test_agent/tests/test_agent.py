import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from test_agent import config as cfgmod
from test_agent import lustre
from test_agent.agent import room_for
from test_agent.hub import Hub, HubError, validate_job

COMMIT = "b" * 40
PLAN = {"server_target": "rocky9", "client_target": "rocky9", "fstype": "ldiskfs", "suites": ["sanity"],
        "topology": {"mds_nodes": 1, "oss_nodes": 1, "clients": 2, "mdts_per_mds": 1, "osts_per_oss": 2}}
ROW = {"key": "k/el9.7/x86_64/ldiskfs/tcp", "test_group": "review-ldiskfs", "server_distro": "RHEL 9.7",
       "client_distro": "RHEL 9.7", "server_arch": "x86_64", "client_arch": "x86_64", "fstype": "ldiskfs",
       "network": "tcp", "plan": PLAN}
JOB = {"id": 7, "claim": "c" * 32, "key": ROW["key"], "mode": "baseline", "shard": "1/3", "suites": [],
       "commit": COMMIT, "config": ROW}

OUT = """\
== sanity test 0a: create, lookup ====== 10:00:00 (1700000000)
PASS 0a (2s)
== sanity test 0b: chmod 0755 ====== 10:00:02 (1700000002)
SKIP: sanity test_0b needs two MDTs
SKIP 0b (0s)
== sanity test 1: mkdir ====== 10:00:03 (1700000003)
 sanity test_1: @@@@@@ FAIL: mkdir failed
FAIL 1 (5s)
== sanity test 2: rmdir ====== 10:00:08 (1700000008)
running...
"""


def test_parse_batch():
    res, open_test = lustre.parse_batch(OUT, "sanity")
    assert [(k, v["status"]) for k, v in res.items()] == [("0a", "PASS"), ("0b", "SKIP"), ("1", "FAIL")]
    assert res["0b"]["skip_reason"] == "needs two MDTs"
    assert res["1"]["skip_reason"] == "mkdir failed" and res["1"]["duration"] == 5.0
    assert open_test == "2"


def test_parse_excepted():
    out = "excepting tests: 42a 42b\nskipping tests SLOW=no: 64b\n"
    assert lustre.parse_excepted(out) == {"42a": "listed in ALWAYS_EXCEPT for this configuration",
                                          "42b": "listed in ALWAYS_EXCEPT for this configuration",
                                          "64b": "slow test, not run with SLOW=no"}


def test_list_tests_and_shards(tmp_path):
    d = tmp_path / "lustre" / "tests"
    d.mkdir(parents=True)
    body = "".join(f'test_{i}() {{\n true\n}}\nrun_test {i} "test {i}"\n' for i in range(10))
    (d / "s.sh").write_text(body + 'run_test $x "dynamic"\nrun_test 99 "no function"\n')
    (d / "racer.sh").write_text("echo whole\n")
    tests = lustre.list_tests(tmp_path, "s")
    assert [t.test_id for t in tests] == [str(i) for i in range(10)]
    assert [t.test_id for t in lustre.list_tests(tmp_path, "racer")] == ["all"]
    slices = [lustre.shard(tests, f"{i}/3") for i in range(3)]
    assert [len(s) for s in slices] == [4, 4, 2] and sum(slices, []) == tests


def test_validate_job_accepts_and_cleans():
    j = validate_job({**JOB, "config": {**ROW, "plan": {**PLAN, "extra": "dropped"}, "maloo_sessions": 3}})
    assert j["config"]["plan"]["topology"]["clients"] == 2 and "extra" not in j["config"]["plan"]
    assert "maloo_sessions" not in j["config"]


@pytest.mark.parametrize("patch", [
    {"suites": ["sanity;reboot"]}, {"suites": ["../../x"]}, {"commit": "HEAD"}, {"shard": "3/3"},
    {"claim": "x"}, {"id": "7"}, {"mode": "verify"}, {"key": "other"},
    {"config": {**ROW, "plan": {**PLAN, "server_target": "rocky9 --root"}}},
    {"config": {**ROW, "plan": {**PLAN, "topology": {**PLAN["topology"], "clients": 999}}}},
    {"config": {**ROW, "plan": {**PLAN, "fstype": "btrfs"}}},
])
def test_validate_job_refuses(patch):
    with pytest.raises(ValueError):
        validate_job({**JOB, **patch})


class FakeLtvm:
    def __init__(self, totals):
        self.t = totals
        self.vm = {"mem_mb": 2560, "mem_mb_zfs": 3584}
        self.env = {}

    def totals(self):
        return {"totals": self.t}

    def mem_for(self, plan):
        return self.vm["mem_mb"]


def test_room_keeps_the_reserve(tmp_path):
    conf = cfgmod.Config(cfgmod._merge(cfgmod.DEFAULTS, {"data_dir": str(tmp_path), "vm_dir": str(tmp_path),
                                                         "min_free_gb": 0}), tmp_path / "c.json")
    need = 4 * 2560
    lt = FakeLtvm({"mem_available_mb": need + 2560, "mem_used_mb": 0, "mem_budget": "x"})
    assert room_for(conf, lt, PLAN, 0, 0) is None                       # exactly a cluster + one VM free
    lt.t["mem_available_mb"] = need + 2559
    assert "reserve" in room_for(conf, lt, PLAN, 0, 0)
    conf.raw["dedicated"] = True                                        # no reserve on a dedicated host
    assert room_for(conf, lt, PLAN, 0, 0) is None
    assert "set up" in room_for(conf, lt, PLAN, 0, 2)


def test_config_file_is_private(tmp_path):
    p = cfgmod.save({"hub": "https://h", "token": "dta_secret"}, tmp_path / "c.json")
    assert os.stat(p).st_mode & 0o777 == 0o600
    c = cfgmod.load(p)
    assert c.as_dict()["token"] == "dta_secr..." and c.reserve_mb == 2560
    with pytest.raises(SystemExit):
        cfgmod.load(tmp_path / "none.json")


class Stub(BaseHTTPRequestHandler):
    replies: dict = {}
    seen: list = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("content-length", 0)))
        Stub.seen.append((self.path, self.headers.get("Authorization"), body))
        status, reply = Stub.replies.get(self.path, (404, b"{}"))
        self.send_response(status)
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *a):
        pass


@pytest.fixture
def stub():
    srv = HTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def test_hub_client(stub):
    Stub.replies = {"/api/agent/claim": (200, json.dumps({"job": JOB}).encode()),
                    "/api/agent/jobs/7/heartbeat": (200, b'{"cancel": true}'),
                    "/api/agent/whoami": (401, b'{"detail": "unknown"}'),
                    "/api/agent/hello": (200, b"<html>login</html>")}
    h = Hub(stub, "dta_t")
    assert h.claim({"archs": ["x86_64"]})["id"] == 7
    assert Stub.seen[-1][1] == "Bearer dta_t"
    assert h.heartbeat(7, JOB["claim"], "x") is False
    with pytest.raises(HubError) as e:
        h.whoami()
    assert e.value.status == 401
    with pytest.raises(HubError, match="not JSON"):
        h.hello({}, [])


def test_missing_build_container():
    from test_agent.cluster import missing_container
    out = "error: build container ltvm-build-rocky9 not found\nhint: Run: ltvm build container rocky9\n"
    assert missing_container(out) == "rocky9"
    assert missing_container("error: build container ltvm-build-x;rm not found") is None
    assert missing_container("all good") is None


# -- multi-host clusters ------------------------------------------------------------
def _multi_lt(tmp_path, peers=None, vfs=None):
    from test_agent.cluster import Ltvm
    return Ltvm("ltvm", {}, tmp_path, {"vcpus": 2, "mem_mb": 2560, "mem_mb_zfs": 3584, "disk_size": "1G",
                                       "root_size": "12G", "create_wait": 60},
                peers=peers if peers is not None else {"c1.example": ["0000:02:00.1", "0000:02:00.2"]},
                vfs=vfs if vfs is not None else ["0000:03:00.1", "0000:03:00.2"])


def test_multi_host_layout_puts_servers_on_peers(tmp_path):
    from test_agent.cluster import Cluster
    c = Cluster(_multi_lt(tmp_path), "ta1", PLAN, "a" * 40, tmp_path)
    nodes = c.layout()
    assert [(n.name, n.host) for n in nodes] == [("ta1-mds1", "c1.example"), ("ta1-oss1", "c1.example"),
                                                ("ta1-client1", ""), ("ta1-client2", "")]
    c.nodes = nodes
    assert c.test_node.host == ""


def test_vfs_are_held_per_cluster_and_given_back(tmp_path):
    from test_agent.cluster import Cluster, free_vfs, release_vfs, reserve_vfs
    lt = _multi_lt(tmp_path)
    nodes = Cluster(lt, "ta1", PLAN, "a" * 40, tmp_path).layout()
    reserve_vfs(lt, "ta1", nodes)
    assert {n.name: n.vf for n in nodes} == {"ta1-mds1": "0000:02:00.1", "ta1-oss1": "0000:02:00.2",
                                             "ta1-client1": "0000:03:00.1", "ta1-client2": "0000:03:00.2"}
    assert free_vfs(lt) == {"": [], "c1.example": []}
    with pytest.raises(RuntimeError, match="no free InfiniBand VF"):
        reserve_vfs(lt, "ta2", Cluster(lt, "ta2", PLAN, "a" * 40, tmp_path).layout())
    release_vfs(lt, "ta1")
    assert free_vfs(lt) == {"": ["0000:03:00.1", "0000:03:00.2"], "c1.example": ["0000:02:00.1", "0000:02:00.2"]}


def test_vfs_of_a_dead_job_come_back(tmp_path):
    from test_agent.cluster import Cluster, free_vfs, reserve_vfs
    lt = _multi_lt(tmp_path)
    reserve_vfs(lt, "ta1", Cluster(lt, "ta1", PLAN, "a" * 40, tmp_path).layout())
    for pid in (lt.state / "vfs").glob("*/pid"):
        pid.write_text("999999999")
    assert len(free_vfs(lt)[""]) == 2


def test_multi_host_create_passes_placement_to_ltvm(tmp_path):
    from test_agent.cluster import Cluster
    lt = _multi_lt(tmp_path)
    seen = []

    class R:
        ok, out, err, rc = True, "", "", 0

    def fake(*args, **kw):
        seen.append(list(args))
        return R()

    lt.__class__ = type("L", (lt.__class__,), {"__call__": lambda self, *a, **k: fake(*a, **k)})
    c = Cluster(lt, "ta1", PLAN, "a" * 40, tmp_path)
    c.refresh = lambda: None
    c.install_node_packages = lambda: None
    c.write_hosts = lambda: pytest.fail("ltvm writes /etc/hosts across hosts")
    c.create()
    args = seen[0]
    assert "--node-host" in args and "ta1-mds1=c1.example" in args
    assert "ta1-client1=passthrough:0000:03:00.1" in args
    assert args[args.index("--cluster-subnet") + 1] == "10.199.0.0/24"
    assert not any(a.startswith("ta1-client1=c1") for a in args)


def test_room_counts_vfs_for_multi_host(tmp_path):
    from test_agent.agent import room_for
    conf = cfgmod.Config(cfgmod._merge(cfgmod.DEFAULTS, {"data_dir": str(tmp_path), "vm_dir": str(tmp_path),
                                                         "min_free_gb": 0}), tmp_path / "c.json")
    lt = _multi_lt(tmp_path, vfs=["0000:03:00.1"])
    lt.totals = lambda: {"totals": {"mem_available_mb": 64000, "mem_used_mb": 0, "mem_budget": 1}}
    assert "VFs needed here" in room_for(conf, lt, PLAN, 0, 0)
    lt.vfs = ["0000:03:00.1", "0000:03:00.2"]
    assert room_for(conf, lt, PLAN, 0, 0) is None


def test_setup_multi_host_settings(tmp_path, monkeypatch):
    from llm_tool_common.errors import ToolError

    from test_agent.cli import _multi_host_settings
    monkeypatch.setenv("TEST_AGENT_CONFIG", str(tmp_path / "c.json"))
    got = _multi_host_settings(("c1.example=0000:02:00.1,0000:02:00.2",), ("0000:03:00.1",), False, "10.9.0.0/24")
    assert got == {"peers": {"c1.example": ["0000:02:00.1", "0000:02:00.2"]}, "vfs": ["0000:03:00.1"],
                   "ib_subnet": "10.9.0.0/24"}
    assert _multi_host_settings((), (), True, None) == {"peers": {}, "vfs": []}
    for bad in [(("c1=nope",), ("0000:03:00.1",)), (("-oProxyCommand=x=0000:02:00.1",), ("0000:03:00.1",)),
                (("c1=0000:02:00.1",), ()), ((), ("02:00.1",))]:
        with pytest.raises(ToolError):
            _multi_host_settings(bad[0], bad[1], False, None)
    with pytest.raises(ToolError):
        _multi_host_settings((), (), False, "fd00::/64")
