"""Landing conflicts step (conflicts.py)."""

import json
import subprocess
from types import SimpleNamespace

from lreview import conflicts
from lreview.gerrit import ResolvedChange
from lreview.poster import cover_message
from lreview.runner import BatchConfig


def _change(number=71224):
    return ResolvedChange(number=number, project="fs/lustre-release",
                          subject="LU-1 o2iblnd: a fix", sha="a" * 40,
                          patchset=2, ref="refs/changes/24/71224/2",
                          base_url="https://review.example.com")


def _config(tmp_path):
    return BatchConfig(repo=tmp_path, results_dir=tmp_path / "results",
                       worktrees_dir=tmp_path / "wt", conflicts=True)


def _fake_worktrees(monkeypatch):
    made = []

    def add(repo, dest, sha):
        dest.mkdir(parents=True)
        made.append(dest)

    def remove(repo, dest):
        import shutil
        shutil.rmtree(dest, ignore_errors=True)
        return True
    monkeypatch.setattr("lreview.worktree.add_worktree", add)
    monkeypatch.setattr("lreview.worktree.remove_worktree", remove)
    return made


def _run(tmp_path):
    return conflicts.run(_config(tmp_path), _change(), tmp_path / "c.log",
                         tmp_path / "run" / "conflicts-71224_ps2.json")


def _fake_gerrit(monkeypatch, payload, rc=0, stderr=""):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return SimpleNamespace(returncode=rc, stdout=json.dumps(payload),
                               stderr=stderr)
    monkeypatch.setattr(conflicts.subprocess, "run", run)
    return calls


COLLIDING = {"status": "ok",
             "counts": {"tried": 4, "conflicting": 2},
             "conflicts": [{"cn": 71363, "fix_side": "target"}],
             "silent_only": [{"cn": 72429, "check": ["duplicate-test"]}],
             "watch": [{"cn": 71305}]}


def test_applies_only_to_uploaded_gerrit_changes():
    assert conflicts.applies(_change())
    assert not conflicts.applies(SimpleNamespace(number=None))
    assert not conflicts.applies(SimpleNamespace(number=5, provider="github"))


def test_collisions_ignore_watch():
    assert conflicts.collisions(COLLIDING) == ["conflict 71363",
                                               "silent 72429"]
    assert conflicts.collisions({"status": "ok", "conflicts": [],
                                 "watch": [{"cn": 1}]}) == []
    assert conflicts.collisions({"status": "needs-rebase",
                                 "conflicts": None}) == ["needs-rebase"]


def test_check_runs_all_tiers_in_the_repo(monkeypatch, tmp_path):
    calls = _fake_gerrit(monkeypatch, {"status": "ok"})
    assert conflicts.check(tmp_path, _change()) == {"status": "ok"}
    assert calls == [["gerrit", "conflicts",
                      "https://review.example.com/c/fs/lustre-release/+/71224",
                      "--repo",
                      str(tmp_path), "--all"]]


def test_check_reports_a_failed_command(monkeypatch, tmp_path):
    def run(cmd, **kw):
        return SimpleNamespace(returncode=4, stdout="",
                               stderr="first\ninvalid input: merge change")
    monkeypatch.setattr(conflicts.subprocess, "run", run)
    result = conflicts.check(tmp_path, _change())
    assert result == {"error": "gerrit conflicts exited 4: "
                               "invalid input: merge change"}


def test_clean_result_starts_no_agent(monkeypatch, tmp_path):
    _fake_gerrit(monkeypatch, {"status": "ok", "conflicts": [],
                               "silent_only": [], "counts": {"tried": 3}})

    def no_agent(*a, **kw):
        raise AssertionError("advisor must not run")
    monkeypatch.setattr("lreview.runner._run_agent", no_agent)
    record = _run(tmp_path)
    assert record["status"] == "clean"
    assert record["counts"] == {"tried": 3}
    assert record["json"] == "conflicts-71224_ps2.json"
    assert json.loads((tmp_path / "run" / record["json"]).read_text())[
        "status"] == "ok"
    assert conflicts.section(record) is None


def test_collision_gets_a_report(monkeypatch, tmp_path):
    _fake_gerrit(monkeypatch, COLLIDING)
    made = _fake_worktrees(monkeypatch)
    seen = {}

    def fake_agent(cmd, cwd, log_path, timeout, env, stdin, stall):
        seen["cmd"], seen["cwd"] = cmd, cwd
        (cwd / conflicts.REPORT_NAME).write_text(
            "Landing conflicts:\n\n- 71363 collides in o2iblnd.c.\n")
        return 0
    monkeypatch.setattr("lreview.runner._run_agent", fake_agent)
    record = _run(tmp_path)
    assert record["status"] == "report"
    # its own worktree, removed afterwards, never the review's
    assert seen["cwd"] == made[0]
    assert made[0].name.startswith("kreview_conflicts_71224_ps2.")
    assert not made[0].exists()
    assert record["collisions"] == ["conflict 71363", "silent 72429"]
    prompt = next(a for a in seen["cmd"] if "Landing conflicts report" in a)
    assert "{" not in prompt.split("## Rules")[0]
    assert str(tmp_path / "run" / "conflicts-71224_ps2.json") in prompt
    assert conflicts.section(record).startswith("Landing conflicts:")


