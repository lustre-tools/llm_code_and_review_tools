"""Tests for lreview bench."""

import json
import os
import stat
import subprocess

import pytest

from lreview import bench
from lreview.runner import BatchConfig


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def source(tmp_path):
    """A repository with a case commit and a later 'fix' on top."""
    repo = tmp_path / "source"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "a.c").write_text("int a;\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "LU-1 llite: the change\n\nChange-Id: I1")
    case_sha = _git(repo, "rev-parse", "HEAD")
    (repo / "a.c").write_text("int a = 0;\n")
    _git(repo, "commit", "-qam", "LU-2 llite: the fix\n\nFixes: x")
    return repo, case_sha


def _case(sha, **extra):
    return {"id": "c1", "change": 1, "patchset": 1, "sha": sha,
            "subject": "LU-1 llite: the change", "lines": 1, "kind": "bug",
            "bugs": [{"id": "b1", "summary": "a is not initialized",
                      "match": [["uninitiali[sz]ed|not initiali[sz]ed",
                                 r"\ba\b"]]}], **extra}


def test_select():
    cases = [{"id": "x"}, {"id": "y"}]
    assert bench.select(cases, None) == cases
    assert bench.select(cases, "y") == [{"id": "y"}]
    with pytest.raises(ValueError, match="no such case"):
        bench.select(cases, "z")


def test_regex_found():
    bug = {"match": [["swabber", "rmf_size"], ["never swabbed"]]}
    assert bench.regex_found(bug, ["nothing", "the swabber passes rmf_size"]) == 1
    assert bench.regex_found(bug, ["dv1 is never swabbed"]) == 0
    assert bench.regex_found(bug, ["swabber alone"]) is None


def test_repos_hold_only_the_case_history(tmp_path, source):
    src, sha = source
    later = _git(src, "rev-parse", "HEAD")
    cases = [_case(sha), dict(_case(later), id="c2")]
    repos = bench.prepare_repos(tmp_path / "bench", cases, src)
    assert _git(repos["c1"], "rev-parse", f"{sha}^{{commit}}") == sha
    # Each case repository reaches nothing from git log --all, not even
    # the other case's newer commit, though its objects are shared.
    for repo in repos.values():
        assert _git(repo, "log", "--all", "--oneline") == ""
    _git(repos["c1"], "worktree", "add", "-q", "--detach",
         str(tmp_path / "wt"), sha)
    assert later not in _git(repos["c1"], "log", "--all", "--format=%H")
    assert not (tmp_path / "bench" / "store.git" / "FETCH_HEAD").exists()
    # A second prepare is a no-op
    assert bench.prepare_repos(tmp_path / "bench", cases, src) == repos


def _rep(label_dir, rep, case_id, findings, cost=0.5):
    d = label_dir / f"rep{rep}"
    d.mkdir(parents=True)
    slug = f"bench-{case_id}_abcdef0"
    (d / f"review-metadata-{slug}.json").write_text("{}")
    if findings:
        (d / f"gerrit-review-{slug}.json").write_text(json.dumps(
            {"message": "overall", "comments": {"a.c": [
                {"line": 1, "message": m} for m in findings]}}))
    events = [
        {"type": "assistant", "timestamp": "2026-10-09T10:00:00Z",
         "message": {"id": "m1", "model": "claude-opus-5-5",
                     "usage": {"input_tokens": 1,
                               "cache_creation_input_tokens": 100,
                               "cache_read_input_tokens": 0,
                               "output_tokens": 10}, "content": []}},
        {"type": "result", "subtype": "success", "total_cost_usd": cost,
         "duration_ms": 60000, "usage": {"output_tokens": 10}}]
    (d / f"kreview-{slug}-20261009-1.1.log").write_text(
        "\n".join(json.dumps(e) for e in events))


def test_score_and_render(tmp_path):
    label = tmp_path / "arm"
    _rep(label, 1, "c1", ["a is uninitialized here"])
    _rep(label, 2, "c1", [], cost=0.3)
    cases = [_case("0" * 40)]
    scored = bench.score(label, cases)
    s = bench.summarize(scored)
    assert s["reviews"] == 2 and s["incomplete"] == 0
    assert (s["bugs_found"], s["bug_chances"]) == (1, 2)
    assert (s["bugs_found_any_rep"], s["bugs_known"]) == (1, 1)
    assert s["cost_mean"] == pytest.approx(0.4)
    assert s["findings_mean"] == 0.5
    text = bench.render([scored])
    assert "rep1: known defects 1/1" in text and "rep2: known defects 0/1" in text
    # The finding carries no (defect) marker: found, not marked.
    assert "b1~" in text and "b1-" in text


def test_judge_is_cached(tmp_path, monkeypatch):
    label = tmp_path / "arm"
    _rep(label, 1, "c1", ["something else"])
    calls = []

    def fake(case, bug, findings, model=bench.JUDGE_MODEL):
        calls.append(1)
        return {"found": True, "finding": 0, "why": "same bug"}
    monkeypatch.setattr(bench, "llm_found", fake)
    cases = [_case("0" * 40)]
    assert bench.summarize(bench.score(label, cases, judge=True),
                           judge=True)["bugs_found"] == 1
    bench.score(label, cases, judge=True)
    assert len(calls) == 1
    assert (label / "rep1" / "judge.json").exists()


def test_found_defect_must_be_marked_defect(tmp_path):
    label = tmp_path / "arm"
    # rep1: one finding marks it (defect); rep2: only (minor) findings;
    # rep3: a (minor) and a (defect) finding both match.
    _rep(label, 1, "c1", ["(defect) a is uninitialized here"])
    _rep(label, 2, "c1", ["**[AI review - opus]**\n\n(minor) a is "
                          "not initialized", "(defect) unrelated"])
    _rep(label, 3, "c1", ["(minor) a is uninitialized",
                          "(defect) a is not initialized"])
    cases = [_case("0" * 40)]
    s = bench.summarize(bench.score(label, cases))
    assert (s["bugs_found"], s["bug_chances"]) == (3, 3)
    assert (s["defects_tagged"], s["defects_found"]) == (2, 3)
    assert s["untagged"] == ["c1/b1"]
    assert s["defects_mean"] == 1
    text = bench.render([bench.score(label, cases)])
    assert "b1~" in text and "Found but not marked (defect)" in text
    assert "1/1 (1u)" not in bench.render_bugs([bench.score(label, cases)])
    assert "3/3 (1u)" in bench.render_bugs([bench.score(label, cases)])


def test_a_minor_bug_has_no_defect_to_lose(tmp_path):
    label = tmp_path / "arm"
    _rep(label, 1, "c1", ["(minor) a is uninitialized"])
    case = _case("0" * 40)
    case["bugs"][0]["class"] = "minor"
    s = bench.summarize(bench.score(label, [case]))
    # Recall counts defects only: a minor bug is not a chance there.
    assert (s["bugs_found"], s["bug_chances"]) == (0, 0)
    assert s["defect_chances"] == 0
    assert s["untagged"] == []
    assert "b1+" in bench.render([bench.score(label, [case])])
    assert s["others_found"] == 1 and s["others_overmarked"] == 0


def test_a_minor_bug_marked_defect_is_overmarked(tmp_path):
    label = tmp_path / "arm"
    _rep(label, 1, "c1", ["(defect) a is uninitialized"])
    _rep(label, 2, "c1", ["(minor) a is uninitialized"])
    _rep(label, 3, "c1", ["nothing here"])
    case = _case("0" * 40)
    case["bugs"][0]["class"] = "minor"
    scored = bench.score(label, [case])
    s = bench.summarize(scored)
    assert (s["others_overmarked"], s["others_found"]) == (1, 2)
    assert s["overmarked"] == ["c1/b1"] and s["untagged"] == []
    text = bench.render([scored])
    assert "b1!" in text and "b1+" in text and "b1-" in text
    assert "Marked (defect) but not a defect in arm: c1/b1" in text
    c = bench.compare([scored], [scored])
    assert c["overmarked"] == [[1, 2], [1, 2]]
    assert "baseline 1/2, variant 1/2" in bench.render_compare(c, {})


def test_judge_names_the_finding_that_carries_the_marker(
        tmp_path, monkeypatch):
    label = tmp_path / "arm"
    _rep(label, 1, "c1", ["(minor) first", "(defect) second"])
    answer = {}
    monkeypatch.setattr(bench, "llm_found",
                        lambda *a, **k: dict(answer))
    cases = [_case("0" * 40)]
    for index, tagged in ((1, 0), (2, 1), (None, 0), ("7", 0), (0, 0)):
        (label / "rep1" / "judge.json").unlink(missing_ok=True)
        answer.update(found=True, finding=index, why="")
        s = bench.summarize(bench.score(label, cases, judge=True),
                            judge=True)
        assert (s["bugs_found"], s["defects_tagged"]) == (1, tagged), index


STUB = """#!/bin/sh
echo '{"type":"system","subtype":"init","model":"claude-opus-5-5"}'
printf '{"comments":{"a.c":[{"line":1,"message":"a is not initialized"}]}}' > gerrit-review.json
printf '{"issue-severity-score":"low"}' > review-metadata.json
echo '{"type":"result","subtype":"success","total_cost_usd":0.1,"duration_ms":1000,"usage":{"output_tokens":5}}'
"""


def test_run_bench_end_to_end(tmp_path, source, monkeypatch):
    src, sha = source
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "claude"
    stub.write_text(STUB)
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.chdir(tmp_path)
    bench_dir = tmp_path / "bench"
    cases = [_case(sha)]
    repos = bench.prepare_repos(bench_dir, cases, src)
    label = bench_dir / "arm"
    prompts = tmp_path / "prompts"
    prompts.mkdir()

    def config_for(results_dir, repo):
        return BatchConfig(repo=repo, results_dir=results_dir,
                           worktrees_dir=bench_dir / "worktrees",
                           prompts_dir=prompts)
    bench.run_bench(config_for, cases, label, 2, repos, log=lambda *a: None)
    meta = json.loads((label / bench.RUN_FILE).read_text())
    assert [r["rep"] for r in meta["reps"]] == [1, 2]
    s = bench.summarize(bench.score(label, cases))
    assert (s["bugs_found"], s["bug_chances"]) == (2, 2)


def test_bundled_cases_are_well_formed():
    data = bench.load_cases()
    ids = [c["id"] for c in data["cases"]]
    assert len(ids) == len(set(ids))
    for case in data["cases"]:
        assert len(case["sha"]) == 40
        assert case["kind"] in ("bug", "control")
        assert set(case["sets"]) <= {"quick", "eval", "hard"}
        assert ("eval" in case["sets"]) != ("hard" in case["sets"])
        assert bool(case.get("bugs")) == (case["kind"] == "bug")
        for bug in case.get("bugs") or []:
            assert bug["summary"] and bug["match"]
            assert bug["class"] in bench.ISSUE_CLASSES
            assert isinstance(bug.get("preexisting", False), bool)
            for patterns in bug["match"]:
                for pattern in patterns:
                    __import__("re").compile(pattern)


def test_leak_is_reported(tmp_path):
    label = tmp_path / "arm"
    _rep(label, 1, "c1", ["a is uninitialized"])
    log = next((label / "rep1").glob("kreview-*.log"))
    with open(log, "a") as handle:
        handle.write("\n" + json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t",
             "content": "abcdef1234 LU-2 llite: the fix"}]}}))
    case = _case("0" * 40)
    case["bugs"][0].update(fix_sha="abcdef1234567", fix_subject="LU-2 llite: the fix")
    scored = bench.score(label, [case])
    summary = bench.summarize(scored)
    assert summary["leaked"] == 1
    assert summary["bug_chances"] == 0     # the leaked review is not counted
    assert "LEAKED" in bench.render([scored])


