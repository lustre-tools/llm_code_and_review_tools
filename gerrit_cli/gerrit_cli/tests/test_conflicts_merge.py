"""Changes on a merge change (conflicts.py): a merge commit uploaded so a
change can be built on two series never lands; the change on it lands
after both series, one after the other."""

import pytest

from gerrit_cli.conflicts import MERGE_REASON, Repo, check_conflicts
from gerrit_cli.tests.test_graph_conflicts import (  # noqa: F401
    _check, _git, _queue, _text, gerrit, local,
)

# a.c: series 1 edits lines 2 and 4, series 2 edits b.c line 3; the
# change on the merge edits a.c line 10 and rewrites series 2's line,
# which only applies once series 2 is there
S1 = {2: "s1a", 4: "s1b"}


def _series(gerrit, s2_status="NEW"):
    a = gerrit.change(10, gerrit.master, {"a.c": _text({2: "s1a"})})
    b = gerrit.change(11, a.commit, {"a.c": _text(S1)})
    c = gerrit.change(20, gerrit.master, {"b.c": _text({3: "s2"})}, status=s2_status)
    m = gerrit.merge(70, [b.commit, c.commit])
    t = gerrit.change(100, m.commit, {"a.c": _text({**S1, 10: "t"}), "b.c": _text({3: "t"})})
    return a, b, c, m, t


def test_a_change_on_a_merge_lands_after_both_series(gerrit, local):
    a, b, c, m, t = _series(gerrit)
    res = _check(gerrit, local, [a, b, c, t])["results"]
    assert res["100"] == {"status": "clean", "under": 20, "on_merge": {
        "cn": 70, "parents": [{"cn": 11, "status": "in-flight"},
                              {"cn": 20, "status": "in-flight"}]}}
    assert res["20"] == {"status": "clean"}  # series 2 alone is untouched


def test_the_merge_change_itself_never_lands(gerrit, local):
    a, b, c, m, t = _series(gerrit)
    res = _check(gerrit, local, [a, b, c, m, t])["results"]
    assert res["70"] == {"status": "skipped", "reason": MERGE_REASON}
    assert res["100"]["status"] == "clean" and res["100"]["under"] == 20


def test_without_the_second_series_the_change_does_not_apply(gerrit, local):
    """The own diff rewrites series 2's line: it applies only after it."""
    a, b, c, m, t = _series(gerrit)
    gerrit.advance({"b.c": _text({3: "master"})})
    res = _check(gerrit, local, [a, b, c, t])["results"]
    assert res["20"]["status"] == "conflict"
    assert res["100"] == {"status": "blocked", "by": 20, "under": 20,
                          "on_merge": res["100"]["on_merge"]}


def test_series_that_conflict_with_each_other(gerrit, local):
    a = gerrit.change(10, gerrit.master, {"a.c": _text({5: "s1"})})
    c = gerrit.change(20, gerrit.master, {"a.c": _text({5: "s2"})})
    m = gerrit.merge(70, [a.commit, c.commit], files={"a.c": _text({5: "both"})})
    t = gerrit.change(100, m.commit, {"a.c": _text({5: "both", 12: "t"})})
    res = _check(gerrit, local, [a, c, t])["results"]
    assert res["10"]["status"] == res["20"]["status"] == "clean"
    assert res["100"] == {"status": "conflict", "files": ["a.c"], "under": 20,
                          "merge_conflict": {"at": 20, "files": ["a.c"]},
                          "on_merge": {"cn": 70, "parents": [
                              {"cn": 10, "status": "in-flight"},
                              {"cn": 20, "status": "in-flight"}]}}


def test_a_landed_merge_parent_drops_out(gerrit, local):
    a, b, c, m, t = _series(gerrit, s2_status="MERGED")
    gerrit.advance({"b.c": _text({3: "s2"})})  # cherry-picked: a new commit
    res = _check(gerrit, local, [a, b, t])["results"]
    assert res["100"] == {"status": "clean", "under": 11, "on_merge": {
        "cn": 70, "parents": [{"cn": 11, "status": "in-flight"},
                              {"cn": 20, "status": "landed"}]}}


