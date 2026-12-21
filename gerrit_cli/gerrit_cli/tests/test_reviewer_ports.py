"""reviewer-candidates on a port of a master change to another branch, the
reviewers of the other ports and the people of the master change come
first."""

import json
from types import SimpleNamespace

import pytest

from gerrit_cli import cli
from gerrit_cli.commands.reviewer_candidates import cmd_reviewer_candidates
from gerrit_cli.commands.reviewer_load import balance
from gerrit_cli.commands.reviewer_ports import master_number, port_marks

from .test_reviewer_candidates import FakeClient, repo  # noqa: F401

MASTER = 67210
MASTER_ID = "I" + "a" * 40
PORT_MESSAGE = ("LU-1 llite: thing\n\nText.\n\n"
                f"Lustre-change: https://review.whamcloud.com/{MASTER}\n"
                "Lustre-commit: 0123456789abcdef\n\n"
                "Change-Id: I" + "b" * 40 + "\n")

OLEG = {"_account_id": 112, "name": "Oleg Drokin",
        "email": "green@whamcloud.com", "username": "green"}
JIAN = {"_account_id": 2, "name": "Jian Yu", "email": "yujian@whamcloud.com"}
BRUNO = {"_account_id": 5, "name": "Bruno Master", "email": "bruno@example.com"}
ZED = {"_account_id": 7, "name": "Zed Port", "email": "zed@example.com"}
AMY = {"_account_id": 8, "name": "Amy Voted", "email": "amy@example.com"}
MALOO = {"_account_id": 3, "name": "Maloo", "email": "maloo@whamcloud.com",
         "username": "maloo"}
PORTER = {"_account_id": 9, "name": "patrick bot"}


def _change(number, branch, status, message, reviewers, votes,
            project="fs/lustre-release", change_id="I" + "c" * 40,
            owner=PORTER, author=None, submitter=None):
    out = {
        "_number": number, "project": project, "branch": branch,
        "status": status, "subject": "LU-1 llite: thing",
        "change_id": change_id, "owner": owner,
        "current_revision": "r",
        "revisions": {"r": {"commit": {
            "message": message,
            "author": author or {"name": "", "email": ""}}}},
        "reviewers": {"REVIEWER": reviewers},
        "labels": {"Code-Review": {"all": [
            dict(a, value=v) for a, v in votes]}},
    }
    if submitter:
        out["submitter"] = submitter
    return out


class PortClient(FakeClient):
    """The port 69999 on b2_16, its master change, and other ports."""

    def __init__(self, message=PORT_MESSAGE, by_message=None, by_id=None):
        self.message = message
        self.queries = []
        b2_14 = _change(71335, "b2_14", "NEW", PORT_MESSAGE.replace(
            "b" * 40, "d" * 40), [ZED, AMY, MALOO], [(ZED, 0), (AMY, 1)])
        # Oleg landed it, and Quiet never voted on it.
        lts = _change(71400, "b2_15", "MERGED", "LU-1 x\n\nChange-Id: "
                      + MASTER_ID + "\n",
                      [AMY, OLEG, {"_account_id": 4, "name": "Quiet"}],
                      [(AMY, 2), (OLEG, 2)],
                      project="fs/lustre-release", change_id=MASTER_ID,
                      submitter=OLEG)
        mention = _change(71500, "master", "NEW",
                          f"LU-2 y\n\nSee https://review.whamcloud.com/{MASTER}"
                          "\n", [JIAN], [(JIAN, 1)])
        self.by_message = [b2_14, mention] if by_message is None else by_message
        self.by_id = [lts] if by_id is None else by_id

    def get_change(self, change_number, options=None):
        if change_number == MASTER:
            return _change(
                MASTER, "master", "MERGED", "LU-1 llite: thing\n",
                [OLEG, JIAN, BRUNO, MALOO, {"_account_id": 4, "name": "Quiet"}],
                [(OLEG, 2), (JIAN, 1), (MALOO, 0)],
                project="fs/lustre-release", change_id=MASTER_ID,
                owner=BRUNO, author={"name": BRUNO["name"],
                                     "email": BRUNO["email"]},
                submitter=OLEG)
        out = super().get_change(change_number, options)
        out["revisions"]["abc"]["commit"]["message"] = self.message
        return out

    def search_changes(self, query, limit=25, start=0, options=None):
        self.queries.append(query)
        if query.startswith("message:"):
            assert f"review.whamcloud.com/{MASTER}" in query
            return self.by_message
        assert query.startswith(f"change:{MASTER_ID}")
        return self.by_id


def _run(monkeypatch, capsys, repo, client, **overrides):
    monkeypatch.setattr(cli, "GerritCommentsClient", lambda *a, **k: client)
    monkeypatch.setattr(cli.GerritCommentsClient, "parse_gerrit_url",
                        FakeClient.parse_gerrit_url, raising=False)
    args = dict(url="69999", paths=None, repo=str(repo), ref="HEAD",
                months=12, limit=10, exclude=None, brief=False, pretty=False)
    args.update(overrides)
    with pytest.raises(SystemExit) as done:
        cmd_reviewer_candidates(SimpleNamespace(**args))
    out = json.loads(capsys.readouterr().out)
    return done.value.code, out.get("data", out)


@pytest.mark.parametrize("value, number", [
    ("https://review.whamcloud.com/67210", 67210),
    ("https://review.whamcloud.com/c/fs/lustre-release/+/67210", 67210),
    ("https://review.whamcloud.com/c/fs/lustre-release/+/67210/3", 67210),
    ("http://review.whamcloud.com/#/c/12345/", 12345),
    ("67210", 67210),
    ("TBD", None),
])
def test_master_number_reads_each_trailer_form(value, number):
    assert master_number(f"x\n\nLustre-change: {value}\nChange-Id: I1\n") == number


