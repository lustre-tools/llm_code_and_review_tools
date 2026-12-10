"""Batch merges (conflicts.py BATCH_MERGES): an octopus merge change that
collects the next -next batch. It never lands; a change is also landed
on its commit, as on -next, and the open changes in it are members."""

import pytest

from gerrit_cli.commands._helpers import error_code_for
from gerrit_cli.commands.conflicts import run_conflicts
from gerrit_cli.conflict_human import render
from gerrit_cli.conflict_report import compact
from gerrit_cli.conflicts import (
    BATCH_ENV, BATCH_MERGES, Batch, ConflictRepoError, batch_merges, check_conflicts,
    read_batches, Repo,
)
from gerrit_cli.errors import ErrorCode
from gerrit_cli.tests.test_conflicts_cmd import (  # noqa: F401
    NOW, READY, VETO, FakeRest, setup,
)
from gerrit_cli.tests.test_graph_conflicts import (  # noqa: F401
    _queue, _text, gerrit, local,
)

NAME = "master-next-next"


def _series(gerrit):
    """Three series under batch merge 900: 10 (a.c line 2), 20 -> 21
    (b.c lines 3 and 6) and 30 (a.c line 15)."""
    s1 = gerrit.change(10, gerrit.master, {"a.c": _text({2: "s1"})})
    s2 = gerrit.change(20, gerrit.master, {"b.c": _text({3: "s2"})})
    s2b = gerrit.change(21, s2.commit, {"b.c": _text({3: "s2", 6: "s2b"})})
    s3 = gerrit.change(30, gerrit.master, {"a.c": _text({15: "s3"})})
    b = gerrit.merge(900, [s1.commit, s2b.commit, s3.commit])
    return s1, s2, s2b, s3, b


def _batch(b, s1, s2, s2b, s3, members=None, series=None):
    s1, s2, s2b, s3 = s1.commit, s2.commit, s2b.commit, s3.commit
    return Batch(900, 1, NAME, b.commit, frozenset({b.commit}),
                 members if members is not None else {10: None, 20: None, 21: None, 30: None},
                 series if series is not None else [
                     [(10, s1)], [(20, s2), (21, s2b)], [(30, s3)]])


def _check(gerrit, local, patches, batch, next_branch=None):
    return check_conflicts(Repo(local), str(gerrit.path), "master", patches, gerrit.owner,
                           workers=2, batches=[batch], next_branch=next_branch)


# ─── the engine ─────────────────────────────────────────────────────────

def test_a_change_lands_after_the_batch_members(gerrit, local):
    s1, s2, s2b, s3, b = _series(gerrit)
    clash = gerrit.change(100, gerrit.master, {"a.c": _text({15: "t"})})
    fine = gerrit.change(101, gerrit.master, {"a.c": _text({8: "t"})})
    out = _check(gerrit, local, [s1, s2, s2b, s3, clash, fine], _batch(b, s1, s2, s2b, s3))
    assert out["results"]["100"]["status"] == "clean"  # on master
    [nn] = out["batches"]
    assert {k: nn[k] for k in ("name", "cn", "ps", "tip", "onto", "lands")} == {
        "name": NAME, "cn": 900, "ps": 1, "tip": b.commit, "onto": "master",
        "lands": [10, 20, 21, 30]}
    res = nn["results"]
    # the member it collides with is named
    assert res["100"] == {"status": "conflict", "files": ["a.c"],
                          "with": [{"cn": 30, "files": ["a.c"]}]}
    assert res["101"] == {"status": "clean"}
    assert res["10"] == res["20"] == res["21"] == res["30"] == {"status": "member"}


def test_the_branch_moving_on_is_no_conflict(gerrit, local):
    """The batch was built on an older master; 100 edits next to a line
    master changed since. Picked onto the batch commit it would conflict
    with that old line; landed, it does not."""
    s1, s2, s2b, s3, b = _series(gerrit)
    gerrit.advance({"a.c": _text({11: "m"})})
    t = gerrit.change(100, gerrit.master, {"a.c": _text({11: "m", 12: "t"})})
    nn = _check(gerrit, local, [s1, s2, s2b, s3, t], _batch(b, s1, s2, s2b, s3))["batches"][0]
    assert nn["results"]["100"] == {"status": "clean"}
    assert "behind" not in nn


