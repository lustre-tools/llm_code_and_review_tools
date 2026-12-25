"""lreview bench: a fixed set of reviews to measure lreview against.

Each case in benchmark/cases.json is a merged Lustre change, most with bugs
that a later commit fixed (its Fixes: trailer names the change), so
whether a review finds them can be checked.  `bench run` reviews every
case with the options given, `--reps` times, and `bench report` says
what each arm cost, how long it took, which known bugs it found, and
whether the finding that found a bug marked it (defect).

A case is reviewed in a repository holding only its own history: the
source checkout has the later fixes, and the review protocol has the
reviewer look forward in git for them.  See prepare_repos().
"""

import hashlib
import json
import os
import re
import statistics
import subprocess
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .gerrit import LocalChange, change_ref
from .telemetry import parse_review
from .validate import _MARKER_RE, MARKERS, marker, strip_prefix

CASES_PATH = Path(__file__).resolve().parent / "benchmark" / "cases.json"
GERRIT_URL = "https://review.whamcloud.com/fs/lustre-release"
RUN_FILE = "bench-run.json"
JUDGE_MODEL = "sonnet"
# What an issue in cases.json can be.  A review marks a finding with one
# of validate.MARKERS; not-real is the verdict on a finding that names
# no real problem.
ISSUE_CLASSES = ("defect", "minor", "style", "not-real")


def load_cases(path: Path = CASES_PATH) -> dict:
    data = json.loads(Path(path).read_text())
    for case in data["cases"]:
        for bug in case.get("bugs") or []:
            bug.setdefault("match", [])
            # The marker a review should give the bug: a later fix
            # means a real defect, unless the case says otherwise.
            bug.setdefault("class", "defect")
    return data


def select(cases: list, wanted: Optional[str],
           case_set: Optional[str] = None) -> list:
    """Cases named in a comma-separated list of ids, else the cases in
    `case_set` (every case when it is None or "all")."""
    if not wanted:
        if case_set in (None, "all"):
            return cases
        chosen = [c for c in cases if case_set in c.get("sets", [])]
        if not chosen:
            raise ValueError(f"no cases in set {case_set!r}")
        return chosen
    names = {w.strip() for w in wanted.split(",") if w.strip()}
    chosen = [c for c in cases if c["id"] in names]
    missing = names - {c["id"] for c in chosen}
    if missing:
        raise ValueError(f"no such case(s): {', '.join(sorted(missing))}")
    return chosen


def _git(repo: Path, *args, timeout=600, check=True):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, timeout=timeout, check=check)


def _has(repo: Path, sha: str) -> bool:
    return _git(repo, "cat-file", "-e", f"{sha}^{{commit}}",
                check=False).returncode == 0