def test_select_by_set():
    cases = [{"id": "x", "sets": ["quick", "eval"]}, {"id": "y", "sets": ["eval"]}]
    assert [c["id"] for c in bench.select(cases, None, "quick")] == ["x"]
    assert len(bench.select(cases, None, "eval")) == 2
    assert len(bench.select(cases, None, "all")) == 2
    assert [c["id"] for c in bench.select(cases, "y", "quick")] == ["y"]
    with pytest.raises(ValueError, match="no cases in set"):
        bench.select(cases, None, "nope")


def test_cursor_offline_rules():
    from lreview.bench import OFFLINE_COMMANDS, offline_rules
    allow, deny = offline_rules()
    assert allow == ["Shell(*)"]
    assert "Shell(curl:*)" in deny and "Shell(jira:*)" in deny
    assert len(deny) == len(OFFLINE_COMMANDS)


def test_agy_offline_rules():
    from lreview.bench import OFFLINE_COMMANDS, agy_offline_rules
    deny = agy_offline_rules()
    assert {"read_url(*)", "execute_url(*)", "download_url(*)",
            "mcp(*)"} <= set(deny)
    assert "command(curl)" in deny and "command(jira)" in deny
    assert len(deny) == 4 + len(OFFLINE_COMMANDS)


def test_agy_leak_is_reported(tmp_path):
    label = tmp_path / "arm"
    _rep(label, 1, "c1", ["a is uninitialized"])
    log = next((label / "rep1").glob("kreview-*.log"))
    with open(log, "a") as handle:
        handle.write("\n" + json.dumps({
            "event": "step_update",
            "step_update": {"step_index": 2, "state": "DONE",
                            "step_type": "tool", "tool_name": "run_command",
                            "tool_info": {"name": "run_command",
                                          "output": "abcdef1234 LU-2 llite: the fix"}}}))
    case = _case("0" * 40)
    case["bugs"][0].update(fix_sha="abcdef1234567", fix_subject="LU-2 llite: the fix")
    scored = bench.score(label, [case])
    assert bench.summarize(scored)["leaked"] == 1