def test_a_member_that_does_not_apply_blames_the_batch(gerrit, local):
    s1, s2, s2b, s3, b = _series(gerrit)
    gerrit.advance({"a.c": _text({15: "m"})})
    t = gerrit.change(100, gerrit.master, {"a.c": _text({15: "m", 8: "t"})})
    nn = _check(gerrit, local, [s1, s2, s2b, s3, t], _batch(b, s1, s2, s2b, s3))["batches"][0]
    assert nn["does_not_apply"] == {"cn": 30, "files": ["a.c"]}
    assert "100" not in nn["results"] and nn["results"]["30"] == {"status": "member"}
    assert "lands" not in nn


def test_members_queued_in_next_are_not_picked_again(gerrit, local):
    s1, s2, s2b, s3, b = _series(gerrit)
    _queue(gerrit, [(30, {"a.c": _text({15: "s3"})})])
    t = gerrit.change(100, gerrit.master, {"a.c": _text({8: "t"})})
    nn = _check(gerrit, local, [s1, s2, s2b, t], _batch(b, s1, s2, s2b, s3),
                next_branch="master-next")["batches"][0]
    assert (nn["onto"], nn["lands"]) == ("master-next", [10, 20, 21])
    assert nn["results"]["100"] == {"status": "clean"}


def test_a_change_queued_in_next_is_not_picked_again(gerrit, local):
    """40 is in master-next (not in the batch); a later -next commit
    rewrites its line, so picking 40 again would fail."""
    s1, s2, s2b, s3, b = _series(gerrit)
    _queue(gerrit, [(40, {"a.c": _text({8: "q"})}), (41, {"a.c": _text({8: "q2"})})])
    q = gerrit.change(40, gerrit.master, {"a.c": _text({8: "q"})})
    t = gerrit.change(100, q.commit, {"a.c": _text({8: "q", 18: "t"})})
    out = _check(gerrit, local, [s1, s2, s2b, s3, q, t], _batch(b, s1, s2, s2b, s3),
                 next_branch="master-next")
    assert out["next"]["results"]["100"] == {"status": "clean"}
    res = out["batches"][0]["results"]
    assert res["40"] == {"status": "queued"} and res["100"] == {"status": "clean"}


def test_with_on_a_target_stacked_on_a_member(gerrit, local):
    """101 on member 21 collides with member 30: 30 is tried with 20 and
    21 below 101, which its diff needs."""
    s1, s2, s2b, s3, b = _series(gerrit)
    t = gerrit.change(101, s2b.commit, {"b.c": _text({3: "s2", 6: "s2b", 7: "t"}),
                                        "a.c": _text({15: "t"})})
    r = _check(gerrit, local, [s1, s2, s2b, s3, t],
               _batch(b, s1, s2, s2b, s3))["batches"][0]["results"]["101"]
    assert r == {"status": "conflict", "files": ["a.c"], "with": [{"cn": 30, "files": ["a.c"]}]}


def test_with_on_a_member_whose_base_is_in_another_series(gerrit, local):
    """Batch parents 11 and 12 both stand on 10, which the walk puts in
    11's series only: 12 is tried on 10."""
    x = gerrit.change(10, gerrit.master, {"a.c": _text({4: "x"})})
    a = gerrit.change(11, x.commit, {"a.c": _text({4: "x", 20: "a"})})
    y = gerrit.change(12, x.commit, {"a.c": _text({4: "x", 5: "b", 6: "b"})})
    m = gerrit.merge(900, [a.commit, y.commit])
    batch = Batch(900, 1, NAME, m.commit, frozenset({m.commit}), {10: None, 11: None, 12: None},
                  [[(10, x.commit), (11, a.commit)], [(12, y.commit)]])
    t = gerrit.change(100, gerrit.master, {"a.c": _text({7: "t"})})
    r = _check(gerrit, local, [t], batch)["batches"][0]["results"]["100"]
    assert r == {"status": "conflict", "files": ["a.c"], "with": [{"cn": 12, "files": ["a.c"]}]}


def test_an_older_patchset_in_the_batch_is_named(gerrit, local):
    s1, s2, s2b, s3, b = _series(gerrit)
    s3v2 = gerrit.change(30, gerrit.master, {"a.c": _text({15: "s3v2"})}, ps=2)
    out = _check(gerrit, local, [s3v2], _batch(b, s1, s2, s2b, s3, {30: 1}))
    assert out["batches"][0]["results"]["30"] == {"status": "member", "member_ps": 1}


