"""reviewer-candidates --load and --asked: the same experts were asked for
every change in an area, and some were asked a dozen times without ever
answering."""

import json
from datetime import UTC, datetime

import pytest

from gerrit_cli.commands import reviewer_load
from gerrit_cli.commands.reviewer_load import (
    AskedError,
    account_load,
    activity,
    add_gerrit_load,
    balance,
    read_asked,
    resolve_account,
    weigh,
)

from .test_reviewer_candidates import _run, repo  # noqa: F401


class LoadClient:
    """Accounts by email or name, and a count per query."""

    def __init__(self, accounts, counts):
        self.accounts = accounts      # [{_account_id, name, email}]
        self.counts = counts          # {(account_id, "waiting"|"reviewed"): n}
        self.queries = []

    def search_accounts(self, name=None, email=None, username=None, limit=10):
        if email:
            return [{"_account_id": a["_account_id"]} for a in self.accounts
                    if a["email"] == email]
        if username:
            return [{"_account_id": a["_account_id"]} for a in self.accounts
                    if a.get("username") == username]
        wanted = name.strip('"').lower()
        return [a for a in self.accounts if wanted in a["name"].lower()]

    def search_all(self, query, max_results=500, page_size=100, options=None):
        self.queries.append(query)
        who = int(query.split("user=")[1].split()[0])
        kind = "waiting" if query.startswith("reviewer:") else "reviewed"
        return [{}] * min(max_results, self.counts.get((who, kind), 0))


def test_account_by_alias_email_then_by_exact_name():
    client = LoadClient(
        [{"_account_id": 117, "name": "Andreas Dilger",
          "email": "adilger@thelustrecollective.com"},
         {"_account_id": 5, "name": "Jian Yu", "email": "yujian@whamcloud.com"},
         {"_account_id": 6, "name": "Jian Yuan", "email": "jy@example.com"}],
        {})
    # The old address is not registered; the newer alias is.
    assert resolve_account(client, {
        "name": "Andreas Dilger", "email": "adilger@whamcloud.com",
        "aliases": {"emails": ["adilger@thelustrecollective.com",
                               "adilger@whamcloud.com"]}}) == 117
    # No email matches: one account whose whole name is theirs.
    assert resolve_account(client, {"name": "Jian Yu",
                                    "email": "jian.yu@other.org"}) == 5
    assert resolve_account(client, {"name": "Nobody", "email": ""}) is None


def test_account_named_with_the_parts_run_together():
    # Di Wang's account is named "wangdi"; Gerrit's name search finds it.
    class Client(LoadClient):
        def search_accounts(self, name=None, email=None, username=None,
                            limit=10):
            return [] if email or username else self.accounts

    who = {"name": "Di Wang", "email": "ddiwang@google.com"}
    wangdi = {"_account_id": 803, "name": "wangdi", "email": "d@example.com"}
    assert resolve_account(Client([wangdi], {}), who) == 803
    # Two such accounts, or only a longer name: nobody.
    other = {"_account_id": 9, "name": "diwang", "email": "w@example.com"}
    assert resolve_account(Client([wangdi, other], {}), who) is None
    longer = {"_account_id": 10, "name": "wangdingle", "email": "l@example.com"}
    assert resolve_account(Client([longer], {}), who) is None


def test_account_by_username_from_an_old_email_local_part():
    # Alex Zhuravlev: the history has bzzz@whamcloud.com, not a registered
    # email, and his Gerrit name does not match the history's; the username
    # bzzz (the old email's local part) still finds the account.
    client = LoadClient(
        [{"_account_id": 119, "name": "Alex Zhuravlev", "username": "bzzz",
          "email": "azhuravlev@thelustrecollective.com"}],
        {})
    assert resolve_account(client, {
        "name": "Alexey Zhuravlev", "email": "bzzz@whamcloud.com"}) == 119
    # A local part matching no username still resolves to nobody.
    assert resolve_account(client, {
        "name": "Alexey Zhuravlev", "email": "nobody@whamcloud.com"}) is None