def test_a_change_without_the_trailer_is_not_a_port():
    assert master_number("LU-1 x\n\nFixes: 0123456789ab\n") is None


def test_ports_come_first_then_the_master_change(monkeypatch, capsys, repo):
    client = PortClient()
    code, data = _run(monkeypatch, capsys, repo, client)
    assert code == 0
    names = [c["name"] for c in data["candidates"]]
    # Port reviewers first (Amy is on two ports), then the master
    # change's author and reviewer by score, then the history ranking.
    assert names[:4] == ["Amy Voted", "Zed Port", "Jian Yu", "Bruno Master"]
    by_name = {c["name"]: c for c in data["candidates"]}
    assert by_name["Amy Voted"]["ports"] == [71335, 71400]
    assert by_name["Amy Voted"]["port_waiting"] == 0
    assert by_name["Zed Port"]["ports"] == [71335]
    assert by_name["Zed Port"]["port_waiting"] == 1
    assert by_name["Bruno Master"]["master"] == "author"
    assert by_name["Jian Yu"]["master"] == "reviewer"
    assert by_name["Jian Yu"]["score"] > 0
    # The submitter's +2 lands the change; a bot and a reviewer who did
    # not vote are not master reviewers.
    assert "master" not in by_name.get("Oleg Drokin", {})
    assert "ports" not in by_name.get("Oleg Drokin", {})
    assert "Maloo" not in names and "Quiet" not in names
    master = data["master_change"]
    assert master["submitter"]["name"] == "Oleg Drokin"
    assert [r["name"] for r in master["reviewers"]] == ["Jian Yu"]
    # The change that only mentions the URL is not a port.
    assert [p["number"] for p in data["ports"]] == [71335, 71400]
    assert all("-status:abandoned" in q for q in client.queries)


def test_a_named_gatekeeper_is_not_a_master_reviewer(monkeypatch, capsys,
                                                     repo):
    code, data = _run(monkeypatch, capsys, repo, PortClient(),
                      gatekeeper=["yujian@whamcloud.com"])
    assert code == 0
    jian = next(c for c in data["candidates"] if c["name"] == "Jian Yu")
    assert "master" not in jian


def test_an_excluded_master_author_stays_excluded(monkeypatch, capsys, repo):
    code, data = _run(monkeypatch, capsys, repo, PortClient(),
                      exclude=["bruno@example.com"])
    assert code == 0
    assert "Bruno Master" not in [c["name"] for c in data["candidates"]]
    bruno = next(e for e in data["excluded"] if e["name"] == "Bruno Master")
    assert bruno["master"] == "author"


def test_no_trailer_marks_nobody(monkeypatch, capsys, repo):
    client = PortClient(message="LU-1 llite: thing\n\nText.\n")
    code, data = _run(monkeypatch, capsys, repo, client)
    assert code == 0
    assert "master_change" not in data and "ports" not in data
    assert client.queries == []
    assert all("master" not in c and "ports" not in c
               for c in data["candidates"])


def test_paths_without_a_change_search_nothing(monkeypatch, capsys, repo):
    client = PortClient()
    code, data = _run(monkeypatch, capsys, repo, client, url=None,
                      paths=["lustre/llite/file.c"])
    assert code == 0
    assert "ports" not in data and client.queries == []


def test_summary_shows_the_ports_and_the_marks(monkeypatch, capsys, repo):
    code, data = _run(monkeypatch, capsys, repo, PortClient(), summary=True)
    assert code == 0
    assert data["master_change"] == f"{MASTER} master MERGED"
    assert data["ports"] == [
        "71335 fs/lustre-release b2_14 NEW: Zed Port, Amy Voted(+1)",
        "71400 fs/lustre-release b2_15 MERGED: Amy Voted(+2)"]
    assert data["eligible"][0].endswith("port:71335,71400")
    # Jian Yu is on the change, so not in eligible.
    assert data["eligible"][2].startswith("3 Bruno Master")
    assert data["eligible"][2].endswith("master:author")


def test_a_named_gatekeeper_is_not_a_port_reviewer(monkeypatch, capsys,
                                                    repo):
    code, data = _run(monkeypatch, capsys, repo, PortClient(),
                      gatekeeper=["Zed Port"])
    assert code == 0
    # No history on the files and no mark: not listed.
    assert "Zed Port" not in [c["name"] for c in data["candidates"]]


def test_marks_merge_for_one_person_on_two_ports():
    master = {"author": {"name": "A", "email": "a@x"},
              "reviewers": [{"name": "A", "email": "a@x", "vote": 1}]}
    marks = port_marks(master, [])
    assert [m[2] for m in marks] == [{"master": "author"},
                                     {"master": "reviewer"}]


def test_an_ask_on_another_port_counts_as_the_same_ask():
    def person(name, port_waiting=0):
        out = {"name": name, "score": 4,
               "asked": {"asked": 6, "answered": 6, "pending": 6,
                         "asked_14d": 0},
               "load": {"window_days": 30, "waiting": 6, "reviewed": 3,
                        "reviewed_active": 5}}
        if port_waiting:
            out["ports"] = [71335]
            out["port_waiting"] = port_waiting
        return out
    plain, port = person("Plain"), person("Port", port_waiting=1)
    ordered = balance([plain, port])
    assert plain["hold"] and not port["hold"]
    assert [c["name"] for c in ordered] == ["Port", "Plain"]
    assert port["factors"]["queue"] > plain["factors"]["queue"]