def test_a_stack_lands_without_its_members(gerrit, local):
    """101 on member 21: 21 is in the batch, only 101's own diff is
    picked."""
    s1, s2, s2b, s3, b = _series(gerrit)
    t = gerrit.change(101, s2b.commit, {"b.c": _text({3: "s2", 6: "s2b", 9: "t"})})
    out = _check(gerrit, local, [s2, s2b, t], _batch(b, s1, s2, s2b, s3))
    assert out["batches"][0]["results"]["101"] == {"status": "clean"}


def test_a_change_on_the_batch_merge(gerrit, local):
    """Tried on the branch with its own diff alone, and after the
    members with that diff."""
    s1, s2, s2b, s3, b = _series(gerrit)
    t = gerrit.change(110, b.commit, {"a.c": _text({2: "s1", 15: "s3", 18: "t"}),
                                      "b.c": _text({3: "s2", 6: "s2b"})})
    out = _check(gerrit, local, [s1, s2, s2b, s3, t], _batch(b, s1, s2, s2b, s3))
    assert out["results"]["110"] == {"status": "clean", "base": {"cn": 900, "status": "NEW"}}
    assert out["batches"][0]["results"]["110"] == {"status": "clean"}


def test_no_batches_no_key(gerrit, local):
    t = gerrit.change(100, gerrit.master, {"a.c": _text({8: "t"})})
    out = check_conflicts(Repo(local), str(gerrit.path), "master", [t], gerrit.owner,
                          workers=2)
    assert "batches" not in out


# ─── the list and reading it ────────────────────────────────────────────

def test_the_list_defaults_and_the_environment_replaces_it():
    assert batch_merges({}) == BATCH_MERGES == {72334: NAME}
    assert batch_merges({BATCH_ENV: ""}) == {}
    assert batch_merges({BATCH_ENV: " 72334=master-next-next, 72400=foo ,"}) == {
        72334: NAME, 72400: "foo"}
    with pytest.raises(ConflictRepoError, match="'72400' is not CHANGE=NAME"):
        batch_merges({BATCH_ENV: "72400"})


def _rest(gerrit, batch_status="NEW"):
    rest = FakeRest(gerrit)
    s1, s2, s2b, s3, b = _series(gerrit)
    s3v2 = gerrit.change(30, gerrit.master, {"a.c": _text({15: "s3v2"})}, ps=2)
    rest.add(10, [s1], ["a.c"])
    rest.add(20, [s2], ["b.c"], status="MERGED")
    rest.add(21, [s2b], ["b.c"])
    rest.add(30, [s3, s3v2], ["a.c"])
    rest.add(900, [b], ["a.c", "b.c"], status=batch_status)
    return rest, b


def test_members_are_the_open_changes_in_it(gerrit):
    rest, b = _rest(gerrit)
    batches, skipped = read_batches(rest.get, "fs/lustre-release", "master",
                                    {900: NAME, 901: "gone"})
    [nn] = batches
    assert (nn.cn, nn.ps, nn.name, nn.commit) == (900, 1, NAME, b.commit)
    assert nn.members == {10: None, 21: None, 30: 1}  # 20 merged
    assert [[n for n, _c in chain] for chain in nn.series] == [[10], [21], [30]]
    assert nn.series[2][0][1] != rest.changes[30]["current_revision"]  # ps1, in the batch
    assert skipped == [{"cn": 901, "name": "gone", "reason": "not found"}]


def test_an_open_change_below_a_landed_one_is_a_member(gerrit):
    """21 was cherry-picked before its parent 20."""
    rest = FakeRest(gerrit)
    s1, s2, s2b, s3, b = _series(gerrit)
    rest.add(10, [s1], ["a.c"])
    rest.add(20, [s2], ["b.c"])
    rest.add(21, [s2b], ["b.c"], status="MERGED")
    rest.add(30, [s3], ["a.c"])
    rest.add(900, [b], ["a.c", "b.c"])
    [nn], _ = read_batches(rest.get, "fs/lustre-release", "master", {900: NAME})
    assert nn.members == {10: None, 20: None, 30: None}
    assert nn.series == [[(10, s1.commit)], [(20, s2.commit)], [(30, s3.commit)]]


@pytest.mark.parametrize("status", ["MERGED", "ABANDONED"])
def test_a_closed_batch_is_skipped(gerrit, status):
    rest, _b = _rest(gerrit, status)
    assert read_batches(rest.get, "fs/lustre-release", "master", {900: NAME}) == (
        [], [{"cn": 900, "name": NAME, "reason": status.lower()}])