def test_gerrit_load_counts_queue_and_votes_and_survives_one_failure():
    client = LoadClient(
        [{"_account_id": 931, "name": "Timothy Day", "email": "t@x"}],
        {(931, "waiting"): 81, (931, "reviewed"): 177})
    people = [{"name": "Timothy Day", "email": "t@x", "score": 40},
              {"name": "Ghost", "email": "g@x", "score": 9}]
    add_gerrit_load(client, people)
    assert people[0]["account_id"] == 931
    assert people[0]["load"] == {"window_days": 30, "waiting": 81,
                                 "reviewed": 177}
    waiting = next(q for q in client.queries if q.startswith("reviewer:"))
    assert "-owner:931" in waiting and "-is:wip" in waiting
    assert "-label:Code-Review=ANY,user=931" in waiting
    assert people[1]["load"] is None
    assert people[1]["load_error"] == "no unambiguous Gerrit account"


def test_counts_at_gerrits_cap_are_marked():
    client = LoadClient([{"_account_id": 117, "name": "A", "email": "a@x"}],
                        {(117, "waiting"): 900, (117, "reviewed"): 900})
    people = [{"name": "A", "email": "a@x", "score": 1}]
    add_gerrit_load(client, people)
    assert people[0]["load"]["capped_at"] == 500


def test_the_expert_with_a_queue_of_asks_yields_to_a_free_one():
    busy = {"name": "Busy", "score": 100, "asked": {
        "asked": 20, "answered": 8, "pending": 5, "asked_14d": 8}}
    free = {"name": "Free", "score": 36, "asked": None}
    novice = {"name": "Novice", "score": 1, "asked": None}
    ordered = balance([busy, free, novice])
    assert [c["name"] for c in ordered] == ["Free", "Busy", "Novice"]
    assert busy["hold"] is None
    assert busy["factors"]["asks"] == round(1 / (1 + (5 + 4) / 3), 2)


NOW = datetime(2026, 11, 3, 20, tzinfo=UTC)


def test_holds_go_last_with_their_reasons():
    silent = {"name": "Silent", "score": 400, "asked": {
        "asked": 17, "answered": 0, "pending": 2, "asked_14d": 1,
        "last_asked": "2026-10-30T00:00:00Z"}}
    swamped = {"name": "Swamped", "score": 400, "asked": {
        "asked": 29, "answered": 4, "pending": 23, "asked_14d": 18}}
    absent = {"name": "Absent", "score": 400,
              "load": {"window_days": 30, "waiting": 3, "reviewed": 0},
              "asked": {"asked": 1, "answered": 0, "pending": 1,
                        "asked_14d": 1, "last_asked": "2026-11-01T00:00:00Z"}}
    fine = {"name": "Fine", "score": 4}
    ordered = balance([silent, swamped, absent, fine], now=NOW)
    assert ordered[0]["name"] == "Fine"
    assert silent["hold"] == ["asked 17 times, answered none; last asked 5 days ago"]
    assert swamped["hold"] == ["23 asks already waiting on them"]
    assert absent["hold"] == [
        "no Code-Review vote on Gerrit in 30 days; last asked 3 days ago"]


def test_someone_who_seldom_reviews_is_asked_again_after_a_while():
    seldom = {"name": "Seldom", "score": 100,
              "load": {"window_days": 30, "waiting": 51, "reviewed": 3},
              "asked": {"asked": 17, "answered": 0, "pending": 1,
                        "asked_14d": 0, "last_asked": "2026-10-10T00:00:00Z"}}
    never = {"name": "Never asked", "score": 100,
             "load": {"window_days": 30, "waiting": 3, "reviewed": 0}}
    balance([seldom, never], now=NOW)
    assert seldom["hold"] is None and never["hold"] is None
    assert seldom["factors"]["answers"] == 0.5
    assert seldom["factors"]["queue"] == 0.5
    assert never["factors"]["queue"] == 0.5