def test_missing_report_is_a_failed_record(monkeypatch, tmp_path):
    _fake_gerrit(monkeypatch, COLLIDING)
    _fake_worktrees(monkeypatch)
    monkeypatch.setattr("lreview.runner._run_agent",
                        lambda *a, **kw: 1)
    record = _run(tmp_path)
    assert record["status"] == "failed"
    assert record["error"] == "advisor exited 1"
    assert conflicts.section(record) is None


def test_timeout_is_recorded(monkeypatch, tmp_path):
    _fake_gerrit(monkeypatch, COLLIDING)
    _fake_worktrees(monkeypatch)

    def slow(*a, **kw):
        raise subprocess.TimeoutExpired("claude", 1)
    monkeypatch.setattr("lreview.runner._run_agent", slow)
    record = _run(tmp_path)
    assert record["status"] == "failed"
    assert "timed out" in record["error"]


def test_section_adds_the_heading():
    record = {"status": "report", "report": "- 71363 collides."}
    assert conflicts.section(record) == ("Landing conflicts:\n\n"
                                         "- 71363 collides.")


def test_cover_message_carries_the_report():
    record = {"status": "report",
              "report": "Landing conflicts:\n\n- 71363 collides."}
    entry = {"status": "findings", "patchset": 2, "conflicts": record}
    message = cover_message(entry, {"message": "Two bugs."})
    assert message == "Two bugs.\n\nLanding conflicts:\n\n- 71363 collides."
    clean = cover_message({"status": "clean", "patchset": 2,
                           "conflicts": record}, None)
    assert clean.startswith("Looks good")
    assert clean.endswith("- 71363 collides.")
    assert cover_message({"status": "clean", "patchset": 2}, None) == (
        "Looks good: the review found no issues in ps2.")


def test_prompt_names_every_placeholder():
    text = conflicts.advisor_prompt(_change(), "x.json")
    for name in ("change", "patchset", "subject", "result", "guide",
                 "report"):
        assert "{" + name + "}" not in text


def test_applies_skips_closed_changes():
    change = _change()
    change.status = "MERGED"
    assert not conflicts.applies(change)
    change.status = "NEW"
    assert conflicts.applies(change)


def test_change_url_pins_the_host():
    assert conflicts.change_url(_change()) == (
        "https://review.example.com/c/fs/lustre-release/+/71224")
    assert conflicts.change_url(SimpleNamespace(number=5, base_url="",
                                                project=None)) == "5"


def test_advisor_cannot_run_any_command():
    rules = [r for r in conflicts.ADVISOR_TOOLS if r.startswith("Bash")]
    assert rules and all(r.startswith("Bash(") for r in rules)
    assert "Edit" not in conflicts.ADVISOR_TOOLS


def test_cli_flag(monkeypatch):
    from lreview.cli import build_parser
    monkeypatch.delenv("LREVIEW_CONFLICTS", raising=False)
    assert build_parser().parse_args(["run", "1"]).conflicts is True
    assert build_parser().parse_args(
        ["run", "1", "--no-conflicts"]).conflicts is False
    monkeypatch.setenv("LREVIEW_CONFLICTS", "0")
    assert build_parser().parse_args(["run", "1"]).conflicts is False


def test_failed_worktree_is_a_failed_record(monkeypatch, tmp_path):
    _fake_gerrit(monkeypatch, COLLIDING)

    def broken(repo, dest, sha):
        raise OSError("disk full")
    monkeypatch.setattr("lreview.worktree.add_worktree", broken)
    monkeypatch.setattr("lreview.worktree.remove_worktree",
                        lambda repo, dest: True)
    record = _run(tmp_path)
    assert record["status"] == "failed"
    assert "disk full" in record["error"]


def test_runs_beside_the_review(monkeypatch, tmp_path):
    """The step starts before the review ends and its record lands on
    the review's result; a failed review drops it."""
    import threading
    from lreview import runner
    started = threading.Event()

    def fake_conflicts(config, change, log_path, result_path):
        started.set()
        assert not log_path.name.startswith("kreview-")
        return {"status": "report", "report": "Landing conflicts:\n- x"}
    monkeypatch.setattr(conflicts, "run", fake_conflicts)
    monkeypatch.setattr(runner, "record_telemetry", lambda c, r: None)
    status = [runner.STATUS_CLEAN]

    def fake_review(config, change, worktree_dir, log_path, session):
        assert started.wait(5), "conflict step did not start"
        return runner.ReviewResult(change, status[0])
    monkeypatch.setattr(runner, "run_review", fake_review)
    config = _config(tmp_path)
    result = runner._review_and_cleanup(config, _change(),
                                        tmp_path / "wt", cleanup=False)
    assert result.conflicts["status"] == "report"
    status[0] = runner.STATUS_FAILED
    started.clear()
    result = runner._review_and_cleanup(config, _change(),
                                        tmp_path / "wt", cleanup=False)
    assert result.conflicts is None
    config.conflicts = False
    status[0] = runner.STATUS_CLEAN
    monkeypatch.setattr(conflicts, "run", lambda *a: 1 / 0)
    monkeypatch.setattr(runner, "run_review",
                        lambda *a, **kw: runner.ReviewResult(
                            a[1], runner.STATUS_CLEAN))
    result = runner._review_and_cleanup(config, _change(),
                                        tmp_path / "wt", cleanup=False)
    assert result.conflicts is None