def prepare_repos(bench_dir: Path, cases: list,
                  source: Optional[Path] = None) -> dict:
    """_prepare_repos() under a lock: two bench runs started together
    would otherwise create the same case repository at once."""
    import fcntl
    bench_dir.mkdir(parents=True, exist_ok=True)
    with open(bench_dir / ".prepare.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _prepare_repos(bench_dir, cases, source)


def _prepare_repos(bench_dir: Path, cases: list,
                   source: Optional[Path] = None) -> dict:
    """One repository per case, holding that case's commit and its
    history and nothing later; returns {case id: repository}.

    The commits are fetched by SHA, from the source checkout when it
    has them, else from the change's Gerrit ref, into a bare store
    with no refs, which every case repository borrows objects from.
    A case repository has no refs either: its review worktree's HEAD
    is the only commit git log --all can reach, so no reviewer sees
    another case's newer history (where an older case's fix can be).
    """
    store = bench_dir / "store.git"
    if not (store / "objects").is_dir():
        store.mkdir(parents=True, exist_ok=True)
        _git(store, "init", "-q", "--bare")
        # Keep the fetched commits: they are reachable from no ref.
        _git(store, "config", "gc.auto", "0")
        _git(store, "config", "gc.pruneExpire", "never")
    for case in cases:
        sha = case["sha"]
        if _has(store, sha):
            continue
        if source is not None and _git(source, "cat-file", "-e",
                                       f"{sha}^{{commit}}",
                                       check=False).returncode == 0:
            _git(store, "fetch", "-q", "--no-tags", str(source), sha)
        else:
            _git(store, "fetch", "-q", "--no-tags", GERRIT_URL,
                 change_ref(case["change"], case["patchset"]))
        if not _has(store, sha):
            raise RuntimeError(f"case {case['id']}: {sha} not fetched")
    (store / "FETCH_HEAD").unlink(missing_ok=True)
    repos = {}
    for case in cases:
        repo = bench_dir / "repos" / case["id"]
        if not (repo / ".git").is_dir():
            repo.mkdir(parents=True, exist_ok=True)
            _git(repo, "init", "-q")
            (repo / ".git" / "objects" / "info" / "alternates").write_text(
                str((store / "objects").resolve()) + "\n")
            _git(repo, "config", "gc.auto", "0")
            _git(repo, "config", "user.email", "lreview-bench@invalid")
            _git(repo, "config", "user.name", "lreview bench")
        repos[case["id"]] = repo
    return repos


# What a review would use to read Gerrit or JIRA.  A merged change's
# Gerrit page lists the later fixes among its related changes, and its
# ticket can carry them too, so bench reviews run without them.
OFFLINE_COMMANDS = ("curl", "wget", "gerrit", "gerrit-cli", "gc", "jira",
                    "http", "https")
OFFLINE_SHIM = """#!/bin/sh
echo "$(basename "$0"): network access is disabled for this review" >&2
exit 7
"""


def offline_env(bench_dir: Path) -> dict:
    """PATH with commands that fail as if the network were down ahead of
    the real ones, for the agent's tools; the agent's own connection to
    its model is untouched."""
    shims = bench_dir / "offline-bin"
    shims.mkdir(parents=True, exist_ok=True)
    for name in OFFLINE_COMMANDS:
        path = shims / name
        if not path.exists() or path.read_text() != OFFLINE_SHIM:
            path.write_text(OFFLINE_SHIM)
            path.chmod(0o755)
    return {"PATH": f"{shims}{os.pathsep}{os.environ.get('PATH', '')}"}


def offline_rules() -> tuple:
    """cursor's offline rules: (allow, deny).

    The PATH shims do not reach cursor's shell, which starts a login
    shell and rebuilds PATH. Its web fetch and web search tools also
    run under --force. So cursor runs offline without --force: every
    shell command is allowed but the network ones, and the web tools,
    which no rule allows, are rejected."""
    return (["Shell(*)"],
            [f"Shell({name}:*)" for name in OFFLINE_COMMANDS])


def agy_offline_rules() -> list:
    """agy permissions.deny rules for --offline (paired with .agents/hooks.json)."""
    return (["read_url(*)", "execute_url(*)", "download_url(*)", "mcp(*)"]
            + [f"command({name})" for name in OFFLINE_COMMANDS])


def bench_change(case: dict) -> LocalChange:
    return LocalChange(ref_name=f"bench-{case['id']}", sha=case["sha"],
                       subject=case["subject"],
                       change_id=case.get("change_id"))


def environment(config, cases_path: Path = CASES_PATH) -> dict:
    """What a bench run ran with, for comparing runs made apart."""
    from llm_tool_common.version import repo_version

    from .prompts import _git_out

    def version(cmd):
        try:
            return subprocess.run(cmd, capture_output=True, text=True,
                                  timeout=30).stdout.strip() or None
        except (OSError, subprocess.TimeoutExpired):
            return None
    return {
        "lreview": repo_version("lreview"),
        "agent": config.agent,
        "agent_version": version([config.agent, "--version"]),
        "model": config.model, "effort": config.effort, "mode": config.mode,
        "lean": config.lean, "preload": config.preload,
        "lenses": config.lenses, "lens_plan": config.lens_plan,
        "lens_model": config.lens_model,
        "lens_effort": config.lens_effort,
        "offline": "offline-bin" in config.env.get("PATH", ""),
        "agent_args": config.agent_args,
        "prompts_rev": _git_out(config.prompts_dir, "rev-parse", "HEAD"),
        "cases_file": str(cases_path),
        "cases_sha": (hashlib.sha256(Path(cases_path).read_bytes())
                      .hexdigest()[:12] if Path(cases_path).exists()
                      else None),
    }


def run_bench(config_for, cases: list, label_dir: Path, reps: int,
              repos: dict, jobs: int = 4, log=print,
              cases_path: Path = CASES_PATH) -> None:
    """Review every case `reps` times; rep k's results go to
    label_dir/rep<k>.  config_for(results_dir, repo) gives the
    BatchConfig for one case; each case runs as its own batch, in its
    own repository, `jobs` at a time."""
    from concurrent.futures import ThreadPoolExecutor
    from .runner import kill_running_reviews, run_batch
    label_dir.mkdir(parents=True, exist_ok=True)
    meta_path = label_dir / RUN_FILE
    meta = (json.loads(meta_path.read_text()) if meta_path.exists()
            else {"started": datetime.now(timezone.utc).isoformat(
                timespec="seconds"), "reps": []})
    for _ in range(reps):
        rep = len(meta["reps"]) + 1
        results_dir = label_dir / f"rep{rep}"
        config = config_for(results_dir, repos[cases[0]["id"]])
        meta.setdefault("environment", environment(config, cases_path))
        meta["cases"] = sorted(set(meta.get("cases", []))
                               | {c["id"] for c in cases})
        log(f"bench rep {rep}: {len(cases)} case(s) -> {results_dir}")
        started = time.time()
        pool = ThreadPoolExecutor(max_workers=jobs)
        try:
            futures = [pool.submit(run_batch,
                                   config_for(results_dir, repos[c["id"]]),
                                   [bench_change(c)]) for c in cases]
            for future in futures:
                future.result()
        except KeyboardInterrupt:
            kill_running_reviews()
            pool.shutdown(wait=True, cancel_futures=True)
            raise
        pool.shutdown(wait=True)
        meta["reps"].append({"rep": rep, "dir": results_dir.name,
                             "cases": [c["id"] for c in cases],
                             "wall_s": round(time.time() - started)})
        meta_path.write_text(json.dumps(meta, indent=1))


# -- scoring ---------------------------------------------------------

def _findings(results_dir: Path, case_id: str):
    """The review's findings as a list of strings, or None when the
    case was not reviewed there; [] for a clean review."""
    spec = None
    for path in results_dir.glob(f"gerrit-review-bench-{case_id}_*.json"):
        spec = json.loads(path.read_text())
    if spec is None:
        metas = list(results_dir.glob(
            f"review-metadata-bench-{case_id}_*.json"))
        return [] if metas else None
    out = []
    if spec.get("message"):
        out.append(f"[overall] {spec['message']}")
    comments = spec.get("comments") or {}
    for path, items in (comments.items() if isinstance(comments, dict)
                        else []):
        for item in items:
            out.append(f"[{path}:{item.get('line')}] {item.get('message', '')}")
    return out


def leaked(log: Path, case: dict) -> list:
    """The case's later fixes that appear in what the review's tools
    returned: the reviewer saw the answer.  The bench repository is
    built so that this stays empty."""
    marks = set()
    for bug in case.get("bugs") or []:
        if bug.get("fix_sha"):
            marks.add(bug["fix_sha"][:10])
        # A fix can reuse the change's own subject; then the subject
        # marks nothing but the commit under review.
        if bug.get("fix_subject") and bug["fix_subject"] != case.get("subject"):
            marks.add(bug["fix_subject"])
    seen = set()
    if not marks:
        return []
    with open(log, errors="replace") as handle:
        for line in handle:
            if '"tool_result"' not in line and '"tool_info"' not in line:
                continue
            for mark in marks:
                if mark in line:
                    seen.add(mark)
    return sorted(seen)


def _log_for(results_dir: Path, case_id: str) -> Optional[Path]:
    logs = sorted(results_dir.glob(f"kreview-bench-{case_id}_*.log"))
    return logs[-1] if logs else None


def regex_matches(bug: dict, findings: list) -> list:
    """Indexes of the findings matching every pattern of any one of the
    bug's match sets."""
    return [idx for idx, text in enumerate(findings)
            if any(all(re.search(p, text, re.I | re.S) for p in patterns)
                   for patterns in bug.get("match") or [])]


def regex_found(bug: dict, findings: list) -> Optional[int]:
    """Index of the first matching finding, or None."""
    hits = regex_matches(bug, findings)
    return hits[0] if hits else None


def is_defect(finding: str) -> bool:
    """Whether a finding from _findings() is marked (defect).  The
    overall message is no finding of its own."""
    if finding.startswith("[overall]"):
        return False
    _, _, message = finding.partition("] ")
    return marker(message) == "defect"


def _defect_index(findings: list, index) -> bool:
    """Whether the judge's finding index names a (defect) finding."""
    try:
        index = int(index)
    except (TypeError, ValueError):
        return False
    return 0 <= index < len(findings) and is_defect(findings[index])


def _judge_prompt(case: dict, bug: dict, findings: list) -> str:
    listing = "\n\n".join(f"#{i}: {f}" for i, f in enumerate(findings))
    return (
        "You are grading an automated code review against a known bug.\n\n"
        f"Change under review: {case['subject']}\n\n"
        f"Known bug (fixed later by {bug.get('fix_subject', 'a later commit')}):"
        f"\n{bug['summary']}\nLocations: {', '.join(bug.get('locations', []))}"
        f"\n\nThe review's findings:\n\n{listing}\n\n"
        "Did any single finding identify this bug: the same defect at the "
        "same place, with the right mechanism or consequence? A finding "
        "that only touches the same code for another reason does not "
        "count. Reply with JSON only: {\"found\": true|false, "
        "\"finding\": <index or null>, \"why\": \"<one sentence>\"}")


def llm_found(case: dict, bug: dict, findings: list,
              model: str = JUDGE_MODEL) -> dict:
    from .agents import LEAN_CLAUDE_ENV
    if not findings:
        return {"found": False, "finding": None, "why": "no findings"}
    env = dict(os.environ, **LEAN_CLAUDE_ENV)
    result = subprocess.run(
        ["claude", "-p", _judge_prompt(case, bug, findings), "--model", model,
         "--tools", "", "--strict-mcp-config", "--disable-slash-commands",
         "--output-format", "json"],
        capture_output=True, text=True, timeout=600, env=env,
        stdin=subprocess.DEVNULL)
    try:
        text = json.loads(result.stdout).get("result", "")
        # The judge sometimes corrects itself and prints a second JSON
        # object; the last one is its verdict.
        objects = re.findall(r"\{[^{}]*\"found\"[^{}]*\}", text)
        verdict = json.loads(objects[-1] if objects else
                             re.search(r"\{.*\}", text, re.S).group(0))
        return {"found": bool(verdict.get("found")),
                "finding": verdict.get("finding"),
                "why": verdict.get("why", "")}
    except (ValueError, AttributeError, IndexError):
        return {"found": None, "finding": None,
                "why": f"judge failed: {result.stderr[-200:]}"}


def issues_key(case: dict) -> str:
    """A digest of the case's issue list: an assignment made against
    another list is stale."""
    issues = [[b["id"], b["summary"], b.get("locations", [])]
              for b in case.get("bugs") or []]
    return hashlib.sha256(json.dumps(issues).encode()).hexdigest()[:16]


def _unmarked(finding: str) -> str:
    """The finding without its marker: the judge assigns by content,
    and the marker is what the bench measures."""
    where, _, message = finding.partition("] ")
    text = _MARKER_RE.sub("", strip_prefix(message), count=1).lstrip()
    return f"{where}] {text}"


def _assign_prompt(case: dict, findings: list) -> str:
    issues = "\n\n".join(
        f"{b['id']}: {b['summary']}\nLocations: "
        f"{', '.join(b.get('locations', [])) or '-'}"
        for b in case.get("bugs") or [])
    listing = "\n\n".join(f"#{i}: {_unmarked(f)}"
                          for i, f in enumerate(findings))
    return (
        "You are grading an automated code review against the known "
        "issues of a change.\n\n"
        f"Change under review: {case['subject']}\n\n"
        f"Known issues:\n\n{issues}\n\n"
        f"The review's findings:\n\n{listing}\n\n"
        "Assign each finding to the one known issue it raises: the same "
        "problem at the same place, with the right mechanism or "
        "consequence. A finding that only touches the same code for "
        "another reason raises no known issue: assign it null. Reply "
        "with JSON only: {\"assign\": {\"<finding index>\": "
        "\"<issue id>\" | null, ...}}, with one entry for every finding.")


def parse_assignment(text: str, case: dict, count: int) -> Optional[list]:
    """The judge's issue id (or None) for each of `count` findings, or
    None when the reply is not a complete, valid assignment."""
    ids = {b["id"] for b in case.get("bugs") or []}
    # The judge sometimes corrects itself: its last object counts.
    objects = re.findall(r"\{\s*\"assign\"\s*:\s*\{[^{}]*\}\s*\}", text)
    if not objects:
        return None
    try:
        given = json.loads(objects[-1])["assign"]
    except ValueError:
        return None
    out = []
    for idx in range(count):
        issue = given.get(str(idx), "")
        if issue is not None and issue not in ids:
            return None
        out.append(issue)
    return out


def llm_assign(case: dict, findings: list,
               model: str = JUDGE_MODEL) -> Optional[list]:
    """One judge call for a review: the issue of each finding, or None
    when the call failed."""
    from .agents import LEAN_CLAUDE_ENV
    if not findings:
        return []
    if not case.get("bugs"):
        return [None] * len(findings)
    env = dict(os.environ, **LEAN_CLAUDE_ENV)
    result = subprocess.run(
        ["claude", "-p", _assign_prompt(case, findings), "--model", model,
         "--tools", "", "--strict-mcp-config", "--disable-slash-commands",
         "--output-format", "json"],
        capture_output=True, text=True, timeout=600, env=env,
        stdin=subprocess.DEVNULL)
    try:
        text = json.loads(result.stdout).get("result", "")
    except ValueError:
        return None
    return parse_assignment(text, case, len(findings))


def _assignable(findings: list) -> list:
    """The findings of a review that get an issue: the overall message
    is no finding of its own."""
    return [f for f in findings if not f.startswith("[overall]")]


def _assign_rows(rep_dir: Path, rows: list, by_id: dict,
                 judge_jobs: int) -> None:
    """Assign each finding of each row to an issue, through the cache
    in rep_dir/assign.json, and set the judge verdicts from that.  A
    row whose call failed gets no verdicts: it is asked again next
    time, and summarize() leaves it out."""
    from concurrent.futures import ThreadPoolExecutor
    cache_path = rep_dir / "assign.json"
    cache = (json.loads(cache_path.read_text())
             if cache_path.exists() else {})
    asks = {}
    for row in rows:
        findings = row["_findings"]
        if findings is None:
            continue
        case = by_id[row["case"]]
        key = hashlib.sha256(json.dumps(
            [issues_key(case), findings]).encode()).hexdigest()[:16]
        row["_key"] = key
        if key not in cache:
            asks[key] = (case, findings)
    if asks:
        with ThreadPoolExecutor(judge_jobs) as pool:
            answers = pool.map(lambda a: llm_assign(*a), asks.values())
            for key, answer in zip(asks, answers):
                if answer is not None:
                    cache[key] = answer
        cache_path.write_text(json.dumps(cache, indent=1))
    for row in rows:
        findings = row.pop("_findings")
        key = row.pop("_key", None)
        if key is None or key not in cache:
            continue
        issues = cache[key]
        row["assigned"] = [[issue, marker(f.partition("] ")[2])]
                           for issue, f in zip(issues, findings)]
        for bug, verdict in row["bugs"].items():
            hits = [i for i, issue in enumerate(issues) if issue == bug]
            verdict["judge"] = bool(hits)
            verdict["judge_defect"] = any(is_defect(findings[i])
                                          for i in hits)


def score(label_dir: Path, cases: list, judge: bool = False,
          judge_jobs: int = 6, assign: bool = False) -> dict:
    """Per rep and case: telemetry and which known bugs were found.
    LLM verdicts are asked `judge_jobs` at a time and cached in each
    rep directory.

    With `assign`, one judge call for each review assigns each finding
    to one issue or to none, and the judge verdicts come from that
    assignment: read them with summarize(..., judge=True)."""
    if assign:
        judge = False
    from concurrent.futures import ThreadPoolExecutor
    by_id = {c["id"]: c for c in cases}
    reps = []
    for rep_dir in sorted(label_dir.glob("rep*"),
                          key=lambda p: int(p.name[3:] or 0)):
        cache_path = rep_dir / "judge.json"
        cache = (json.loads(cache_path.read_text())
                 if cache_path.exists() else {})
        rows, asks = [], []
        for case_id, case in by_id.items():
            findings = _findings(rep_dir, case_id)
            log = _log_for(rep_dir, case_id)
            if findings is None and log is None:
                continue
            row = {"case": case_id, "complete": findings is not None,
                   "findings": len(findings or []) - (
                       1 if findings and findings[0].startswith("[overall]")
                       else 0),
                   "defects": sum(map(is_defect, findings or [])),
                   "bugs": {}}
            if log is not None:
                row["leaked"] = leaked(log, case)
                summary = parse_review(log).summary()
                wall = summary["wall_s"]
                saved = log.with_suffix(".telemetry.json")
                if not wall and saved.exists():
                    # codex logs carry no timestamps; lreview timed it
                    wall = (json.loads(saved.read_text()).get("run") or {}
                            ).get("duration_s") or 0
                tokens = summary["tokens"]
                row.update(cost=summary["cost_usd"], wall=wall,
                           calls=summary["main_calls"],
                           peak=summary["peak_context"],
                           output=tokens["output"],
                           tokens=sum(v or 0 for k, v in tokens.items()
                                      if k != "thinking"),
                           plan_pct=summary.get("plan_pct_est"))
            for bug in case.get("bugs") or []:
                hits = regex_matches(bug, findings or [])
                # Tagged: a finding that found the bug marked it
                # (defect).  Only a bug whose class is defect has the
                # tag to lose.
                verdict = {"regex": bool(hits),
                           "class": bug.get("class", "defect"),
                           "preexisting": bool(bug.get("preexisting")),
                           "regex_defect": any(is_defect(findings[i])
                                               for i in hits)}
                if judge and findings is not None:
                    verdict["findings"] = findings
                    key = hashlib.sha256(json.dumps(
                        [bug["summary"], findings]).encode()).hexdigest()[:16]
                    if key not in cache:
                        asks.append((key, case, bug, findings))
                    verdict["key"] = key
                row["bugs"][bug["id"]] = verdict
            if assign:
                row["_findings"] = (None if findings is None
                                    else _assignable(findings))
            rows.append(row)
        if asks:
            with ThreadPoolExecutor(judge_jobs) as pool:
                answers = pool.map(lambda a: llm_found(a[1], a[2], a[3]), asks)
                failed = {}
                for (key, *_), answer in zip(asks, answers):
                    # A failed call is asked again next time, not kept.
                    if answer.get("found") is None:
                        failed[key] = answer
                    else:
                        cache[key] = answer
            cache_path.write_text(json.dumps(cache, indent=1))
            cache = {**cache, **failed}
        for row in rows:
            for verdict in row["bugs"].values():
                key = verdict.pop("key", None)
                findings = verdict.pop("findings", None)
                if key is not None:
                    verdict["judge"] = cache[key]["found"]
                    verdict["why"] = cache[key]["why"]
                    verdict["judge_defect"] = bool(
                        cache[key]["found"] and _defect_index(
                            findings, cache[key].get("finding")))
        if assign:
            _assign_rows(rep_dir, rows, by_id, judge_jobs)
        reps.append({"rep": rep_dir.name, "rows": rows})
    return {"label": label_dir.name, "reps": reps, "assign": assign}


def _found(verdict: dict, judge: bool, tagged: bool = False) -> bool:
    """Whether the review found the bug; with `tagged`, found it with a
    finding marked (defect)."""
    if tagged:
        return bool(verdict.get("judge_defect" if judge
                                else "regex_defect"))
    return bool(verdict.get("judge") if judge else verdict.get("regex"))


def _expects_defect(verdict: dict) -> bool:
    """Whether the bug counts in recall and tagged: a defect that the
    change brought in.  The review protocol puts a pre-existing bug in
    the overall message, so a review may leave it out."""
    return (verdict.get("class", "defect") == "defect"
            and not verdict.get("preexisting"))


def summarize(scored: dict, judge: bool = False) -> dict:
    rows = [r for rep in scored["reps"] for r in rep["rows"]]
    # Means over finished reviews: a running or failed one has spent
    # only part of what a review costs.
    done = [r for r in rows if "wall" in r and r["complete"]]
    # A review that saw a later fix says nothing about finding the bug
    bugs = [(r["case"], b, v) for r in rows
            if r["complete"] and not r.get("leaked")
            for b, v in r["bugs"].items()]
    # A verdict the judge failed to give is not a miss: leave it out.
    unjudged = [x for x in bugs if judge and x[2].get("judge") is None]
    every = [x for x in bugs if x not in unjudged]
    # Recall counts the known defects only.  A bug of another class
    # (minor...) is there to test the marker: see `others` below.
    bugs = defects = [x for x in every if _expects_defect(x[2])]
    union = defaultdict(bool)
    for case, bug, verdict in bugs:
        union[(case, bug)] |= _found(verdict, judge)

    # A found defect that no finding marked (defect): a reader who
    # acts on (defect) findings only would pass it by.
    untagged = sorted({f"{case}/{bug}" for case, bug, v in defects
                       if _found(v, judge) and not _found(v, judge, True)})
    # A found bug of another class that a finding marked (defect): the
    # reader acts on it, and --validate spends a VM run on it.
    # A not-real issue counts in the false alarms, and a pre-existing
    # defect in precision only.
    others = [x for x in every
              if x[2].get("class", "defect") not in ("defect", "not-real")
              and _found(x[2], judge)]
    overmarked = sorted({f"{case}/{bug}" for case, bug, v in others
                         if _found(v, judge, True)})
    complete = [r for r in rows if r["complete"]]

    def mean(key):
        vals = [r[key] for r in done if r.get(key) is not None]
        return round(statistics.mean(vals), 3) if vals else None
    return {
        "label": scored["label"],
        "reviews": len(rows),
        "incomplete": sum(1 for r in rows if not r["complete"]),
        "cost_mean": mean("cost"), "wall_mean": mean("wall"),
        "calls_mean": mean("calls"), "peak_mean": mean("peak"),
        "output_mean": mean("output"),
        "tokens_mean": mean("tokens"),
        "plan_pct_mean": mean("plan_pct"),
        "findings_mean": (round(statistics.mean(r["findings"] for r in rows
                                                if r["complete"]), 2)
                          if any(r["complete"] for r in rows) else None),
        "defects_mean": (round(statistics.mean(r.get("defects", 0)
                                               for r in complete), 2)
                         if complete else None),
        "bugs_found": sum(_found(v, judge) for _, _, v in bugs),
        "bug_chances": len(bugs),
        "defects_tagged": sum(_found(v, judge, True) for _, _, v in defects),
        "defects_found": sum(_found(v, judge) for _, _, v in defects),
        "defect_chances": len(defects),
        "untagged": untagged,
        "others_overmarked": sum(_found(v, judge, True)
                                 for _, _, v in others),
        "others_found": len(others),
        "overmarked": overmarked,
        "bugs_found_any_rep": sum(union.values()),
        "bugs_known": len(union),
        "leaked": sum(1 for r in rows if r.get("leaked")),
        "unjudged": len(unjudged),
        **_assignment_summary(rows),
    }


def _assignment_summary(rows: list) -> dict:
    """What the assignment of findings to issues says, over finished,
    non-leaked reviews with an assignment (bench report --assign).

    unknown: findings with no issue.  false_alarms: findings on a
    not-real issue.  precision: (defect) findings on a defect issue,
    over (defect) findings on any issue.  matrix: {issue class: {marker:
    findings}}, with "unknown" for findings with no issue."""
    assigned = [r for r in rows if "assigned" in r and r["complete"]
                and not r.get("leaked")]
    if not assigned:
        return {}
    matrix = defaultdict(lambda: defaultdict(int))
    for row in assigned:
        for issue, mark in row["assigned"]:
            kind = (row["bugs"][issue]["class"] if issue in row["bugs"]
                    else "unknown")
            matrix[kind][mark] += 1
    total = sum(sum(m.values()) for m in matrix.values())
    defect_marked = sum(m.get("defect", 0) for k, m in matrix.items()
                        if k != "unknown")
    return {
        "assigned_reviews": len(assigned),
        "assigned_findings": total,
        "unknown": sum(matrix["unknown"].values()),
        "false_alarms": sum(matrix["not-real"].values()),
        "precision": [matrix["defect"].get("defect", 0), defect_marked],
        "matrix": {k: dict(m) for k, m in matrix.items() if m},
    }


def unknown_findings(label_dir: Path, scored: dict) -> list:
    """The findings that the assignment gave no issue, from finished,
    non-leaked reviews: [{case, rep, finding}]."""
    out = []
    for rep in scored["reps"]:
        for row in rep["rows"]:
            if (not row["complete"] or row.get("leaked")
                    or "assigned" not in row):
                continue
            findings = _assignable(_findings(label_dir / rep["rep"],
                                             row["case"]) or [])
            for (issue, _), finding in zip(row["assigned"], findings):
                if issue is None:
                    out.append({"case": row["case"], "rep": rep["rep"],
                                "finding": finding})
    return out


ADJUDICATE_MODEL = "opus"
ADJUDICATE_TOOLS = ("Read", "Grep", "Glob", "Bash(git log:*)",
                    "Bash(git show:*)", "Bash(git blame:*)",
                    "Bash(git grep:*)")


def _adjudicate_prompt(case: dict, findings: list,
                       history: Optional[Path]) -> str:
    known = "\n".join(f"- {b['id']} ({b.get('class', 'defect')}): "
                       f"{b['summary']}" for b in case.get("bugs") or [])
    listing = "\n\n".join(f"#{i}: {f}" for i, f in enumerate(findings))
    later = (f"The repository {history} holds the later history. Read it "
             f"with `git -C {history} log {case['sha']}..` and `git -C "
             f"{history} show`, to find a later fix of an issue."
             if history else "The later history is not available.")
    return (
        "You are building the source of truth for a code review "
        "benchmark. The current directory is a checkout of this commit:"
        f"\n\n{case['subject']} ({case['sha']})\n\n"
        f"The case already lists these issues:\n{known or '- none'}\n\n"
        "Automated reviews raised the findings below, which match none "
        "of the listed issues. Group them into distinct issues. Verify "
        "each issue in the code at this commit. Try to prove it wrong. "
        "Give each one of these classes: defect (a real bug: a new "
        "failure condition with a concrete path to reach it), minor (a "
        "real issue that is no defect yet), style (style, typo or a "
        "commit message issue, with no hidden code defect), or not-real "
        "(the claim is false). If a finding is in fact one of the listed "
        f"issues, give that issue's id in \"same_as\". {later}\n\n"
        f"Findings:\n\n{listing}\n\n"
        "Reply with JSON only: {\"issues\": [{\"id\": \"<short "
        "kebab-case id>\", \"summary\": \"<what is wrong and its "
        "effect>\", \"locations\": [\"<path:line>\"], \"class\": "
        "\"defect|minor|style|not-real\", \"evidence\": \"<path:line "
        "facts that decide the class>\", \"fix_sha\": \"<later fix or "
        "null>\", \"same_as\": \"<listed issue id or null>\", "
        "\"findings\": [<finding indexes>]}]}. Every finding index "
        "goes in exactly one issue.")


def parse_proposals(text: str, count: int) -> Optional[list]:
    """The verifier's issues, or None when the reply is not valid: each
    issue needs a known class, and each finding one issue."""
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end < start:
        return None
    try:
        issues = json.loads(text[start:end + 1])["issues"]
    except (ValueError, KeyError, TypeError):
        return None
    seen = []
    for issue in issues:
        if not isinstance(issue, dict) or issue.get("class") \
                not in ISSUE_CLASSES or not issue.get("id"):
            return None
        seen += issue.get("findings") or []
    if sorted(seen) != list(range(count)):
        return None
    return issues


def verify_unknowns(case: dict, findings: list, worktree: Path,
                    history: Optional[Path] = None,
                    model: str = ADJUDICATE_MODEL) -> dict:
    """One verifier session for a case's unknown findings, in a
    checkout of the case commit: {"issues": [...]} or {"error": ...}."""
    from .agents import LEAN_CLAUDE_ENV
    tools = list(ADJUDICATE_TOOLS)
    if history:
        tools += [f"Bash(git -C {history} log:*)",
                  f"Bash(git -C {history} show:*)"]
    env = dict(os.environ, **LEAN_CLAUDE_ENV)
    result = subprocess.run(
        ["claude", "-p", _adjudicate_prompt(case, findings, history),
         "--model", model, "--tools", "Read,Grep,Glob,Bash",
         "--allowedTools", ",".join(tools), "--strict-mcp-config",
         "--disable-slash-commands", "--output-format", "json"],
        capture_output=True, text=True, timeout=3600, env=env,
        cwd=worktree, stdin=subprocess.DEVNULL)
    try:
        text = json.loads(result.stdout).get("result", "")
    except ValueError:
        return {"error": f"verifier failed: {result.stderr[-300:]}"}
    issues = parse_proposals(text, len(findings))
    if issues is None:
        return {"error": "verifier reply is not a valid issue list",
                "reply": text[-2000:]}
    return {"issues": issues}


def adjudicate(unknowns: list, cases: list, repos: dict, out: Path,
               worktrees_dir: Path, history: Optional[Path] = None,
               jobs: int = 2, verify=verify_unknowns,
               meta: Optional[dict] = None) -> dict:
    """Verify each case's unknown findings and write the proposed issue
    entries to `out` for a person to review.  It never edits the case
    file.  Returns what it wrote."""
    from concurrent.futures import ThreadPoolExecutor
    by_case = defaultdict(list)
    for u in unknowns:
        by_case[u["case"]].append(u["finding"])
    by_id = {c["id"]: c for c in cases}

    def one(case_id):
        case = by_id[case_id]
        dest = worktrees_dir / f"adjudicate_{case_id}.{os.getpid()}"
        _git(repos[case_id], "worktree", "add", "-q", "--detach",
             str(dest), case["sha"])
        try:
            return verify(case, by_case[case_id], dest, history)
        finally:
            _git(repos[case_id], "worktree", "remove", "--force",
                 str(dest), check=False)

    worktrees_dir.mkdir(parents=True, exist_ok=True)
    ids = sorted(by_case)
    with ThreadPoolExecutor(jobs) as pool:
        results = dict(zip(ids, pool.map(one, ids)))
    written = {**(meta or {}), "cases": {
        case_id: {"findings": by_case[case_id], **results[case_id]}
        for case_id in ids}}
    out.write_text(json.dumps(written, indent=1) + "\n")
    return written


def _cost_cell(s: dict) -> str:
    if s["cost_mean"] is not None:
        return "$%.2f" % s["cost_mean"]
    if s.get("plan_pct_mean") is not None:
        return "%.3f%%p" % s["plan_pct_mean"]
    return "-"


def bug_rates(scoreds: list, judge: bool = False,
              tagged: bool = False, every: bool = False) -> dict:
    """{(case, bug): {arm: [found, reviews]}} over every non-leaked,
    finished review, for the bugs whose class is defect (with `every`,
    all known bugs).  With `tagged`, found with a finding marked
    (defect)."""
    rates = {}
    for scored in scoreds:
        for rep in scored["reps"]:
            for row in rep["rows"]:
                if not row["complete"] or row.get("leaked"):
                    continue
                for bug, verdict in row["bugs"].items():
                    if judge and verdict.get("judge") is None:
                        continue
                    if not every and not _expects_defect(verdict):
                        continue
                    cell = rates.setdefault((row["case"], bug), {}).setdefault(
                        scored["label"], [0, 0])
                    cell[0] += _found(verdict, judge, tagged)
                    cell[1] += 1
    return rates


def render_bugs(scoreds: list, judge: bool = False) -> str:
    """found/reviews per bug and arm; "(k untagged)" when k of the
    reviews that found a defect did not mark it (defect)."""
    rates = bug_rates(scoreds, judge, every=True)
    tagged = bug_rates(scoreds, judge, tagged=True)
    labels = [s["label"] for s in scoreds]
    width = max([len(f"{c}/{b}") for c, b in rates] + [10])
    lines = [f"{'case/bug':{width}s} " + " ".join(f"{l[:12]:>12s}"
                                                  for l in labels)]
    for (case, bug), by_arm in sorted(rates.items()):
        cells = []
        for label in labels:
            found, total = by_arm.get(label, (0, 0))
            cell = f"{found}/{total}" if total else "-"
            if (case, bug) in tagged:
                miss = found - tagged[(case, bug)].get(label, (0, 0))[0]
                if miss:
                    cell += f" ({miss}u)"
            cells.append(cell)
        lines.append(f"{case + '/' + bug:{width}s} "
                     + " ".join(f"{c:>12s}" for c in cells))
    lines.append("(Nu): N of the reviews that found the defect did not "
                 "mark it (defect).")
    return "\n".join(lines)


# What may differ between two runs without changing what they measure.
ENVIRONMENT_IGNORED = ("cases_file",)


def environments(label_dirs: list) -> list:
    """The recorded environment of each arm; {} when there is none."""
    out = []
    for d in label_dirs:
        try:
            out.append(json.loads((d / RUN_FILE).read_text()
                                  ).get("environment") or {})
        except (OSError, ValueError):
            out.append({})
    return out


def environment_differences(base: list, variant: list) -> dict:
    """{key: (baseline values, variant values)} for what the arms did not
    share: the variant's own change, and anything else that moved."""
    def values(envs, key):
        return sorted({json.dumps(e.get(key)) for e in envs})
    keys = {k for e in base + variant for k in e} - set(ENVIRONMENT_IGNORED)
    return {k: (values(base, k), values(variant, k)) for k in sorted(keys)
            if len(values(base + variant, k)) > 1}


def _pooled(scoreds: list, judge: bool, tagged: bool = False) -> dict:
    """{(case, bug): [found, reviews]} over all the arms' reviews."""
    pooled = {}
    for key, by_arm in bug_rates(scoreds, judge, tagged).items():
        pooled[key] = [sum(c[i] for c in by_arm.values()) for i in (0, 1)]
    return pooled


def _case_costs(scoreds: list) -> dict:
    costs = defaultdict(list)
    for scored in scoreds:
        for rep in scored["reps"]:
            for row in rep["rows"]:
                if row["complete"] and row.get("cost") is not None:
                    costs[row["case"]].append(row["cost"])
    return {case: statistics.mean(v) for case, v in costs.items()}


def classify_bug(base: list, variant: list) -> str:
    """What one bug says, from [found, reviews] of each side.

    lost / gained: the baseline always / never found it (at least two
    reviews) and the variant did the opposite in every / any review.
    weaker: always found before, now only sometimes.  flips: the
    baseline itself is mixed, so a difference says little.  thin: fewer
    than two baseline reviews."""
    (bk, bn), (vk, vn) = base, variant
    if bn < 2:
        return "same" if bk * vn == vk * bn else "thin"
    if 0 < bk < bn:
        return "flips"
    if bk == bn:
        return "same" if vk == vn else "weaker" if vk else "lost"
    return "gained" if vk else "same"


def compare(base: list, variant: list, judge: bool = False,
            without: tuple = (), tagged: bool = False) -> dict:
    """A variant against a baseline, bug by bug, on the bugs both have.

    gain is the sum over the bugs of the difference in hit rate, that
    is, known defects per pass over the cases.  Its standard error takes
    the case as the unit: bugs of one review are not independent.
    "tagged" holds the same comparison for known defects found with a
    finding marked (defect)."""
    b, v = _pooled(base, judge, tagged), _pooled(variant, judge, tagged)
    shared = sorted(k for k in set(b) & set(v) if k[1] not in without)
    rows, by_case = [], defaultdict(float)
    for key in shared:
        diff = v[key][0] / v[key][1] - b[key][0] / b[key][1]
        by_case[key[0]] += diff
        rows.append({"case": key[0], "bug": key[1], "baseline": b[key],
                     "variant": v[key],
                     "verdict": classify_bug(b[key], v[key])})
    n = len(by_case)
    diffs = list(by_case.values())
    bc, vc = _case_costs(base), _case_costs(variant)
    both = sorted(set(bc) & set(vc) & set(by_case))
    again = {"lost", "gained", "weaker", "thin"}
    sub = {} if tagged else {
        "tagged": compare(base, variant, judge, without, tagged=True),
        "overmarked": [_overmarks(base, judge), _overmarks(variant, judge)]}
    return {
        **sub,
        "baseline": [s["label"] for s in base],
        "variant": [s["label"] for s in variant],
        "bugs": rows, "cases": n,
        "baseline_rate": sum(b[k][0] / b[k][1] for k in shared),
        "variant_rate": sum(v[k][0] / v[k][1] for k in shared),
        "gain": sum(diffs),
        "gain_se": ((n * statistics.variance(diffs)) ** 0.5
                    if n > 1 else None),
        "cost": ((statistics.mean(bc[c] for c in both),
                  statistics.mean(vc[c] for c in both)) if both else None),
        "cheaper": sum(vc[c] < bc[c] for c in both), "costed": len(both),
        "repeat": sorted({r["case"] for r in rows if r["verdict"] in again}),
        "not_compared": len((set(b) ^ set(v))
                            - {k for k in set(b) ^ set(v)
                               if k[1] in without}),
    }


def _overmarks(scoreds: list, judge: bool) -> list:
    """[marked (defect), found] over the arms' known bugs of a class
    other than defect."""
    sums = [summarize(s, judge) for s in scoreds]
    return [sum(s["others_overmarked"] for s in sums),
            sum(s["others_found"] for s in sums)]


def _overmark_lines(c: dict) -> list:
    over = c.get("overmarked")
    if not over or not (over[0][1] or over[1][1]):
        return []
    (bk, bn), (vk, vn) = over
    return ["", f"known bugs of another class marked (defect), of those "
            f"found: baseline {bk}/{bn}, variant {vk}/{vn}"]


def render_compare(c: dict, differences: dict) -> str:
    total = len(c["bugs"])
    lines = [f"baseline: {', '.join(c['baseline'])}",
             f"variant:  {', '.join(c['variant'])}", ""]
    if not total:
        return "\n".join(lines + ["no known defect has reviews in both"]
                         + _overmark_lines(c))
    if differences:
        lines.append("Differences in what they ran with (the baseline "
                     "holds only if the variant's own change is all "
                     "there is):")
        for key, (old, new) in differences.items():
            lines.append(f"  {key}: {', '.join(old)} -> {', '.join(new)}")
        lines.append("")
    se = c["gain_se"]
    lines.append(f"known defects per pass, {total} defects in {c['cases']} cases: "
                 f"baseline {c['baseline_rate']:.1f}, variant "
                 f"{c['variant_rate']:.1f}, gain {c['gain']:+.1f}"
                 + (f" (standard error {se:.1f}, by case)" if se else ""))
    if c["cost"]:
        lines.append(f"cost per review, same cases: ${c['cost'][0]:.2f} -> "
                     f"${c['cost'][1]:.2f}, cheaper in {c['cheaper']} of "
                     f"{c['costed']}")
    if c["not_compared"]:
        lines.append(f"{c['not_compared']} bug(s) with reviews on one side "
                     "only are left out")
    titles = {"lost": "lost (always found before, now never)",
              "weaker": "weaker (always found before, now sometimes)",
              "gained": "gained (never found before)",
              "thin": "differs, but fewer than 2 baseline reviews",
              "flips": "flips in the baseline itself (says little)"}
    for verdict, title in titles.items():
        rows = [r for r in c["bugs"] if r["verdict"] == verdict]
        if not rows:
            continue
        lines += ["", f"{title}: {len(rows)}"]
        for r in rows:
            (bk, bn), (vk, vn) = r["baseline"], r["variant"]
            lines.append(f"  {r['case']}/{r['bug']}  {bk}/{bn} -> {vk}/{vn}")
    same = sum(r["verdict"] == "same" for r in c["bugs"])
    lines += ["", f"unchanged: {same}"]
    t = c.get("tagged")
    if t and t["bugs"]:
        lines += ["", f"known defects marked (defect) per pass, "
                  f"{len(t['bugs'])} defects: baseline "
                  f"{t['baseline_rate']:.1f}, variant "
                  f"{t['variant_rate']:.1f}, gain {t['gain']:+.1f}"]
        for verdict in ("lost", "weaker", "gained"):
            rows = [r for r in t["bugs"] if r["verdict"] == verdict]
            if rows:
                lines.append(f"  marked (defect) {verdict}: " + ", ".join(
                    f"{r['case']}/{r['bug']} {r['baseline'][0]}/"
                    f"{r['baseline'][1]} -> {r['variant'][0]}/"
                    f"{r['variant'][1]}" for r in rows))
    lines += _overmark_lines(c)
    if c["repeat"]:
        lines += ["", "One run of a bug proves nothing; worth repeating: "
                  "--cases " + ",".join(c["repeat"])]
    return "\n".join(lines)


def render(scoreds: list, judge: bool = False) -> str:
    lines = []
    head = (f"{'arm':28s} {'reviews':>7s} {'$/review':>9s} {'Mtok':>5s} {'min':>5s} "
            f"{'calls':>5s} {'peak':>6s} {'finds':>5s} {'dfcts':>5s} "
            f"{'bugs/run':>9s} {'any run':>8s} {'tagged':>8s} "
            f"{'over':>6s}")
    lines.append(head)
    for scored in scoreds:
        s = summarize(scored, judge)
        recall = (f"{s['bugs_found']}/{s['bug_chances']}"
                  if s["bug_chances"] else "-")
        anyrep = (f"{s['bugs_found_any_rep']}/{s['bugs_known']}"
                  if s["bugs_known"] else "-")
        tagged = (f"{s['defects_tagged']}/{s['defects_found']}"
                  if s["defects_found"] else "-")
        dfcts = (s["defects_mean"] if s["defects_mean"] is not None
                 else "-")
        over = (f"{s['others_overmarked']}/{s['others_found']}"
                if s["others_found"] else "-")
        lines.append(
            f"{s['label'][:28]:28s} {s['reviews']:7d} "
            f"{_cost_cell(s):>9s} "
            f"{(s['tokens_mean'] or 0) / 1e6:5.2f} "
            f"{(s['wall_mean'] or 0) / 60:5.1f} "
            f"{s['calls_mean'] or 0:5.0f} "
            f"{(s['peak_mean'] or 0) / 1000:5.0f}K "
            f"{s['findings_mean'] if s['findings_mean'] is not None else '-':>5} "
            f"{dfcts:>5} "
            f"{recall:>9s} {anyrep:>8s} {tagged:>8s} {over:>6s}")
    lines.append("")
    leaky = [summarize(sc, judge)["label"] for sc in scoreds
             if summarize(sc, judge)["leaked"]]
    if leaky:
        lines.append("Reviews in " + ", ".join(leaky) + " saw a case's "
                     "later fix (marked LEAKED below); their bugs are left "
                     "out of the counts.")
    unjudged = sum(summarize(sc, judge)["unjudged"] for sc in scoreds)
    if unjudged:
        lines.append(f"{unjudged} verdict(s) failed and are left out of the "
                     "counts; run the report again to ask for them.")
    lines.append("$/review is Claude's list-price figure; for codex, N%p is an "
                 "upper bound on the share of the weekly plan a review used.  "
                 "Mtok: tokens processed per review.")
    lines.append("dfcts: findings marked (defect) per review.  tagged: "
                 "of the known defects found, how many a finding marked "
                 "(defect); a reader who acts only on (defect) findings "
                 "misses the rest.  over: of the known bugs of another "
                 "class (minor, style...) found, how many a finding "
                 "marked (defect).  Per case: + found, - missed, ~ a "
                 "defect found but not marked (defect), ! a bug of "
                 "another class marked (defect).")
    for scored in scoreds:
        s = summarize(scored, judge)
        if s["untagged"]:
            lines.append(f"Found but not marked (defect) in {s['label']}: "
                         + ", ".join(s["untagged"]))
        if s["overmarked"]:
            lines.append(f"Marked (defect) but not a defect in "
                         f"{s['label']}: " + ", ".join(s["overmarked"]))
    lines.append("bugs/run: known defects found, over every review of a "
                 "case with known defects; any run: found in at least one "
                 "rep.  Bugs of another class count only in over.  "
                 + ("Verdicts from the judge's assignment of each "
                    "finding to one issue." if any(
                        sc.get("assign") for sc in scoreds)
                    else "Verdicts from the LLM judge." if judge else
                    "Verdicts from the cases' regex patterns; --judge "
                    "or --assign asks an LLM instead."))
    lines += render_assignment(scoreds)
    for scored in scoreds:
        lines.append("")
        lines.append(f"{scored['label']}:")
        for rep in scored["reps"]:
            got = [_found(v, judge) for r in rep["rows"]
                   if r["complete"] and not r.get("leaked")
                   for v in r["bugs"].values() if _expects_defect(v)]
            costs = [r["cost"] for r in rep["rows"] if r.get("cost") is not None]
            lines.append(f"  {rep['rep']}: known defects {sum(got)}/{len(got)}, "
                         f"${sum(costs):.2f} for {len(rep['rows'])} review(s)")
        for rep in scored["reps"]:
            for r in rep["rows"]:
                bugs = " ".join(
                    f"{b}{_mark(v, judge)}" for b, v in r["bugs"].items())
                cost = f"${r['cost']:.2f}" if r.get("cost") is not None else "-"
                wall = f"{(r.get('wall') or 0) / 60:.1f}m"
                status = "" if r["complete"] else " (no result)"
                if r.get("leaked"):
                    status += " LEAKED: saw " + ", ".join(r["leaked"])
                lines.append(f"  {rep['rep']:5s} {r['case']:24s} {cost:>6s} "
                             f"{wall:>6s} {r['findings']:3d} finds  "
                             f"{bugs}{status}")
    return "\n".join(lines)


def _per_review(count: int, reviews: int) -> str:
    return f"{count / reviews:.2f}" if reviews else "-"


def render_assignment(scoreds: list) -> list:
    """The lines on findings assigned to issues: unknown and false
    alarms per review, (defect) precision, and the marking matrix."""
    sums = [summarize(sc, True) for sc in scoreds if sc.get("assign")]
    sums = [s for s in sums if s.get("assigned_reviews")]
    if not sums:
        return []
    lines = ["", f"{'arm':28s} {'reviews':>7s} {'unknown':>8s} "
             f"{'false':>6s} {'precision':>10s}"]
    for s in sums:
        n = s["assigned_reviews"]
        hit, marked = s["precision"]
        lines.append(f"{s['label'][:28]:28s} {n:7d} "
                     f"{_per_review(s['unknown'], n):>8s} "
                     f"{_per_review(s['false_alarms'], n):>6s} "
                     f"{f'{hit}/{marked}' if marked else '-':>10s}")
    lines.append("unknown: findings per review that match no issue of "
                 "the case.  false: findings per review on a not-real "
                 "issue.  precision: (defect) findings on a defect, over "
                 "(defect) findings on any issue.")
    classes = list(ISSUE_CLASSES) + ["unknown"]
    for s in sums:
        lines += ["", f"{s['label']}: issue class by marker"]
        lines.append(f"  {'':9s}" + "".join(f"{m:>11s}" for m in MARKERS))
        for kind in classes:
            row = s["matrix"].get(kind)
            if row:
                lines.append(f"  {kind:9s}" + "".join(
                    f"{row.get(m, 0):11d}" for m in MARKERS))
    return lines


def _mark(verdict: dict, judge: bool) -> str:
    """+ found, - missed, ~ a defect found but not marked (defect),
    ! a bug of another class marked (defect)."""
    if not _found(verdict, judge):
        return "-"
    if verdict.get("preexisting"):
        return "+"
    if _expects_defect(verdict) != _found(verdict, judge, True):
        return "~" if _expects_defect(verdict) else "!"
    return "+"


def default_label(args) -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    parts = [args.model or "default"]
    if args.effort:
        parts.append(args.effort)
    if args.mode != "full":
        parts.append(args.mode)
    if getattr(args, "lenses", False):
        parts.append("lenses" if args.lens_plan == "auto"
                     else f"lenses-{args.lens_plan}")
    if not args.lean:
        parts.append("nolean")
    if not args.preload:
        parts.append("nopreload")
    return f"{stamp}-{'-'.join(parts)}"