def test_someone_who_never_votes_is_not_the_freest_reviewer():
    # 54493: an author with no Code-Review vote and nothing waiting read as
    # queue 1.0 and outranked reviewers who answer (fb-e6e4b77e00df).
    author = {"name": "Author only", "score": 8, "reviewed": 0,
              "load": {"window_days": 30, "waiting": 0, "reviewed": 0}}
    active = {"name": "Active", "score": 9, "reviewed": 4,
              "load": {"window_days": 30, "waiting": 10, "reviewed": 10}}
    ordered = balance([author, active], asked={"people": []}, now=NOW)
    assert [c["name"] for c in ordered] == ["Active", "Author only"]
    assert author["hold"] is None
    assert author["factors"]["queue"] == 0.5


def test_the_gatekeeper_is_held():
    oleg = {"name": "Oleg Drokin", "score": 422, "reviewed": 207,
            "review_share": 0.96}
    few = {"name": "Few", "score": 6, "reviewed": 3, "review_share": 1.0}
    balance([oleg, few])
    assert oleg["hold"] == ["on nearly every commit: the gatekeeper who lands them"]
    assert few["hold"] is None


def test_someone_who_reviews_a_lot_carries_more_asks_unheld():
    asks = {"asked": 36, "answered": 20, "pending": 13, "asked_14d": 13}
    prolific = {"name": "Andreas", "score": 286, "asked": dict(asks),
                "load": {"window_days": 30, "waiting": 255, "reviewed": 355}}
    sparse = {"name": "Sparse", "score": 286, "asked": dict(asks),
              "load": {"window_days": 30, "waiting": 10, "reviewed": 12}}
    balance([prolific, sparse])
    assert prolific["hold"] is None
    assert prolific["factors"]["asks"] == round(1 / (1 + 19.5 / 35.5), 2)
    assert sparse["hold"] == ["13 asks already waiting on them"]
    # fb-b8acde1d1a59: the threshold is shown, so a null hold at 31
    # pending is explained (83 = a week of 355 votes in 30 days).
    assert (prolific["hold_at"], sparse["hold_at"]) == (83, 6)
    # A week of a prolific reviewer's votes does hold them.
    flooded = dict(prolific, asked=dict(asks, pending=90))
    balance([flooded])
    assert flooded["hold"] == ["90 asks already waiting on them"]


def test_never_answering_holds_only_someone_who_reviews_little():
    asks = {"asked": 17, "answered": 0, "pending": 2, "asked_14d": 1,
            "last_asked": "2026-11-01T00:00:00Z"}
    busy = {"name": "Busy", "score": 9, "asked": dict(asks),
            "load": {"window_days": 30, "waiting": 30, "reviewed": 150}}
    idle = {"name": "Idle", "score": 9, "asked": dict(asks),
            "load": {"window_days": 30, "waiting": 51, "reviewed": 3}}
    balance([busy, idle], now=NOW)
    assert busy["hold"] is None and busy["factors"]["answers"] == 0.11
    assert idle["hold"] == ["asked 17 times, answered none; last asked 3 days ago"]


def test_queue_against_rate():
    _, factors, _ = weigh({"score": 4, "load": {
        "window_days": 30, "waiting": 51, "reviewed": 3}})
    assert factors["queue"] == round(4 / 55, 2)


def test_asked_matched_by_account_email_then_name():
    asked = {"by": "Patrickbot", "people": [
        {"account_id": 117, "name": "A D", "asked": 3, "answered": 3,
         "pending": 0, "asked_14d": 1},
        {"email": "Yujian@Whamcloud.com", "name": "x", "asked": 2,
         "answered": 1, "pending": 1, "asked_14d": 0},
        {"name": "Mikhail Pershin", "asked": 1, "answered": 0,
         "pending": 1, "asked_14d": 1}]}
    a = {"name": "Andreas", "account_id": 117, "score": 9}
    j = {"name": "Jian", "email": "yujian@whamcloud.com", "score": 9}
    m = {"name": "mikhail  pershin", "score": 9}
    n = {"name": "Neil", "score": 9}
    balance([a, j, m, n], asked)
    assert a["asked"]["asked"] == 3
    assert j["asked"]["pending"] == 1
    assert m["asked"]["asked"] == 1
    assert n["asked"] is None