def test_offline_env_shadows_network_commands(tmp_path):
    env = bench.offline_env(tmp_path)
    shims = tmp_path / "offline-bin"
    assert env["PATH"].startswith(str(shims) + os.pathsep)
    result = subprocess.run(["curl", "https://example.invalid"], env=env,
                            capture_output=True, text=True)
    assert result.returncode == 7 and "disabled" in result.stderr


def test_render_bugs(tmp_path):
    label = tmp_path / "arm"
    _rep(label, 1, "c1", ["a is uninitialized here"])
    _rep(label, 2, "c1", [])
    text = bench.render_bugs([bench.score(label, [_case("0" * 40)])])
    assert "c1/b1" in text and "1/2" in text


def test_fix_reusing_the_subject_is_no_leak(tmp_path):
    label = tmp_path / "arm"
    _rep(label, 1, "c1", ["a is uninitialized"])
    log = next((label / "rep1").glob("kreview-*.log"))
    with open(log, "a") as handle:
        handle.write("\n" + json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t",
             "content": "commit 0000 LU-1 llite: the change"}]}}))
    case = _case("0" * 40)
    case["bugs"][0].update(fix_sha="abcdef1234567",
                           fix_subject="LU-1 llite: the change")
    assert bench.summarize(bench.score(label, [case]))["leaked"] == 0


