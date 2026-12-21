"""Talking to the hub, and checking what it sends.

A job is data, never a command: a configuration key, its ltvm plan (OS
targets, kernels, node counts), suite names and a Lustre commit.  Every
field is checked here before any of it reaches ltvm, git or a shell.
"""

from __future__ import annotations

import gzip
import json
import re
import urllib.error
import urllib.request

from . import __version__

PROTOCOL = 1

SUITE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
SHARD_RE = re.compile(r"^\d{1,3}/\d{1,3}$")
TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
CLAIM_RE = re.compile(r"^[0-9a-f]{32}$")


class HubError(Exception):
    def __init__(self, msg: str, status: int | None = None):
        super().__init__(msg)
        self.status = status


class Hub:
    def __init__(self, url: str, token: str, timeout: float = 60):
        self.url, self.token, self.timeout = url.rstrip("/"), token, timeout

    def _req(self, path: str, data: bytes, ctype: str, timeout: float | None = None) -> dict:
        req = urllib.request.Request(f"{self.url}/api/agent{path}", data=data, method="POST", headers={
            "Authorization": f"Bearer {self.token}", "Content-Type": ctype,
            "User-Agent": f"test-agent/{__version__} (protocol {PROTOCOL})"})
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                body = r.read()
        except urllib.error.HTTPError as e:
            raise HubError(f"HTTP {e.code}: {e.read()[:300].decode(errors='replace')}", e.code) from None
        except (urllib.error.URLError, OSError) as e:
            raise HubError(f"hub unreachable: {e}") from None
        try:
            out = json.loads(body or b"{}")
        except ValueError:
            raise HubError("the hub sent something that is not JSON (a login page? check the URL)") from None
        if not isinstance(out, dict):
            raise HubError("unexpected reply from the hub")
        return out

    def post(self, path: str, obj: dict) -> dict:
        return self._req(path, json.dumps(obj).encode(), "application/json")

    def upload(self, path: str, obj: dict) -> dict:
        return self._req(path, gzip.compress(json.dumps(obj).encode()), "application/gzip", timeout=600)

    # the calls
    def hello(self, info: dict, running: list[int]) -> dict:
        return self.post("/hello", {"info": info, "running": running, "protocol": PROTOCOL})

    def whoami(self) -> dict:
        return self.post("/whoami", {})

    def claim(self, caps: dict) -> dict | None:
        return self.post("/claim", {"caps": caps}).get("job")

    def heartbeat(self, job_id: int, claim: str, progress: str) -> bool:
        """False when the hub has taken the job back."""
        return not self.post(f"/jobs/{int(job_id)}/heartbeat", {"claim": claim, "progress": progress}).get("cancel")

    def release(self, job_id: int, claim: str, why: str) -> None:
        self.post(f"/jobs/{int(job_id)}/release", {"claim": claim, "why": why[:200]})

    def result(self, job_id: int, payload: dict) -> bool:
        return bool(self.upload(f"/jobs/{int(job_id)}/result", payload).get("accepted"))


def validate_job(j: dict) -> dict:
    """The job as this agent will use it; raises ValueError if anything is off."""
    def need(cond, what):
        if not cond:
            raise ValueError(f"bad job from the hub: {what}")
    need(isinstance(j, dict), "not an object")
    need(isinstance(j.get("id"), int) and j["id"] > 0, "id")
    need(isinstance(j.get("claim"), str) and CLAIM_RE.match(j["claim"]), "claim")
    row = j.get("config")
    need(isinstance(row, dict), "config")
    plan = row.get("plan")
    need(isinstance(plan, dict), "plan")
    need(isinstance(j.get("key"), str) and 0 < len(j["key"]) < 200 and j["key"] == row.get("key"), "key")
    need(j.get("mode", "baseline") == "baseline", "mode")
    need(j.get("shard") is None or (isinstance(j["shard"], str) and SHARD_RE.match(j["shard"])), "shard")
    if j.get("shard"):
        i, n = (int(x) for x in j["shard"].split("/"))
        need(0 <= i < n, "shard")
    suites = j.get("suites") or []
    need(isinstance(suites, list) and all(isinstance(s, str) and SUITE_RE.match(s) for s in suites), "suites")
    need(isinstance(j.get("commit"), str) and COMMIT_RE.match(j["commit"]), "commit")
    for k in ("server_target", "client_target"):
        need(isinstance(plan.get(k), str) and TARGET_RE.match(plan[k]), k)
    for k in ("server_kernel", "client_kernel"):
        need(plan.get(k) in (None, "") or (isinstance(plan[k], str) and TARGET_RE.match(plan[k])), k)
    need(plan.get("fstype") in ("ldiskfs", "zfs"), "fstype")
    need(plan.get("ip_family", "ipv4") in ("ipv4", "ipv6", "dual"), "ip_family")
    t = plan.get("topology")
    need(isinstance(t, dict), "topology")
    for k in ("mds_nodes", "oss_nodes", "clients", "mdts_per_mds", "osts_per_oss"):
        need(isinstance(t.get(k), int) and 0 <= t[k] <= 16, k)
    need(t["mds_nodes"] >= 1 and t["oss_nodes"] >= 1, "topology")
    plan_suites = plan.get("suites", [])
    need(isinstance(plan_suites, list) and all(isinstance(s, str) and SUITE_RE.match(s) for s in plan_suites),
         "plan suites")
    need(suites or plan_suites, "no suites")
    for k in ("test_group", "server_distro", "client_distro", "server_arch", "client_arch", "fstype", "network"):
        need(isinstance(row.get(k), str) and len(row[k]) < 100, k)
    clean_plan = {k: plan.get(k) for k in ("server_target", "client_target", "server_kernel", "client_kernel",
                                           "fstype", "ip_family", "suites")}
    clean_plan["topology"] = {k: t[k] for k in ("mds_nodes", "oss_nodes", "clients", "mdts_per_mds", "osts_per_oss")}
    clean_row = {k: row[k] for k in ("key", "test_group", "server_distro", "client_distro", "server_arch",
                                     "client_arch", "fstype", "network")}
    clean_row["plan"] = clean_plan
    return {"id": j["id"], "claim": j["claim"], "key": j["key"], "shard": j.get("shard"), "suites": suites,
            "commit": j["commit"], "config": clean_row, "round": str(j.get("round", ""))[:80]}