def test_both_merge_parents_landed(gerrit, local):
    a = gerrit.change(10, gerrit.master, {"a.c": _text({2: "s1"})}, status="MERGED")
    c = gerrit.change(20, gerrit.master, {"b.c": _text({3: "s2"})}, status="MERGED")
    gerrit.advance({"a.c": _text({2: "s1"}), "b.c": _text({3: "s2"})})
    m = gerrit.merge(70, [a.commit, c.commit])
    t = gerrit.change(100, m.commit, {"a.c": _text({2: "s1", 10: "t"}),
                                      "b.c": _text({3: "t"})})
    res = _check(gerrit, local, [t])["results"]
    assert res["100"] == {"status": "clean", "on_merge": {
        "cn": 70, "parents": [{"cn": 10, "status": "landed"},
                              {"cn": 20, "status": "landed"}]}}


def test_a_merge_parent_that_does_not_land_is_the_base(gerrit, local):
    a, b, c, m, t = _series(gerrit, s2_status="ABANDONED")
    res = _check(gerrit, local, [a, b, t])["results"]["100"]
    assert res["on_merge"]["parents"][1] == {"cn": 20, "status": "off-branch"}
    assert res["base"] == {"cn": 20, "status": "ABANDONED"}
    # its line is not there: the own diff conflicts, the base says why
    assert res["status"] == "conflict"


def test_a_change_on_an_octopus_is_tried_alone(gerrit, local):
    ps = [gerrit.change(cn, gerrit.master, {f"{n}.c": _text({1: n})})
          for cn, n in ((10, "x"), (20, "y"), (30, "z"))]
    o = gerrit.merge(80, [p.commit for p in ps])
    t = gerrit.change(100, o.commit, {"a.c": _text({9: "t"})})
    res = _check(gerrit, local, [*ps, o, t])["results"]
    assert res["80"] == {"status": "skipped", "reason": MERGE_REASON}
    assert res["100"] == {"status": "clean", "base": {"cn": 80, "status": "NEW"}}


def test_a_change_above_the_change_on_the_merge(gerrit, local):
    a, b, c, m, t = _series(gerrit)
    u = gerrit.change(101, t.commit, {"a.c": _text({**S1, 10: "t", 12: "u"})})
    res = _check(gerrit, local, [a, b, c, t, u])["results"]
    assert res["101"] == {"status": "clean", "under": 100}


def test_focus_pairs_on_a_merge_find_a_collision_with_a_series(gerrit, local):
    """q collides with series 2's change; the target carries it."""
    a, b, c, m, t = _series(gerrit)
    q = gerrit.change(200, gerrit.master, {"b.c": _text({3: "q"})})
    result = _check(gerrit, local, [a, b, c, t, q], focus={10, 11, 20, 100})
    [pair] = result["focus_pairs"]
    assert pair["other"] == 200 and pair["own_via"] == 20
    assert pair["landing"] == {"target_first": "conflict", "candidate_first": "conflict",
                               "files": ["b.c"]}


def test_master_next_lands_a_change_on_a_merge_after_both_series(gerrit, local):
    a, b, c, m, t = _series(gerrit)
    _queue(gerrit, [(10, {"a.c": _text({2: "s1a"})})])
    result = check_conflicts(Repo(local), str(gerrit.path), "master", [a, b, c, t],
                             gerrit.owner, next_branch="master-next", workers=2)
    nxt = result["next"]["results"]
    assert nxt["10"] == {"status": "queued"}
    assert nxt["100"] == {"status": "clean"}


def test_pairs_are_tried_on_the_combined_series(gerrit, local):
    """y on series 2 and the change on the merge: the merge child's stack
    holds series 2, so they are never paired; z collides with it."""
    a, b, c, m, t = _series(gerrit)
    z = gerrit.change(30, gerrit.master, {"a.c": _text({10: "z"})})
    result = _check(gerrit, local, [a, b, c, t, z])
    assert (100, 30, ["a.c"]) in [(p["a"], p["b"], p["files"]) for p in result["pairs"]] \
        or (30, 100, ["a.c"]) in [(p["a"], p["b"], p["files"]) for p in result["pairs"]]


def test_a_change_on_an_old_patchset_of_the_merge_change(gerrit, local):
    """100 sits on ps1 of merge 70, which is at ps2: the merge it sits on
    still names 70, and it lands after both series."""
    a, b, c, m1, t = _series(gerrit)
    m2 = gerrit.merge(70, [b.commit, c.commit], ps=2, files={"a.c": _text(S1),
                                                           "b.c": _text({3: "s2", 20: "m"})})
    res = _check(gerrit, local, [a, b, c, m2, t])["results"]
    assert res["70"] == {"status": "skipped", "reason": MERGE_REASON}
    assert res["100"]["status"] == "clean" and res["100"]["on_merge"]["cn"] == 70
    assert [p["cn"] for p in res["100"]["on_merge"]["parents"]] == [11, 20]