def test_a_failed_verdict_is_asked_again_not_counted(tmp_path, monkeypatch):
    label = tmp_path / "arm"
    _rep(label, 1, "c1", ["something else"])
    answers = [{"found": None, "finding": None, "why": "judge failed: "},
               {"found": True, "finding": 0, "why": "same bug"}]
    monkeypatch.setattr(bench, "llm_found",
                        lambda case, bug, findings, model=None: answers.pop(0))
    cases = [_case("0" * 40)]
    s = bench.summarize(bench.score(label, cases, judge=True), judge=True)
    assert (s["bugs_found"], s["bug_chances"], s["unjudged"]) == (0, 0, 1)
    assert json.loads((label / "rep1" / "judge.json").read_text()) == {}
    s = bench.summarize(bench.score(label, cases, judge=True), judge=True)
    assert (s["bugs_found"], s["bug_chances"], s["unjudged"]) == (1, 1, 0)


def test_the_judges_last_verdict_counts(monkeypatch):
    text = ('{"found": true, "finding": 3, "why": "first"}\n\nCorrection: '
            '{"found": false, "finding": null, "why": "second"}')

    class Done:
        stdout = json.dumps({"result": text})
        stderr = ""
    monkeypatch.setattr(bench.subprocess, "run", lambda *a, **k: Done())
    v = bench.llm_found(_case("0" * 40), _case("0" * 40)["bugs"][0], ["x"])
    assert v == {"found": False, "finding": None, "why": "second"}


