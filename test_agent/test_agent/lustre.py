"""The agent's Lustre clone, the subtests a suite registers, and test-framework
output: what passed, failed and was skipped."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .util import run

RUN_TEST = re.compile(r'^\s*run_test(?:_with_stat)?\s+(\S+)\s+"((?:[^"\\]|\\.)*)"', re.M)
HEADER = re.compile(r"^== (\S+) test (\S+): (.*?) =+ \d\d:\d\d:\d\d \(\d+\)\s*$", re.M)
RESULT = re.compile(r"^(PASS|FAIL|SKIP) (\S+) \((\d+)s\)\s*$", re.M)


@dataclass
class Test:
    suite: str
    test_id: str
    description: str


# -- the clone ---------------------------------------------------------------
def ensure_commit(tree: Path, repo: str, branch: str, commit: str) -> dict:
    """Clone if needed, fetch the commit if missing, check it out; commit info."""
    def git(*a, t=3600):
        return run(["git", "-C", str(tree), *a], timeout=t)
    if not (tree / ".git").exists():
        tree.parent.mkdir(parents=True, exist_ok=True)
        r = run(["git", "clone", "-q", "--no-checkout", repo, str(tree)], timeout=7200)
        if not r.ok:
            raise RuntimeError(f"git clone {repo} failed: {r.err.strip()[-500:]}")
    if not git("cat-file", "-e", f"{commit}^{{commit}}", t=60).ok:
        git("fetch", "-q", "origin", branch)
        if not git("cat-file", "-e", f"{commit}^{{commit}}", t=60).ok:
            r = git("fetch", "-q", "origin", commit)
            if not r.ok:
                raise RuntimeError(f"commit {commit[:12]} is not in {repo}")
    if git("rev-parse", "HEAD", t=60).out.strip() != commit:
        r = git("checkout", "-q", "--force", "--detach", commit, t=900)
        if not r.ok:
            raise RuntimeError(f"git checkout {commit[:12]} failed: {(r.err or r.out).strip()[-500:]}")
    def q(*a):
        return git(*a, t=60).out.strip()
    return {"branch": branch, "commit": commit, "describe": q("describe", "--tags", "--always", commit),
            "subject": q("log", "-1", "--format=%s", commit)}


def build_tree(clone: Path, trees: Path, name: str, commit: str) -> Path:
    """A worktree of the clone for one build configuration, at commit.

    Lustre builds in its source tree, so builds for different kernels need
    trees of their own; build output from an earlier commit stays, and ltvm
    rebuilds what changed.
    """
    path = trees / name
    if not (path / ".git").exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        run(["git", "-C", str(clone), "worktree", "prune"], timeout=300)
        r = run(["git", "-C", str(clone), "worktree", "add", "--detach", str(path), commit], timeout=900)
        if not r.ok:
            raise RuntimeError(f"git worktree add {path} failed: {(r.err or r.out).strip()[-500:]}")
    elif run(["git", "-C", str(path), "rev-parse", "HEAD"]).out.strip() != commit:
        r = run(["git", "-C", str(path), "checkout", "-q", "--force", "--detach", commit], timeout=900)
        if not r.ok:
            raise RuntimeError(f"git checkout {commit[:12]} in {path} failed: {(r.err or r.out).strip()[-500:]}")
    return path


# -- subtests ------------------------------------------------------------------
def list_tests(tree: Path, suite: str, commit: str | None = None) -> list[Test]:
    """Every subtest a suite registers with run_test, in order.

    With *commit*, the script is read from that commit in the repository
    (the agent's clone has no checkout); otherwise from the working tree.
    A suite that registers none (racer, runtests, ...) is one pseudo-test
    "all" covering the whole script.
    """
    if commit:
        r = run(["git", "-C", str(tree), "show", f"{commit}:lustre/tests/{suite}.sh"], timeout=60)
        if not r.ok:
            return []
        text = r.out
    else:
        path = tree / "lustre" / "tests" / f"{suite}.sh"
        if not path.exists():
            return []
        text = path.read_text(errors="replace")
    tests, seen = [], set()
    for m in RUN_TEST.finditer(text):
        tid, desc = m.group(1), m.group(2)
        if tid in seen or "$" in tid:
            continue
        if not re.search(rf"^test_{re.escape(tid)}\s*\(\)", text, re.M):
            continue
        seen.add(tid)
        tests.append(Test(suite, tid, desc.strip(" =")))
    return tests or [Test(suite, "all", f"whole {suite} suite")]


def shard(tests: list[Test], spec: str | None) -> list[Test]:
    """Shard "I/N": the I-th of N contiguous slices (order within the suite kept)."""
    if not spec:
        return tests
    i, n = (int(x) for x in spec.split("/"))
    size = -(-len(tests) // n)
    return tests[i * size:(i + 1) * size]


# -- output ----------------------------------------------------------------------
def parse_batch(out: str, suite: str | None = None) -> tuple[dict[str, dict], str | None]:
    """Per-subtest results of a whole-suite run, in execution order.

    Returns (results, open_test): open_test started but has no result line
    (the run ended inside it).
    """
    # a suite may run parts of others (sanity-dom runs sanity and sanityn):
    # only its own subtest headers open a segment
    heads = [(m.start(), m.group(2)) for m in HEADER.finditer(out) if suite in (None, m.group(1))]
    results: dict[str, dict] = {}
    open_test = None
    for i, (pos, tid) in enumerate(heads):
        end = heads[i + 1][0] if i + 1 < len(heads) else len(out)
        seg = out[pos:end]
        res = None
        for m in RESULT.finditer(seg):
            if m.group(2) == tid:
                res = m
        if res is None:
            if i + 1 == len(heads):
                open_test = tid
            continue
        reason = None
        if res.group(1) == "SKIP":
            sm = re.search(rf"SKIP: \S+ test_{re.escape(tid)} (.*)", seg)
            reason = sm.group(1).strip() if sm else None
        elif res.group(1) == "FAIL":
            fm = re.search(r"@@@@@@ FAIL: (.*)", seg)
            reason = fm.group(1).strip()[:500] if fm else None
        results[tid] = {"status": res.group(1), "duration": float(res.group(3)), "skip_reason": reason,
                        "output": seg[: res.end()]}
    if suite:                # subtests reported without a header of their own
        nested = {m.group(2) for m in HEADER.finditer(out) if m.group(1) != suite}
        for m in RESULT.finditer(out):
            if m.group(2) not in results and m.group(2) not in nested and m.group(2) != open_test:
                results[m.group(2)] = {"status": m.group(1), "duration": float(m.group(3)), "skip_reason": None,
                                       "output": out[max(0, m.start() - 2000): m.end()]}
    return results, open_test


def parse_excepted(out: str) -> dict[str, str]:
    """Subtests the framework announces it will not run, with the reason."""
    found: dict[str, str] = {}
    for m in re.finditer(r"^(excepting tests|skipping tests SLOW=no): *(.*)$", out, re.M):
        why = "listed in ALWAYS_EXCEPT for this configuration" if m.group(1).startswith("except") \
            else "slow test, not run with SLOW=no"
        for tid in m.group(2).split():
            found.setdefault(tid, why)
    return found


def whole_status(out: str, rc: int) -> str:
    """Result of a suite that registers no subtests."""
    return "FAIL" if re.search(r"^FAIL \S+ \(", out, re.M) or rc != 0 else "PASS"