def test_a_batch_on_another_branch_is_skipped(gerrit):
    rest, _b = _rest(gerrit)
    assert read_batches(rest.get, "fs/lustre-release", "b2_17", {900: NAME})[0] == []


# ─── gerrit conflicts ───────────────────────────────────────────────────

def _uploaded(gerrit, rest, **kw):
    s1, s2, s2b, s3, b = _series(gerrit)
    rest.add(10, [s1], ["a.c"])
    rest.add(20, [s2], ["b.c"])
    rest.add(21, [s2b], ["b.c"])
    rest.add(30, [s3], ["a.c"], **kw)
    rest.add(900, [b], ["a.c", "b.c"], hashtags=["fortestonly"])
    return s1, s2, s2b, s3, b


def _target(gerrit, rest, edits, cn=100, parent=None, **kw):
    t = gerrit.change(cn, parent or gerrit.master, {"a.c": _text(edits)})
    rest.add(cn, [t], ["a.c"], **kw)
    return t


def run(client, local, change=100, batches=None, full=True):
    out = run_conflicts(client, str(local), str(change), None, 30, [], False, False, NOW,
                        batches={900: NAME} if batches is None else batches)
    return out if full else compact(out)


def test_a_target_that_lands_on_the_batch(setup):
    gerrit, local, client = setup
    _uploaded(gerrit, client.rest)
    _target(gerrit, client.rest, {8: "T"})
    out = run(client, local)
    assert out["batch_merges"] == {"900": NAME}
    assert out["batches"] == {NAME: {"cn": 900, "ps": 1, "status": "clean"}}
    text = render(compact(out), False)
    assert "master-next: not checked" in text
    assert f"\n{NAME}: lands cleanly" in text


def test_a_target_that_conflicts_on_the_batch(setup):
    """Member 30 is old and has a Code-Review -1: tried anyway, as a
    -next change would be, and the target moves."""
    gerrit, local, client = setup
    _uploaded(gerrit, client.rest, labels=VETO, age_days=90)
    _target(gerrit, client.rest, {15: "T"})
    out = run(client, local)
    assert out["batches"][NAME] == {"cn": 900, "ps": 1, "status": "conflict", "files": ["a.c"],
                                    "with": [{"cn": 30, "files": ["a.c"]}]}
    [c] = out["conflicts"]
    assert (c["cn"], c["tier"], c["batch"], c["fix_side"]) == (30, "batch", NAME, "target")
    text = render(compact(out), False)
    assert f"{NAME}: CONFLICTS with 30 in a.c" in text
    assert f"in {NAME} · conflicts in both landing orders" in text


def test_without_the_batch_the_member_is_dropped(setup):
    gerrit, local, client = setup
    _uploaded(gerrit, client.rest, labels=VETO, age_days=90)
    _target(gerrit, client.rest, {15: "T"})
    out = run(client, local, batches={})
    assert out["conflicts"] == [] and out["batches"] == {} and out["batch_merges"] == {}
    # 30 is too old to be found at all; 10 is
    assert out["counts"]["candidates"] == 1 and out["skipped"] == []


def test_members_rank_below_next_and_above_blockers(setup):
    gerrit, local, client = setup
    _uploaded(gerrit, client.rest)
    _target(gerrit, client.rest, {15: "T"}, hashtags=["218_review_blocker"])
    q = gerrit.change(200, gerrit.master, {"a.c": _text({15: "Q"})})
    client.rest.add(200, [q], ["a.c"], hashtags=["218_review_blocker"])
    out = run(client, local)
    assert [(c["cn"], c["tier"], c["fix_side"]) for c in out["conflicts"]] == [
        (30, "batch", "target"), (200, "lands-first", "coordinate")]
    # a member against a blocker: the blocker moves
    out = run(client, local, change=30)
    assert out["tier_of_target"] == "batch"
    assert {c["cn"]: c["fix_side"] for c in out["conflicts"]} == {100: "candidate",
                                                                  200: "candidate"}


def test_a_member_queued_in_next_stays_next(setup):
    gerrit, local, client = setup
    _uploaded(gerrit, client.rest)
    _target(gerrit, client.rest, {15: "T"})
    _queue(gerrit, [(30, {"a.c": _text({15: "s3"})})])
    [c] = run(client, local)["conflicts"]
    assert (c["cn"], c["tier"]) == (30, "frozen") and "batch" not in c


