"""reviewer-candidates --fixes: the author of a commit the change fixes
knows the bug best, so they come first."""

import json
import subprocess
from types import SimpleNamespace

import pytest

from gerrit_cli import cli
from gerrit_cli.commands.reviewer_candidates import cmd_reviewer_candidates
from gerrit_cli.commands.reviewer_load import balance

from .test_reviewer_candidates import _commit, FakeClient, repo  # noqa: F401
from .test_reviewer_domain import DomainClient

ZED = ("Zed New", "zed@ddn.com")


def _head(repo):
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          check=True, capture_output=True,
                          text=True).stdout.strip()


def _with_message(client, message):
    change = client.get_change

    def get_change(change_number, options=None):
        out = change(change_number, options)
        out["revisions"]["abc"]["commit"]["message"] = message
        return out
    client.get_change = get_change
    return client


def _run(monkeypatch, capsys, repo, client, **overrides):
    monkeypatch.setattr(cli, "GerritCommentsClient", lambda *a, **k: client)
    monkeypatch.setattr(cli.GerritCommentsClient, "parse_gerrit_url",
                        FakeClient.parse_gerrit_url, raising=False)
    args = dict(url="69999", paths=None, repo=str(repo), ref="HEAD",
                months=12, limit=10, exclude=None, brief=False, pretty=False,
                fixes=True)
    args.update(overrides)
    with pytest.raises(SystemExit) as done:
        cmd_reviewer_candidates(SimpleNamespace(**args))
    out = json.loads(capsys.readouterr().out)
    return done.value.code, out.get("data", out)


@pytest.fixture
def fixed(repo):
    """A commit by someone with no history on the change's files."""
    _commit(repo, "lustre/ptlrpc/other.c", ZED, "2026-09-06T00:00:00")
    return _head(repo)


def test_the_fixes_author_comes_first_without_history(
    monkeypatch, capsys, repo, fixed,
):
    client = _with_message(FakeClient(), (
        "LU-1 llite: thing\n\nText.\n\n"
        f'Fixes: {fixed[:12]} ("LU-1 test: change")\n'
        'Fixes: 0123456789ab ("not here")\n'))
    code, data = _run(monkeypatch, capsys, repo, client)
    assert code == 0
    first = data["candidates"][0]
    assert (first["name"], first["fixes"], first["score"]) == (
        "Zed New", True, 0)
    assert all("fixes" not in c for c in data["candidates"][1:])
    assert data["fixes"][0]["name"] == "Zed New"
    assert data["fixes"][0]["commit"] == fixed[:12]
    assert data["fixes"][1] == {"commit": "0123456789ab", "found": False}


def test_a_fixes_author_with_history_moves_to_the_top(
    monkeypatch, capsys, repo,
):
    # Neil Brown authored the first commit on file.c and ranks below
    # Andreas Dilger by score.
    sha = subprocess.run(
        ["git", "-C", str(repo), "log", "--format=%H", "--author=Neil",
         "--", "lustre/tests/sanity.sh"],
        check=True, capture_output=True, text=True).stdout.split()[0]
    client = _with_message(FakeClient(), f"x\n\nFixes: {sha[:12]}\n")
    code, data = _run(monkeypatch, capsys, repo, client)
    assert code == 0
    assert data["candidates"][0]["name"] == "Neil Brown"
    assert data["candidates"][0]["score"] > 0
    assert data["candidates"][1]["name"] == "Andreas Dilger"


def test_an_excluded_fixes_author_stays_excluded(monkeypatch, capsys, repo):
    # The change's commit author wrote the fixed commit.
    sha = subprocess.run(
        ["git", "-C", str(repo), "log", "--format=%H", "--author=Marc"],
        check=True, capture_output=True, text=True).stdout.split()[0]
    client = _with_message(FakeClient(), f"x\n\nFixes: {sha[:12]}\n")
    code, data = _run(monkeypatch, capsys, repo, client)
    assert code == 0
    assert "Marc Vef" not in [c["name"] for c in data["candidates"]]
    marc = next(e for e in data["excluded"] if e["name"] == "Marc Vef")
    assert marc["reason"] == "commit_author" and marc["fixes"] is True


def test_the_domain_filter_applies_to_a_fixes_author(
    monkeypatch, capsys, repo, fixed,
):
    client = _with_message(
        DomainClient({"Zed New": {"_account_id": 7, "name": "Zed New",
                                  "email": "zed@other.org"}}),
        f"x\n\nFixes: {fixed[:12]}\n")
    code, data = _run(monkeypatch, capsys, repo, client,
                      email_domain=["ddn.com"])
    assert code == 0
    assert "Zed New" not in [c["name"] for c in data["candidates"]]
    zed = next(e for e in data["excluded"] if e["name"] == "Zed New")
    assert (zed["reason"], zed["fixes"]) == ("domain", True)


def test_a_fixes_author_does_not_stop_the_window_widening(
    monkeypatch, capsys, repo, fixed,
):
    client = _with_message(FakeClient(), f"x\n\nFixes: {fixed[:12]}\n")
    code, data = _run(monkeypatch, capsys, repo, client)
    assert code == 0
    # Two people with history not on the change: under 3, so widened.
    assert data["widened_from"] == 12


def test_fixes_needs_a_change(monkeypatch, capsys, repo):
    code, data = _run(monkeypatch, capsys, repo, FakeClient(), url=None,
                      paths=["lustre/llite/file.c"])
    assert code != 0
    assert "--fixes" in data["message"]


def test_without_the_option_nobody_is_marked(monkeypatch, capsys, repo, fixed):
    client = _with_message(FakeClient(), f"x\n\nFixes: {fixed[:12]}\n")
    code, data = _run(monkeypatch, capsys, repo, client, fixes=False)
    assert code == 0
    assert "fixes" not in data
    assert "Zed New" not in [c["name"] for c in data["candidates"]]


def test_balance_puts_fixes_first_but_a_hold_still_holds():
    def person(name, score, fixes=False, pending=0):
        out = {"name": name, "score": score,
               "asked": {"asked": pending, "answered": 0,
                         "pending": pending, "asked_14d": 0}}
        if fixes:
            out["fixes"] = True
        return out
    expert = person("Expert", 100)
    author = person("Author", 1, fixes=True)
    held = person("Held", 1, fixes=True, pending=50)
    ordered = balance([expert, held, author])
    assert [c["name"] for c in ordered] == ["Author", "Expert", "Held"]
    assert held["hold"]