def test_read_asked_refuses_a_bad_file(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{}")
    with pytest.raises(AskedError):
        read_asked(str(bad))
    with pytest.raises(AskedError):
        read_asked(str(tmp_path / "missing.json"))


def test_command_orders_by_balanced_with_asked(
    monkeypatch, capsys, repo, tmp_path,  # noqa: F811
):
    code, plain = _run(monkeypatch, capsys, repo)
    assert code == 0 and plain["order"] == "score"
    top = plain["candidates"][0]
    asks = tmp_path / "asks.json"
    asks.write_text(json.dumps({"by": "Patrickbot", "generated_at": "t",
                                "people": [{
                                    "email": top["email"], "name": top["name"],
                                    "asked": 9, "answered": 0, "pending": 7,
                                    "asked_14d": 3}]}))
    code, data = _run(monkeypatch, capsys, repo, asked=str(asks))
    assert code == 0
    assert data["order"] == "balanced" and data["asked_by"] == "Patrickbot"
    assert data["candidates"][-1]["name"] == top["name"]
    assert data["candidates"][-1]["hold"]
    code, data = _run(monkeypatch, capsys, repo,
                      asked=str(tmp_path / "none.json"))
    assert code == 4


def test_command_reads_load_through_the_client(monkeypatch, capsys, repo):  # noqa: F811
    seen = []
    monkeypatch.setattr(reviewer_load, "add_gerrit_load",
                        lambda client, people: seen.append(len(people)))
    code, data = _run(monkeypatch, capsys, repo, load=True)
    assert code == 0 and data["order"] == "balanced"
    assert seen == [data["count"]]


def test_compact_keeps_only_what_the_choice_needs(
    monkeypatch, capsys, repo, tmp_path,  # noqa: F811
):
    # The full output ran to ~9 KB on one line and needed jq
    # (fb-dfff59ef3605, fb-07b59bab66e8).
    code, full = _run(monkeypatch, capsys, repo)
    top = full["candidates"][0]
    asks = tmp_path / "asks.json"
    asks.write_text(json.dumps({"by": "Patrickbot", "people": [{
        "email": top["email"], "asked": 3, "answered": 1, "pending": 1,
        "asked_14d": 1, "last_asked": "2026-11-01T00:00:00Z"}]}))
    code, data = _run(monkeypatch, capsys, repo, asked=str(asks), compact=True)
    assert code == 0
    assert data["order"] == "balanced" and data["change_number"] == 69999
    assert "paths" not in data and "commits_examined" not in data
    assert data["on_change"] and all(
        set(p) == {"name", "email", "role"} for p in data["on_change"])
    for entry in data["candidates"]:
        # no_account only on people with no Gerrit account (fb-4354c0d9d048)
        assert (entry["account_id"] is None) == ("no_account" in entry)
        assert set(entry) - {"no_account"} == {
            "name", "email", "account_id", "score", "reviewed",
            "last_reviewed", "on_change", "balanced", "asked", "answered",
            "pending", "last_asked", "hold_at", "hold", "senior",
            "reviews_12m"}
    first = next(c for c in data["candidates"] if c["email"] == top["email"])
    assert (first["asked"], first["answered"], first["pending"]) == (3, 1, 1)
    assert all(set(e) == {"name", "email", "reason"} for e in data["excluded"])
    assert len(json.dumps(data)) < len(json.dumps(full))


class ActivityClient:
    """Counts by query, and the changes a person owns."""

    def __init__(self, votes_30, votes_90, owned):
        self.votes = {"30d": votes_30, "90d": votes_90}
        self.owned = owned
        self.queries = []

    def search_all(self, query, max_results=500, page_size=100, options=None):
        self.queries.append(query)
        if query.startswith("owner:"):
            return self.owned
        if query.startswith("reviewer:"):
            return [{}] * 2
        return [{}] * self.votes["90d" if "-age:90d" in query else "30d"]


def _activity(votes_90, owned):
    client = ActivityClient(0, votes_90, owned)
    return account_load(client, 42), client


def test_no_vote_in_90_days_and_no_own_change_is_inactive_and_held():
    # Andreas, 2026-11-11: people who had left were still added every 14
    # days, weighted down but never dropped.
    load, _ = _activity(0, [])
    assert load["reviewed_active"] == 0 and load["owned_new"] == 0
    gone = {"name": "Gone", "score": 400, "load": load}
    here = {"name": "Here", "score": 1,
            "load": {"window_days": 30, "waiting": 0, "reviewed": 5}}
    ordered = balance([gone, here], now=NOW)
    assert [c["name"] for c in ordered] == ["Here", "Gone"]
    assert gone["inactive"] is True
    assert any(h.startswith("inactive: no Code-Review vote on Gerrit in 90 days")
               for h in gone["hold"])


def test_a_vote_in_90_days_is_active_however_quiet_the_month():
    load, client = _activity(1, [{"created": "2020-01-01 00:00:00.000000000"}])
    assert load["reviewed_active"] == 1 and "owned_new" not in load
    assert not any(q.startswith("owner:") for q in client.queries)
    person = {"name": "Slow", "score": 9, "load": load}
    balance([person], now=NOW)
    assert "inactive" not in person and "newcomer" not in person


def test_someone_who_only_uploads_new_changes_is_a_newcomer_not_held():
    now = datetime.now(UTC)
    recent = now.strftime("%Y-%m-%d %H:%M:%S.000000000")
    # An old change of theirs that someone refreshed does not count.
    load, client = _activity(0, [{"created": recent},
                                 {"created": "2019-05-05 10:00:00.000000000"}])
    assert load["owned_new"] == 1
    owner = next(q for q in client.queries if q.startswith("owner:"))
    assert owner == "owner:42 -age:90d"
    person = {"name": "New", "score": 3, "load": load}
    balance([person], now=now)
    assert person["newcomer"] is True and person["hold"] is None
    assert "inactive" not in person


def test_activity_counts_only_changes_created_in_the_window():
    now = datetime(2026, 11, 11, tzinfo=UTC)
    client = ActivityClient(0, 0, [
        {"created": "2026-11-01 00:00:00.000000000"},
        {"created": "2026-08-01 00:00:00.000000000"},
        {"created": ""}])
    assert activity(client, 7, now=now) == {
        "active_days": 90, "reviewed_active": 0, "owned_new": 1}


def test_table_is_one_short_row_per_candidate_in_ranked_order(
    monkeypatch, capsys, repo, tmp_path,  # noqa: F811
):
    # fb-917223db3df1, fb-65e634ebfa6e, fb-99f81b55c8f6: even --compact
    # was ~12 KB of objects for 20 people; a row each is readable.
    code, full = _run(monkeypatch, capsys, repo)
    asks = tmp_path / "asks.json"
    asks.write_text(json.dumps({"by": "Patrickbot", "people": []}))
    code, comp = _run(monkeypatch, capsys, repo, asked=str(asks), compact=True)
    code, data = _run(monkeypatch, capsys, repo, asked=str(asks), table=True)
    assert code == 0 and "candidates" not in data
    assert "columns" in data and data["order"] == "balanced"
    assert len(data["rows"]) == len(comp["candidates"])
    for rank, (row, cand) in enumerate(zip(data["rows"], comp["candidates"]), 1):
        assert row.startswith(f"{rank} {cand['name']} <{cand['email']}> ")
        assert "\n" not in row and len(row) < 160
    assert all(isinstance(e, str) for e in data["excluded"])
    assert len(json.dumps(data)) < len(json.dumps(comp))
    # Without the flag the output is the full one.
    assert "rows" not in full and "files" in full["candidates"][0]


def test_name_lookup_through_the_real_client_asks_gerrit_for_names():
    # Gerrit's /accounts/ query returns bare _account_ids unless asked for
    # DETAILS, so the exact-name match dropped Vitaly Fertman and Jinshan
    # Xiong ("no unambiguous Gerrit account", fb-c602ac034d37) though
    # find-user resolved each to one account.
    from gerrit_cli.client import GerritCommentsClient

    class Rest:
        def get(self, path):
            if "%40" in path or "username%3A" in path:
                return []
            row = {"_account_id": 135}
            if "o=DETAILS" in path:
                row.update(name="Vitaly Fertman", username="vitaly_fertman")
            return [row]

    client = GerritCommentsClient.__new__(GerritCommentsClient)
    client.rest = Rest()
    assert resolve_account(client, {"name": "Vitaly Fertman",
                                    "email": "c17818@cray.com"}) == 135


def test_order_rules_state_when_unanswered_asks_hold():
    """The help said "asked often and never answering", and a run saw 0 of
    12 answered with no hold and took it for a bug: the rule also needs
    few votes on Gerrit (fb-3edbb26ad2f2)."""
    from gerrit_cli.commands import reviewer_load as rl
    from gerrit_cli.commands.reviewer_candidates import ORDER_RULES
    text = ORDER_RULES["balanced"]
    assert f"asked {rl.HOLD_UNANSWERED_ASKS}+ times" in text
    assert f"under {rl.HOLD_UNANSWERED_REVIEWED} Code-Review votes" in text
    assert f"in {rl.LOAD_DAYS} days" in text
    assert f"{rl.SELDOM_COOLDOWN_DAYS} days after each ask" in text


def test_a_stale_history_email_is_added_by_the_accounts_own(monkeypatch):
    """fb-eda7093d591d: reviewer-candidates listed bzzz@whamcloud.com, which
    resolves to account 119 by username, but find-user and add-reviewer know
    only the registered address; the candidate carries it as add_as."""
    class Detailed(LoadClient):
        def search_accounts(self, name=None, email=None, username=None, limit=10):
            ids = {a["_account_id"] for a in super().search_accounts(
                name=name, email=email, username=username, limit=limit)}
            return [a for a in self.accounts if a["_account_id"] in ids]
    client = Detailed(
        [{"_account_id": 119, "name": "Alex Zhuravlev", "username": "bzzz",
          "email": "azhuravlev@thelustrecollective.com"},
         {"_account_id": 931, "name": "Timothy Day", "username": "tday",
          "email": "t@x"}],
        {})
    people = [{"name": "Alexey Zhuravlev", "email": "bzzz@whamcloud.com"},
              {"name": "Timothy Day", "email": "t@x"}]
    add_gerrit_load(client, people)
    assert people[0]["account_id"] == 119
    assert people[0]["add_as"] == "azhuravlev@thelustrecollective.com"
    assert "add_as" not in people[1]      # listed email is the account's


def test_summary_is_the_eligible_order_then_held_with_reasons(
    monkeypatch, capsys, repo, tmp_path,  # noqa: F811
):
    """fb-2f3a44bece9a, fb-ecb01caf8cc3, fb-50327d70bed9 and others: even
    --compact ran to 13-27 KB, mostly per-candidate detail; runs wanted the
    eligible people in order, the held ones with their reasons, in a few
    hundred bytes."""
    from .test_reviewer_candidates import _commit
    for when, who in (("2026-09-01T00:00:00", ("Amir Shehata", "as@x.org")),
                      ("2026-09-02T00:00:00", ("Lai Siyao", "ls@x.org"))):
        _commit(repo, "lustre/llite/file.c", ("Some One", "so@x.org"),
                when, reviewers=[who])
    code, full = _run(monkeypatch, capsys, repo)
    top = next(c for c in full["candidates"] if not c["on_change"])
    asks = tmp_path / "asks.json"
    asks.write_text(json.dumps({"by": "Patrickbot", "people": [{
        "email": top["email"], "asked": 20, "answered": 5, "pending": 10,
        "asked_14d": 10, "last_asked": "2026-11-01T00:00:00Z"}]}))
    code, comp = _run(monkeypatch, capsys, repo, asked=str(asks),
                      compact=True)
    code, data = _run(monkeypatch, capsys, repo, asked=str(asks),
                      compact=True, table=True, summary=True)
    assert code == 0 and data["order"] == "balanced"
    assert "candidates" not in data and "order_rule" not in data
    # The order is the tool's own: eligible as the full output lists it.
    names = [row.split(" <")[0].split(" ", 1)[1] for row in data["eligible"]]
    assert names == comp["eligible"]
    for rank, row in enumerate(data["eligible"], 1):
        assert row.startswith(f"{rank} ") and " score=" in row
        assert " bal=" in row and " rev=" in row and "\n" not in row
    # A held person shows the reason, and is not in eligible.
    held = [h for h in data["held"] if h.startswith(top["name"] + " <")]
    assert held and held[0].endswith(": 10 asks already waiting on them")
    assert top["name"] not in names
    assert all(isinstance(e, str) for e in data["on_change"])
    assert all(isinstance(v, list) for v in data["excluded"].values())
    assert data["eligible"] and data["held"]
    assert len(json.dumps(data)) < len(json.dumps(comp)) / 2
    assert len(json.dumps(data)) < len(json.dumps(full)) / 4


def test_summary_of_thirty_people_fits_in_about_two_kb():
    from gerrit_cli.commands.reviewer_candidates import summary_data
    people = []
    for i in range(30):
        people.append({
            "name": f"Person {i:02d}", "email": f"p{i}@example.com",
            "account_id": 1000 + i, "score": 40 - i, "reviewed": 15 - i // 2,
            "last_reviewed": "2026-11-01", "on_change": None,
            "balanced": round(6.0 - i / 10, 2),
            "load": {"waiting": i, "reviewed": 30, "window_days": 30},
            "asked": {"asked": 2, "answered": 1, "pending": 1},
            "hold": ["7 asks already waiting on them"] if i >= 20 else None,
            "files": [{"path": f"lustre/llite/f{j}.c", "reviewed": 2,
                       "authored": 1} for j in range(8)],
            "factors": {"queue": 0.5, "asks": 0.8, "answers": 1.0},
        })
    data = {"change_number": 1, "order": "balanced", "candidates": people,
            "excluded": [{"name": "Maloo", "reason": "bot"},
                         {"name": "Owner", "reason": "owner"}],
            "held_omitted": [{"name": "Gate Keeper", "email": "g@x",
                              "hold": ["on nearly every commit"]}]
            + [{"name": f"Busy {i}", "email": f"b{i}@x",
                "hold": [f"{i} asks already waiting on them"]}
               for i in range(10, 60)],
            "maintainers": [{"name": "Person 03", "role": "R", "rank": 4},
                            {"name": "Person 25", "role": "M", "rank": 26},
                            {"name": "Old Hand", "role": "R", "rank": None}]}
    out = summary_data(data, [("Rev Iewer", "r@x", "REVIEWER")])
    assert [r.split(" ")[2] for r in out["eligible"]] == [
        f"{i:02d}" for i in range(20)]
    assert out["eligible"][0].startswith("1 Person 00 <p0@example.com> #1000 ")
    # Those --limit cut are names under a reason, not a line each.
    assert len(out["held"]) == 10
    assert out["held_omitted"] == {
        "on nearly every commit": ["Gate Keeper"],
        "N asks already waiting on them": [f"Busy {i}" for i in range(10, 60)]}
    assert out["maintainers"] == ["Person 03 R eligible:4",
                                  "Person 25 M held", "Old Hand R not_listed"]
    assert out["excluded"] == {"bot": ["Maloo"], "owner": ["Owner"]}
    assert out["on_change"] == ["Rev Iewer REVIEWER"]
    # About 120 bytes a person: ~1.2 KB at the default --limit 10.
    # The 51 that --limit cut add their names, under 20 bytes each.
    omitted = len(json.dumps(out.pop("held_omitted")))
    assert omitted < 1000
    assert len(json.dumps(out)) < 4000
    assert len(json.dumps(out)) < len(json.dumps(data)) / 5


def test_a_named_gatekeeper_is_held_and_turns_the_guess_off():
    named = {"name": "Few", "score": 6, "reviewed": 3, "review_share": 0.1,
             "gatekeeper": True}
    oleg = {"name": "Oleg Drokin", "score": 422, "reviewed": 207,
            "review_share": 0.96}
    balance([named, oleg], guess_gatekeeper=False)
    assert named["hold"] == ["named as the gatekeeper who lands the commits"]
    assert oleg["hold"] is None


def test_rank_candidates_marks_a_named_gatekeeper_by_email_or_name():
    from gerrit_cli.commands.reviewer_candidates import rank_candidates
    commits = [{"name": n, "email": e, "date": "2026-01-01", "files": ["a.c"],
                "reviewers": [("Gate Keeper", "gate@example.com")]}
               for n, e in (("A", "a@example.com"), ("B", "b@example.com"))]
    for who in ("gate@example.com", "Gate Keeper"):
        found, _ = rank_candidates(commits, gatekeepers=[(who, who)])
        marks = {c["name"]: c.get("gatekeeper") for c in found}
        assert marks["Gate Keeper"] is True
        assert not marks["A"]


def test_a_listed_maintainer_is_not_held_as_the_gatekeeper():
    maintainers = [{"name": "Oleg Drokin", "email": "green@example.com"}]
    guessed = {"name": "Oleg Drokin", "email": "green@example.com",
               "score": 422, "reviewed": 207, "review_share": 0.96}
    named = {"name": "Gate", "email": "gate@example.com", "score": 6,
             "reviewed": 3, "review_share": 0.1, "gatekeeper": True,
             "aliases": {"names": ["Gate"], "emails": ["g@example.com"]}}
    other = {"name": "Other", "email": "o@example.com", "score": 5,
             "reviewed": 20, "review_share": 0.9, "gatekeeper": True}
    balance([guessed, named, other], maintainers=maintainers + [
        {"name": "G", "email": "g@example.com"}])
    assert guessed["hold"] is None
    assert named["hold"] is None
    assert other["hold"] == ["named as the gatekeeper who lands the commits"]


def test_a_named_person_outside_the_history_gets_a_hold_state(
    monkeypatch, capsys, repo, tmp_path,  # noqa: F811
):
    """fb-0db49db0e879: a series reviewer who never touched the files was
    in no list, so the run could not read whether he was held."""
    code, plain = _run(monkeypatch, capsys, repo)
    top = plain["candidates"][0]
    asks = tmp_path / "asks.json"
    asks.write_text(json.dumps({"by": "Patrickbot", "people": [
        {"email": "bzzz@example.com", "name": "Alex Z", "asked": 40,
         "answered": 4, "pending": 36, "asked_14d": 5}]}))
    code, data = _run(monkeypatch, capsys, repo, asked=str(asks),
                      person=["bzzz@example.com", top["name"]])
    assert code == 0
    alex, listed = data["people"]
    assert alex["where"] == "no history on these files"
    assert "36 asks already waiting" in " ".join(alex["hold"])
    assert listed["where"] == "listed" and listed["rank"] >= 1
    code, data = _run(monkeypatch, capsys, repo, person=["bzzz@example.com"])
    assert data["people"][0]["hold"].startswith("unknown")
