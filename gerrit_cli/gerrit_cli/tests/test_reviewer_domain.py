"""reviewer-candidates --email-domain: keep only people whose Gerrit
account's preferred email has one of the given domains."""

import json
from types import SimpleNamespace

import pytest

from gerrit_cli import cli
from gerrit_cli.commands.reviewer_candidates import cmd_reviewer_candidates
from gerrit_cli.commands.reviewer_load import (
    filter_by_domain,
    normalize_domains,
)

from .test_reviewer_candidates import FakeClient, repo  # noqa: F401


class DomainClient(FakeClient):
    """The change, plus accounts as Gerrit returns them with o=DETAILS."""

    def __init__(self, accounts, fail=()):
        self.accounts = accounts      # {name: {_account_id, name, email}}
        self.fail = set(fail)
        self.looked_up = []

    def search_accounts(self, name=None, email=None, username=None, limit=10):
        if name:
            wanted = name.strip('"')
            self.looked_up.append(wanted)
            if wanted in self.fail:
                raise RuntimeError("Gerrit 503")
            account = self.accounts.get(wanted)
            return [account] if account else []
        return []


def _run_with(monkeypatch, capsys, repo, client, **overrides):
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


ACCOUNTS = {
    # The match ignores case.
    "Andreas Dilger": {"_account_id": 1, "name": "Andreas Dilger",
                       "email": "adilger@DDN.com"},
    # A subdomain is not the domain.
    "Jian Yu": {"_account_id": 2, "name": "Jian Yu",
                "email": "yujian@lab.ddn.com"},
    # Neil Brown has no account.
}


def test_keeps_the_domain_and_excludes_the_rest_with_a_reason(
    monkeypatch, capsys, repo,
):
    client = DomainClient(ACCOUNTS)
    code, data = _run_with(monkeypatch, capsys, repo, client,
                           email_domain=["@ddn.com"])
    assert code == 0
    assert [c["name"] for c in data["candidates"]] == ["Andreas Dilger"]
    assert data["candidates"][0]["account_id"] == 1
    assert data["candidates"][0]["add_as"] == "adilger@DDN.com"
    assert data["email_domains"] == ["ddn.com"]
    reasons = {e["name"]: (e["reason"], e.get("account_email"))
               for e in data["excluded"]}
    assert reasons["Jian Yu"] == ("domain", "yujian@lab.ddn.com")
    assert reasons["Neil Brown"] == ("no_account", None)


def test_an_account_without_an_email_is_excluded(monkeypatch, capsys, repo):
    accounts = dict(ACCOUNTS, **{"Jian Yu": {"_account_id": 2,
                                             "name": "Jian Yu"}})
    client = DomainClient(accounts)
    code, data = _run_with(monkeypatch, capsys, repo, client,
                           email_domain=["lab.ddn.com"])
    assert code == 0
    assert data["candidates"] == []
    reasons = {e["name"]: e["reason"] for e in data["excluded"]}
    assert reasons["Jian Yu"] == "domain"
    assert reasons["Andreas Dilger"] == "domain"


def test_the_filter_acts_before_the_cut(monkeypatch, capsys, repo):
    # Jian Yu ranks below Andreas Dilger; a filter after a cut of 1 would
    # leave nobody.
    accounts = dict(ACCOUNTS, **{"Jian Yu": {"_account_id": 2,
                                             "name": "Jian Yu",
                                             "email": "j@whamcloud.com"}})
    client = DomainClient(accounts)
    code, data = _run_with(monkeypatch, capsys, repo, client, limit=1,
                           widen_to=0, email_domain=["whamcloud.com"])
    assert code == 0
    assert [c["name"] for c in data["candidates"]] == ["Jian Yu"]


def test_a_failed_lookup_ends_the_command(monkeypatch, capsys, repo):
    client = DomainClient(ACCOUNTS, fail={"Jian Yu"})
    code, data = _run_with(monkeypatch, capsys, repo, client,
                           email_domain=["ddn.com"])
    assert code != 0
    assert "503" in str(data)


def test_without_the_option_no_account_is_read(monkeypatch, capsys, repo):
    client = DomainClient(ACCOUNTS)
    code, data = _run_with(monkeypatch, capsys, repo, client)
    assert code == 0
    assert client.looked_up == []
    assert "email_domains" not in data


def test_lookups_stop_when_the_pool_is_full():
    people = [{"name": f"P{i}", "email": ""} for i in range(20)]
    accounts = {p["name"]: {"_account_id": i + 1, "name": p["name"],
                            "email": f"p{i}@ddn.com"}
                for i, p in enumerate(people)}
    client = DomainClient(accounts)
    kept, dropped, unchecked = filter_by_domain(
        client, people, ["ddn.com"], lambda kept: len(kept) >= 2, {})
    # One batch of parallel lookups fills a pool of 2.
    assert len(client.looked_up) == 8
    assert [p["name"] for p in kept][:2] == ["P0", "P1"]
    assert dropped == [] and unchecked == 12


def test_the_cache_saves_a_second_lookup():
    people = [{"name": "A", "email": ""}]
    client = DomainClient({"A": {"_account_id": 1, "name": "A",
                                 "email": "a@ddn.com"}})
    cache = {}
    filter_by_domain(client, people, ["ddn.com"], lambda k: False, cache)
    filter_by_domain(client, [dict(people[0])], ["ddn.com"],
                     lambda k: False, cache)
    assert client.looked_up == ["A"]


def test_domains_are_normalized_and_checked():
    assert normalize_domains(["DDN.com", "@ddn.com", "whamcloud.com"]) == [
        "ddn.com", "whamcloud.com"]
    for bad in ["", "@", "a@b.com", "d dn.com"]:
        with pytest.raises(ValueError):
            normalize_domains([bad])