def test_a_target_in_the_batch(setup):
    gerrit, local, client = setup
    _uploaded(gerrit, client.rest)
    out = run(client, local, change=21)
    assert out["batches"][NAME] == {"cn": 900, "ps": 1, "status": "member"}
    assert f"{NAME}: in it already" in render(compact(out), False)


def test_a_target_whose_older_patchset_is_in_the_batch(setup):
    gerrit, local, client = setup
    s1, s2, s2b, s3, b = _uploaded(gerrit, client.rest)
    s3v2 = gerrit.change(30, gerrit.master, {"a.c": _text({15: "s3v2"})}, ps=2)
    client.rest.add(30, [s3, s3v2], ["a.c"])
    out = run(client, local, change=30)
    assert out["batches"][NAME] == {"cn": 900, "ps": 1, "status": "member", "member_ps": 1}
    assert f"{NAME}: in it at PS1, current PS2" in render(compact(out), False)


def test_checking_the_batch_merge_refuses(setup):
    gerrit, local, client = setup
    _uploaded(gerrit, client.rest)
    with pytest.raises(ConflictRepoError) as e:
        run(client, local, change=900)
    assert str(e.value) == (f"900 is {NAME} (a batch merge); it never lands. Run it on a "
                            f"change to see whether it lands on {NAME}.")
    assert error_code_for(e.value) == ErrorCode.INVALID_INPUT


def test_a_target_on_the_batch_merge(setup):
    gerrit, local, client = setup
    *_s, b = _uploaded(gerrit, client.rest)
    _target(gerrit, client.rest, {2: "s1", 15: "s3", 18: "T"}, cn=110, parent=b.commit)
    out = run(client, local, change=110)
    assert out["own_stack"]["parents"] == [{"cn": 900, "batch": NAME}]
    assert out["on_branch"]["status"] == "clean"
    assert out["batches"][NAME]["status"] == "clean"
    assert f"on {NAME} (900; never lands)" in render(compact(out), False)


def test_the_environment_names_the_batches(setup, monkeypatch):
    gerrit, local, client = setup
    _uploaded(gerrit, client.rest)
    _target(gerrit, client.rest, {8: "T"})
    monkeypatch.setenv(BATCH_ENV, "900=next-batch,901=gone")
    out = run_conflicts(client, str(local), "100", None, 30, [], False, False, NOW)
    assert out["batch_merges"] == {"900": "next-batch", "901": "gone"}
    assert list(out["batches"]) == ["next-batch"]
    assert out["batches_skipped"] == [{"cn": 901, "name": "gone", "reason": "not found"}]
    assert "batches_skipped" not in compact(out)
    monkeypatch.setenv(BATCH_ENV, "")
    out = run_conflicts(client, str(local), "100", None, 30, [], False, False, NOW)
    assert out["batch_merges"] == {} and out["batches"] == {}


def test_a_batch_that_does_not_apply_is_no_verdict_on_the_target(setup):
    gerrit, local, client = setup
    _uploaded(gerrit, client.rest)
    gerrit.advance({"a.c": _text({15: "m"})})
    _target(gerrit, client.rest, {15: "m", 8: "T"})
    out = run(client, local)
    assert out["batches"][NAME] == {"cn": 900, "ps": 1, "status": "batch-does-not-apply",
                                    "at": {"cn": 30, "files": ["a.c"]}}
    assert (f"{NAME}: not checked, the batch does not apply (30 in a.c)"
            in render(compact(out), False))


def test_a_target_blocked_by_its_parent_names_the_member(setup):
    gerrit, local, client = setup
    _uploaded(gerrit, client.rest)
    p = _target(gerrit, client.rest, {15: "P"}, cn=99)
    _target(gerrit, client.rest, {15: "P", 8: "T"}, parent=p.commit)
    out = run(client, local)
    assert out["batches"][NAME] == {"cn": 900, "ps": 1, "status": "blocked", "by": 99,
                                    "with": [{"cn": 30, "files": ["a.c"]}]}
    assert (f"{NAME}: BLOCKED by 99 (a change below it does not apply); it conflicts with "
            "30 in a.c") in render(compact(out), False)


def test_a_target_queued_in_next(setup):
    gerrit, local, client = setup
    _uploaded(gerrit, client.rest)
    _target(gerrit, client.rest, {8: "T"})
    _queue(gerrit, [(100, {"a.c": _text({8: "T"})})])
    out = run(client, local)
    assert out["batches"][NAME] == {"cn": 900, "ps": 1, "status": "queued"}
    assert f"{NAME}: in master-next already" in render(compact(out), False)