def test_prepare_repos_takes_a_lock(tmp_path, source):
    repo, sha = source
    repos = bench.prepare_repos(tmp_path / "bench", [_case(sha)], repo)
    assert (tmp_path / "bench" / ".prepare.lock").exists()
    assert set(repos) == {"c1"}


def test_render_says_when_verdicts_failed(tmp_path, monkeypatch):
    label = tmp_path / "arm"
    _rep(label, 1, "c1", ["something else"])
    monkeypatch.setattr(bench, "llm_found", lambda *a, **k: {
        "found": None, "finding": None, "why": "judge failed: "})
    text = bench.render([bench.score(label, [_case("0" * 40)], judge=True)],
                        judge=True)
    assert "1 verdict(s) failed" in text


def _scored(label, verdicts, cost=1.0):
    """verdicts: {case: {bug: [found per rep]}}; a found value of
    "minor" is a defect found without the (defect) marker."""
    reps = max(len(v) for bugs in verdicts.values() for v in bugs.values())
    return {"label": label, "reps": [
        {"rep": f"rep{i + 1}", "rows": [
            {"case": case, "complete": True, "findings": 1, "cost": cost,
             "bugs": {b: {"regex": bool(v[i]),
                          "regex_defect": v[i] is True}
                      for b, v in bugs.items() if i < len(v)}}
            for case, bugs in verdicts.items()
            if any(i < len(v) for v in bugs.values())]}
        for i in range(reps)]}


def test_classify_bug():
    from lreview.bench import classify_bug
    assert classify_bug([2, 2], [0, 1]) == "lost"
    assert classify_bug([2, 2], [1, 2]) == "weaker"
    assert classify_bug([2, 2], [1, 1]) == "same"
    assert classify_bug([0, 2], [1, 2]) == "gained"
    assert classify_bug([0, 2], [0, 2]) == "same"
    assert classify_bug([1, 2], [0, 2]) == "flips"
    assert classify_bug([1, 1], [0, 1]) == "thin"
    assert classify_bug([1, 1], [2, 2]) == "same"


def test_compare_pools_the_baseline_and_pairs_by_bug():
    from lreview.bench import compare, render_compare
    base = [_scored("b1", {"a": {"x": [True], "y": [True]},
                           "c": {"z": [False]}, "only": {"q": [True]}}, 2.0),
            _scored("b2", {"a": {"x": [True], "y": [False]},
                           "c": {"z": [False]}}, 2.0)]
    variant = [_scored("v", {"a": {"x": [False], "y": [True]},
                             "c": {"z": [True]}}, 1.0)]
    c = compare(base, variant)
    assert {(r["bug"], r["verdict"]) for r in c["bugs"]} == {
        ("x", "lost"), ("y", "flips"), ("z", "gained")}
    assert c["baseline_rate"] == 1.5 and c["variant_rate"] == 2.0
    assert c["gain"] == 0.5 and c["gain_se"] > 0
    assert c["repeat"] == ["a", "c"] and c["not_compared"] == 1
    assert c["cost"] == (2.0, 1.0) and c["cheaper"] == 2
    text = render_compare(c, {"effort": (['"high"'], ['"medium"'])})
    assert "a/x  2/2 -> 0/1" in text and 'effort: "high" -> "medium"' in text
    assert "--cases a,c" in text
    left = compare(base, variant, without=("x", "q"))
    assert {r["bug"] for r in left["bugs"]} == {"y", "z"}
    assert left["not_compared"] == 0


def test_compare_reports_a_defect_that_lost_its_marker():
    from lreview.bench import compare, render_compare
    c = compare([_scored("b", {"a": {"x": [True, True]}})],
                [_scored("v", {"a": {"x": ["minor", "minor"]}})])
    assert c["bugs"][0]["verdict"] == "same"
    assert c["tagged"]["bugs"][0]["verdict"] == "lost"
    assert c["tagged"]["gain"] == -1.0
    assert "marked (defect) lost: a/x 2/2 -> 0/2" in render_compare(c, {})


def test_compare_without_shared_bugs():
    from lreview.bench import compare, render_compare
    c = compare([_scored("b", {"a": {"x": [True]}})],
                [_scored("v", {"c": {"z": [True]}})])
    assert c["bugs"] == [] and c["cost"] is None
    assert "no known defect has reviews in both" in render_compare(c, {})