def test_old_parent_above_merge_child(gerrit, local):
    """U sits on T ps1; T ps2 rewrote line 12 which U edits next to.
    U lands with T ps1 -> cause should be 'parent'."""
    a = gerrit.change(10, gerrit.master, {"a.c": _text({3: "a"})})
    b = gerrit.change(20, gerrit.master, {"b.c": _text({3: "b"})})
    m = gerrit.merge(70, [a.commit, b.commit])
    # T touches line 3 context of series 1 (a.c) and line 12
    t1 = gerrit.change(100, m.commit, {"a.c": _text({3: "a", 4: "t", 12: "t1"}), "b.c": _text({3: "b"})})
    t2 = gerrit.change(100, m.commit, {"a.c": _text({3: "a", 4: "t", 12: "t2"}), "b.c": _text({3: "b"})}, ps=2)
    u = gerrit.change(101, t1.commit, {"a.c": _text({3: "a", 4: "t", 12: "t1", 13: "u"}), "b.c": _text({3: "b"})})
    r = _check(gerrit, local, [a, b, t2, u])
    assert r["results"]["101"].get("parent") == {"cn": 100, "files": ["a.c"]}


def test_old_parent_plain_control(gerrit, local):
    """Same without a merge: the plain stack a -> t -> u."""
    a = gerrit.change(10, gerrit.master, {"a.c": _text({3: "a"})})
    t1 = gerrit.change(100, a.commit, {"a.c": _text({3: "a", 4: "t", 12: "t1"})})
    t2 = gerrit.change(100, a.commit, {"a.c": _text({3: "a", 4: "t", 12: "t2"})}, ps=2)
    u = gerrit.change(101, t1.commit, {"a.c": _text({3: "a", 4: "t", 12: "t1", 13: "u"})})
    r = _check(gerrit, local, [a, t2, u])
    assert r["results"]["101"].get("parent") == {"cn": 100, "files": ["a.c"]}


def _pairs(r):
    return sorted((p["a"], p["b"], p["files"]) for p in r["pairs"])


def test_pairs_merge_double_report(gerrit, local):
    """Z (20) collides with series-2 change B (30) only; T (100) on
    merge(A=10, B=30) edits b.c far away."""
    a = gerrit.change(10, gerrit.master, {"a.c": _text({2: "a"})})
    b = gerrit.change(30, gerrit.master, {"b.c": _text({3: "b"})})
    m = gerrit.merge(70, [a.commit, b.commit])
    t = gerrit.change(100, m.commit, {"a.c": _text({2: "a"}), "b.c": _text({3: "b", 12: "t"})})
    z = gerrit.change(20, gerrit.master, {"b.c": _text({3: "z"})})
    r = _check(gerrit, local, [a, b, t, z])
    assert _pairs(r) == [(20, 30, ["b.c"])]


def test_pairs_plain_control(gerrit, local):
    b = gerrit.change(30, gerrit.master, {"b.c": _text({3: "b"})})
    t = gerrit.change(100, b.commit, {"b.c": _text({3: "b", 12: "t"})})
    z = gerrit.change(20, gerrit.master, {"b.c": _text({3: "z"})})
    r = _check(gerrit, local, [b, t, z])
    assert _pairs(r) == [(20, 30, ["b.c"])]


def test_pairs_plain_control_lower_first(gerrit, local):
    """plain stack whose bottom number is below Z: oriented (T, Z)."""
    a = gerrit.change(10, gerrit.master, {"a.c": _text({2: "a"})})
    b = gerrit.change(30, a.commit, {"a.c": _text({2: "a"}), "b.c": _text({3: "b"})})
    t = gerrit.change(100, b.commit, {"a.c": _text({2: "a"}), "b.c": _text({3: "b", 12: "t"})})
    z = gerrit.change(20, gerrit.master, {"b.c": _text({3: "z"})})
    r = _check(gerrit, local, [a, b, t, z])
    assert _pairs(r) == [(30, 20, ["b.c"])]
