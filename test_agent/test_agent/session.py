"""Run one hub job: create the cluster, build and mount Lustre, run the suites
the way autotest does, record every subtest, destroy the cluster.

Runs in a child process of the agent (`test-agent run-job`), which writes
progress.json while it works and result.json when it ends; SIGINT stops it
cleanly (the cluster is destroyed and the result says "aborted").
"""

from __future__ import annotations

import json
import re
import shlex
import signal
import socket
import subprocess
import time
import uuid
from pathlib import Path

from . import lustre
from .cluster import TESTS_DIR, Cluster, Ltvm, release_name, reserve_name
from .util import SSH_OPTS, clip, log, now, ssh

OUTPUT_KEEP = {"PASS": 2048, "SKIP": 1024}       # bytes of output kept per subtest; others 32 KiB


class Session:
    def __init__(self, lt: Ltvm, conf: dict, job: dict, workdir: Path):
        self.lt, self.conf, self.job, self.workdir = lt, conf, job, workdir
        self.plan = job["config"]["plan"]
        self.suites = job["suites"] or self.plan.get("suites") or job["config"].get("suites") or []
        self.runs: list[dict] = []
        self.sess: dict = {}
        self.cluster: Cluster | None = None
        self.clone = Path(conf["data_dir"]) / "lustre-release"

    # -- bookkeeping --------------------------------------------------------------
    def _write(self, name: str, obj) -> None:
        tmp = self.workdir / f".{name}.tmp"
        tmp.write_text(json.dumps(obj))
        tmp.rename(self.workdir / name)

    def progress(self, stage: str) -> None:
        done = sum(1 for r in self.runs if r["state"] == "done")
        failed = sum(1 for r in self.runs if r.get("status") == "FAIL")
        self._write("progress.json", {"stage": stage, "done": done, "tests": len(self.runs), "failed": failed,
                                      "time": time.time()})

    # -- the job ----------------------------------------------------------------------
    def run(self) -> dict:
        j, row = self.job, self.job["config"]
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.sess = {"uuid": str(uuid.uuid4()), "started_at": now(), "status": "provisioning", "error": None,
                     "config_key": row["key"], "test_group": row["test_group"],
                     "server_distro": row["server_distro"], "client_distro": row["client_distro"],
                     "arch": row["server_arch"], "fstype": row["fstype"], "network": row["network"],
                     "host": socket.gethostname(), "shard": j["shard"], "mode": "baseline",
                     "topology": self.plan["topology"], "suites": self.suites, "lustre_commit": j["commit"]}
        status, error = "done", None
        name = None
        interrupted = False

        def stop(*_):
            raise KeyboardInterrupt
        signal.signal(signal.SIGINT, stop)
        signal.signal(signal.SIGTERM, stop)
        try:
            self.progress("fetching Lustre")
            info = lustre.ensure_commit(self.clone, self.conf["lustre_repo"], self.conf.get("lustre_branch", "master"),
                                        j["commit"])
            self.sess.update(lustre_branch=info["branch"], lustre_describe=info["describe"],
                             lustre_subject=info["subject"])
            name = reserve_name(self.lt, self.conf["vm_prefix"])
            self.cluster = c = Cluster(self.lt, name, self.plan, j["commit"], self.workdir)
            log.info("job %s: %s on cluster %s, lustre %s", j["id"], row["key"], name, info["describe"])
            self.progress("provisioning")
            c.ensure_targets()
            c.create()
            self.progress("building and deploying Lustre")
            c.deploy(self.clone)
            self.sess.update(status="running", nodes=c.describe(), server_kernel=self._kernel("mds"),
                             client_kernel=self._kernel("client"))
            for suite in self.suites:
                self.run_suite(suite)
        except KeyboardInterrupt:
            status, error, interrupted = "aborted", "interrupted", True
        except Exception as e:  # noqa: BLE001 - recorded in the result
            log.exception("job %s failed", j["id"])
            status, error = "failed", f"{type(e).__name__}: {e}"[:3000]
        finally:
            signal.signal(signal.SIGINT, signal.SIG_IGN)       # finish the teardown
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            self.sess.update(status=status, error=error, finished_at=now())
            if self.cluster and self.cluster.nodes and not self.conf.get("keep_clusters"):
                self.progress("destroying the cluster")
                self.cluster.destroy()
            if name:
                release_name(self.lt, name)
        result = {"session": self.sess, "test_runs": self.runs, "interrupted": interrupted}
        self._write("result.json", result)
        log.info("job %s %s", j["id"], status)
        return result

    def _kernel(self, role: str) -> str:
        nodes = self.cluster.by_role(role)
        return nodes[0].kernel if nodes else ""

    # -- one suite, as autotest runs it --------------------------------------------
    def run_suite(self, suite: str) -> None:
        every = lustre.list_tests(self.clone, suite, self.job["commit"])
        tests = lustre.shard(every, self.job["shard"])
        if not tests:
            if not self.job["shard"]:
                log.warning("suite %s: no tests found in the tree", suite)
            return                           # a short suite has nothing for the later shards
        base = len(self.runs)
        rows = {}
        for i, t in enumerate(tests):
            r = {"suite": suite, "test_id": t.test_id, "description": t.description, "seq": base + i,
                 "state": "pending", "status": None}
            self.runs.append(r)
            rows[t.test_id] = r
        order = [t.test_id for t in tests]
        whole = order == ["all"]
        logf = self.workdir / f"{suite}.log"
        seen: set[str] = set()
        excepted: dict[str, str] = {}
        start_at = stop_at = None
        if self.job["shard"] and not whole:          # bound the slice inside the suite
            start_at = order[0] if order[0] != every[0].test_id else None
            stop_at = order[-1] if order[-1] != every[-1].test_id else None
        completed, resumes = False, 0
        log.info("suite %s: %d tests%s", suite, len(tests),
                 f", {order[0]} .. {order[-1]}" if self.job["shard"] else "")

        def store(results: dict[str, dict]) -> None:
            for tid, res in results.items():
                if tid in rows and tid not in seen:
                    seen.add(tid)
                    keep = OUTPUT_KEEP.get(res["status"], 32768)
                    rows[tid].update(state="done", status=res["status"], finished_at=now(),
                                     duration_s=res["duration"], skip_reason=res["skip_reason"],
                                     output=clip(res["output"], keep))
            self.progress(f"running {suite}")

        while True:
            out, why = self._stream(suite, start_at, stop_at, logf,
                                    None if whole else lambda part: store(lustre.parse_batch(part, suite)[0]))
            excepted.update(lustre.parse_excepted(out))
            completed = bool(re.search(rf"^== {re.escape(suite)} test complete", out, re.M))
            if whole:
                rc = re.search(r"TA_RC=(\d+)", out)
                st = "TIMEOUT" if why != "exit" else lustre.whole_status(out, int(rc.group(1)) if rc else 1)
                rows["all"].update(state="done", status=st, finished_at=now(), output=clip(out, 131072))
                seen.add("all")
                break
            results, open_test = lustre.parse_batch(out, suite)
            progressed = bool(open_test) or bool(results)
            store(results)
            last = open_test
            if open_test and open_test in rows and open_test not in seen:
                seen.add(open_test)
                rows[open_test].update(state="done", finished_at=now(),
                                       status="TIMEOUT" if why in ("stall", "timeout") else "ERROR",
                                       error=f"suite run ended ({why}) while this test was running",
                                       output=clip(out[out.rfind(f"test {open_test}:"):], 32768))
            elif results:
                last = list(results)[-1]
            if completed or not progressed:
                break
            nxt = order.index(last) + 1 if last in order else len(order)
            resumes += 1
            if nxt >= len(order) or resumes > self.conf.get("max_resumes", 40):
                break
            log.warning("suite %s stopped (%s) at %s; resuming at %s", suite, why, last, order[nxt])
            self.cluster.heal()
            start_at = order[nxt]
        for tid, r in rows.items():
            if tid in seen:
                continue
            if tid in excepted or completed:
                r.update(state="done", status="SKIP", finished_at=now(),
                         skip_reason=excepted.get(tid, "not run by the framework in this configuration"))
            else:
                r.update(state="error", status="ERROR", finished_at=now(), error="the suite run ended before this test")
        n = {k: sum(1 for r in rows.values() if r["status"] == k) for k in ("PASS", "FAIL", "SKIP")}
        log.info("suite %s: %d pass, %d fail, %d skip (%d resumes)", suite, n["PASS"], n["FAIL"], n["SKIP"], resumes)
        self.progress(f"finished {suite}")

    def _stream(self, suite: str, start_at, stop_at, logf: Path, on_progress=None) -> tuple[str, str]:
        """Run a suite on the test node, output to logf.  Returns (output, why
        it ended): exit | timeout | stall (no output) | ssh."""
        wall = self.conf.get("suite_timeout", 28800)
        stall = self.conf.get("stall_timeout", 2400)
        env = f"START_AT={shlex.quote(start_at)} " if start_at else ""
        env += f"STOP_AT={shlex.quote(stop_at)} " if stop_at else ""
        cmd = (f"cd {TESTS_DIR} && {env}timeout --signal=TERM --kill-after=60 {wall} bash {shlex.quote(suite)}.sh "
               f"2>&1; rc=$?; echo; echo TA_RC=$rc")
        node = self.cluster.test_node.name
        offset = logf.stat().st_size if logf.exists() else 0
        why = "exit"
        with open(logf, "ab") as f:
            p = subprocess.Popen(["ssh", *SSH_OPTS, node, cmd], stdout=f, stderr=subprocess.STDOUT)
            t0 = last_change = last_store = time.monotonic()
            size = offset
            try:
                while p.poll() is None:
                    time.sleep(15)
                    cur = logf.stat().st_size
                    if on_progress and cur != size and time.monotonic() - last_store > 120:
                        last_store = time.monotonic()
                        with open(logf, "rb") as part:
                            part.seek(offset)
                            on_progress(part.read().decode(errors="replace"))
                    if cur != size:
                        size, last_change = cur, time.monotonic()
                    elif time.monotonic() - last_change > stall:
                        why = "stall"
                    elif time.monotonic() - t0 > wall + 300:
                        why = "timeout"
                    if why != "exit":
                        p.kill()
                        ssh(node, f"pkill -KILL -f {shlex.quote(suite)}.sh; true", timeout=60)
                        break
            except KeyboardInterrupt:
                p.kill()
                raise
            p.wait()
        with open(logf, "rb") as f:
            f.seek(offset)
            out = f.read().decode(errors="replace")
        if why == "exit":
            m = re.search(r"TA_RC=(\d+)", out)
            if not m:
                why = "ssh"
            elif m.group(1) in ("124", "137"):
                why = "timeout"
        return out, why