def test_environment_differences(tmp_path):
    from lreview.bench import environment_differences, environments
    for name, env in (("b", {"model": "sonnet", "cases_file": "/x"}),
                      ("v", {"model": "sonnet", "cases_file": "/y",
                             "agent_version": "2"})):
        (tmp_path / name).mkdir()
        (tmp_path / name / "bench-run.json").write_text(
            json.dumps({"environment": env}))
    b, v = environments([tmp_path / "b"]), environments([tmp_path / "v"])
    assert environment_differences(b, v) == {
        "agent_version": (["null"], ['"2"'])}
    assert environments([tmp_path / "none"]) == [{}]


def test_compare_command(tmp_path, capsys):
    from lreview.cli import build_parser, cmd_bench
    parse = build_parser().parse_args
    args = parse(["bench", "compare", "v", "--baseline", "b1", "b2",
                  "--bench-dir", str(tmp_path)])
    assert args.labels == ["v"] and args.baseline == ["b1", "b2"]
    assert cmd_bench(args) == 1
    assert "no such arm" in capsys.readouterr().out
    (tmp_path / "v").mkdir()
    args = parse(["bench", "compare", "v", "--baseline", "v",
                  "--bench-dir", str(tmp_path)])
    assert cmd_bench(args) == 1
    assert "both sides" in capsys.readouterr().out


def _issues_case(*classes):
    """A case with one issue of each class, b1..bN."""
    case = _case("0" * 40)
    case["bugs"] = [{"id": f"b{i}", "summary": f"issue {i}", "match": [],
                     "class": kind} for i, kind in enumerate(classes, 1)]
    return case


def test_parse_assignment():
    case = _issues_case("defect", "minor")
    reply = 'first {"assign": {"0": "b2"}} then {"assign": {"0": "b1", "1": null}}'
    assert bench.parse_assignment(reply, case, 2) == ["b1", None]
    # An unknown issue or a missing finding is a failed call, not unknown.
    assert bench.parse_assignment('{"assign": {"0": "b9", "1": null}}',
                                  case, 2) is None
    assert bench.parse_assignment('{"assign": {"0": "b1"}}', case, 2) is None
    assert bench.parse_assignment("no json", case, 2) is None


def test_the_judge_sees_no_marker():
    assert bench._unmarked("[a.c:1] (defect) a is wrong") == "[a.c:1] a is wrong"
    assert bench._unmarked("[a.c:1] **[AI review - opus]**\n\n(minor) x") \
        == "[a.c:1] x"


def test_assignment_metrics(tmp_path, monkeypatch):
    label = tmp_path / "arm"
    _rep(label, 1, "c1", ["(defect) one", "(defect) two", "(minor) three",
                          "(defect) four", "(style) five"])
    case = _issues_case("defect", "minor", "not-real")
    answers = ["b1", "b2", "b1", "b3", None]
    calls = []

    def fake(case_, findings, model=bench.JUDGE_MODEL):
        calls.append(findings)
        return list(answers)
    monkeypatch.setattr(bench, "llm_assign", fake)
    scored = bench.score(label, [case], assign=True)
    # The overall message is no finding: the judge gets five.
    assert len(calls[0]) == 5
    s = bench.summarize(scored, judge=True)
    assert (s["bugs_found"], s["bug_chances"]) == (1, 1)
    assert (s["defects_tagged"], s["defects_found"]) == (1, 1)
    # A minor issue marked (defect) is over-marked; a not-real one is a
    # false alarm, not counted in over.
    assert (s["others_overmarked"], s["others_found"]) == (1, 1)
    assert s["unknown"] == 1 and s["false_alarms"] == 1
    # (defect) findings: on b1 (defect), b2 (minor), b3 (not-real).
    assert s["precision"] == [1, 3]
    assert s["matrix"]["defect"] == {"defect": 1, "minor": 1}
    assert s["matrix"]["unknown"] == {"style": 1}
    text = bench.render([scored], judge=True)
    assert "precision" in text and "1/3" in text
    assert "issue class by marker" in text
    # Cached: no second call.
    bench.score(label, [case], assign=True)
    assert len(calls) == 1
    # A changed issue list makes the assignment stale.
    case["bugs"][0]["summary"] = "issue 1, reworded"
    bench.score(label, [case], assign=True)
    assert len(calls) == 2


