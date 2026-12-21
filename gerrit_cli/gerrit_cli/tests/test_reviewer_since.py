"""`gerrit reviewers` says when each reviewer was added.

A run deciding whether a reviewer asked 14 days ago has gone quiet had no
dates from `reviewers` or `info`, and read Gerrit's REST API by hand.
"""

import json
from types import SimpleNamespace

import pytest

from gerrit_cli import cli
from gerrit_cli.commands.reviewers import cmd_reviewers, reviewer_since

ANDREAS = {"_account_id": 1, "name": "Andreas Dilger", "username": "adilger"}
OLEG = {"_account_id": 2, "name": "Oleg Drokin", "username": "green"}
BOT = {"_account_id": 9, "name": "Patrickbot", "username": "patrickbot"}

UPDATES = [
    {"updated": "2026-09-01 10:00:00.000000000", "updated_by": BOT,
     "reviewer": ANDREAS, "state": "CC"},
    {"updated": "2026-09-03 10:00:00.000000000", "updated_by": BOT,
     "reviewer": ANDREAS, "state": "REVIEWER"},
    {"updated": "2026-09-04 10:00:00.000000000", "updated_by": ANDREAS,
     "reviewer": ANDREAS, "state": "REVIEWER"},
    {"updated": "2026-09-02 10:00:00.000000000", "updated_by": BOT,
     "reviewer": OLEG, "state": "REVIEWER"},
    {"updated": "2026-09-05 10:00:00.000000000", "updated_by": BOT,
     "reviewer": OLEG, "state": "REMOVED"},
    {"updated": "2026-09-20 10:00:00.000000000", "updated_by": OLEG,
     "reviewer": OLEG, "state": "REVIEWER"},
]


def test_the_date_is_when_the_current_state_began():
    since = reviewer_since(UPDATES)
    # CC first, then asked to review: the request to review is what counts,
    # and voting later (the same state again) does not move it.
    assert since[1] == ("2026-09-03 10:00:00.000000000", "patrickbot")
    # Removed and added back: the clock starts again.
    assert since[2] == ("2026-09-20 10:00:00.000000000", "green")


class FakeClient:
    def __init__(self, fail=False):
        self.fail = fail

    @staticmethod
    def parse_gerrit_url(url):
        return "https://review.whamcloud.com", 62577

    def get_reviewers(self, change_number):
        return [dict(ANDREAS, approvals={"Code-Review": "0"}), dict(OLEG, approvals={})]

    def get_change(self, change_number, options=None):
        if self.fail:
            raise RuntimeError("no change detail")
        return {"reviewer_updates": UPDATES}

    def get_comments(self, change_number):
        return {}


@pytest.mark.parametrize("fail", [False, True])
def test_reviewers_carries_the_dates_and_still_answers_without_them(
    monkeypatch, capsys, fail,
):
    client = FakeClient(fail)
    monkeypatch.setattr(cli, "GerritCommentsClient", lambda *a, **k: client)
    monkeypatch.setattr(cli.GerritCommentsClient, "parse_gerrit_url",
                        FakeClient.parse_gerrit_url, raising=False)
    with pytest.raises(SystemExit) as done:
        cmd_reviewers(SimpleNamespace(url="62577", pretty=False))
    assert done.value.code == 0
    out = json.loads(capsys.readouterr().out)
    data = out.get("data", out)
    first = data["reviewers"][0]
    if fail:
        assert "added_at" not in first
    else:
        assert first["added_at"] == "2026-09-03 10:00:00.000000000"
        assert first["added_by"] == "patrickbot"


def test_reviewers_gives_the_quiet_days_as_of_now(monkeypatch, capsys):
    """71911: a run checking the 14-day quiet rule crossed it by half an hour,
    with the prompt's date a day behind; reviewers now says how long."""
    from datetime import datetime, timezone

    from gerrit_cli.commands.reviewers import reviewer_age
    now = datetime(2026, 9, 17, 22, 0, tzinfo=timezone.utc)
    assert reviewer_age("2026-09-03 10:00:00.000000000", None, now) == (14.5, 14.5)
    assert reviewer_age("2026-09-03 10:00:00.000000000",
                        {"date": "2026-09-10 22:00:00.000000000"}, now) == (14.5, 7.0)
    assert reviewer_age(None, None, now) == (None, None)
    client = FakeClient()
    monkeypatch.setattr(cli, "GerritCommentsClient", lambda *a, **k: client)
    monkeypatch.setattr(cli.GerritCommentsClient, "parse_gerrit_url",
                        FakeClient.parse_gerrit_url, raising=False)
    with pytest.raises(SystemExit):
        cmd_reviewers(SimpleNamespace(url="62577", pretty=False))
    out = json.loads(capsys.readouterr().out)
    data = out.get("data", out)
    assert data["as_of"]
    assert data["reviewers"][0]["days_quiet"] >= 14