def test_a_failed_assignment_is_asked_again_not_counted(
        tmp_path, monkeypatch):
    label = tmp_path / "arm"
    _rep(label, 1, "c1", ["(defect) a is uninitialized"])
    monkeypatch.setattr(bench, "llm_assign", lambda *a, **k: None)
    case = _issues_case("defect")
    s = bench.summarize(bench.score(label, [case], assign=True), judge=True)
    assert s["bug_chances"] == 0 and s["unjudged"] == 1
    assert "unknown" not in s
    assert not json.loads((label / "rep1" / "assign.json").read_text())


def test_report_without_assignment_has_no_assignment_table(tmp_path):
    label = tmp_path / "arm"
    _rep(label, 1, "c1", ["a is uninitialized here"])
    text = bench.render([bench.score(label, [_case("0" * 40)])])
    assert "precision" not in text


def test_unknown_findings(tmp_path, monkeypatch):
    label = tmp_path / "arm"
    _rep(label, 1, "c1", ["(defect) known", "(minor) new"])
    monkeypatch.setattr(bench, "llm_assign", lambda *a, **k: ["b1", None])
    case = _issues_case("defect")
    scored = bench.score(label, [case], assign=True)
    assert bench.unknown_findings(label, scored) == [
        {"case": "c1", "rep": "rep1", "finding": "[a.c:1] (minor) new"}]


def test_parse_proposals():
    good = ('{"issues": [{"id": "x", "class": "minor", "findings": [1]}, '
            '{"id": "y", "class": "not-real", "findings": [0]}]}')
    assert [i["id"] for i in bench.parse_proposals(good, 2)] == ["x", "y"]
    # A finding left out, a bad class, or no JSON: no verdict.
    assert bench.parse_proposals(good, 3) is None
    assert bench.parse_proposals(good.replace("minor", "nit"), 2) is None
    assert bench.parse_proposals("none", 2) is None


def test_adjudicate_writes_proposals_and_not_the_cases(tmp_path, source):
    src, sha = source
    case = dict(_issues_case("defect"), sha=sha)
    repos = bench.prepare_repos(tmp_path / "bench", [case], src)
    cases_file = tmp_path / "cases.json"
    cases_file.write_text(json.dumps({"cases": [case]}))
    before = cases_file.read_text()
    seen = []

    def verify(case_, findings, worktree, history):
        seen.append((findings, (worktree / "a.c").read_text()))
        return {"issues": [{"id": "new", "class": "minor",
                            "findings": [0]}]}
    out = tmp_path / "proposals.json"
    unknowns = [{"case": "c1", "rep": "rep1", "finding": "[a.c:1] (minor) x"}]
    bench.adjudicate(unknowns, [case], repos, out, tmp_path / "wt",
                     verify=verify, meta={"arm": "arm"})
    # The verifier reads the case commit, not the later fix.
    assert seen == [(["[a.c:1] (minor) x"], "int a;\n")]
    written = json.loads(out.read_text())
    assert written["arm"] == "arm"
    assert written["cases"]["c1"]["issues"][0]["id"] == "new"
    assert cases_file.read_text() == before
    assert not list((tmp_path / "wt").iterdir())


def test_a_preexisting_defect_counts_in_precision_only(tmp_path, monkeypatch):
    label = tmp_path / "arm"
    _rep(label, 1, "c1", ["(defect) old bug"])
    _rep(label, 2, "c1", ["(minor) old bug"])
    case = _issues_case("defect")
    case["bugs"][0]["preexisting"] = True
    monkeypatch.setattr(bench, "llm_assign", lambda *a, **k: ["b1"])
    scored = bench.score(label, [case], assign=True)
    s = bench.summarize(scored, judge=True)
    # No chance in recall or tagged, and no over-mark either way.
    assert (s["bugs_found"], s["bug_chances"]) == (0, 0)
    assert s["defects_found"] == 0 and s["untagged"] == []
    assert (s["others_overmarked"], s["others_found"]) == (0, 0)
    # A (defect) finding on it is a (defect) finding on a real defect.
    assert s["precision"] == [1, 1]
    text = bench.render([scored], judge=True)
    assert "b1!" not in text and "b1~" not in text
