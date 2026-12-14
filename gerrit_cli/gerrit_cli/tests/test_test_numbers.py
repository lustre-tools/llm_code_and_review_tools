"""gc test-numbers: free numbers in gaps no open change touches.

The fixture script has tests 1, 2, 8, 10 and 13; 9 and 12 are except
listed.  Canned Gerrit diffs: change A adds 3 and change B adds 5, both
after test 2 (B on a base 10 lines longer, so only placing its hunk by the
test line above it puts it in the right gap); change C adds 14 at the end.
"""

import json
from pathlib import Path

import pytest

from gerrit_cli import test_numbers as tn

FIXTURE = (Path(__file__).parent / "fixtures" / "test_numbers"
           / "sanity-fixture.sh").read_text()
PATH = "lustre/tests/sanity.sh"


def _insert_after(text, run_line, new_lines, pad=0):
    """A full-context Gerrit diff inserting new_lines after a line of
    text, on a base with pad extra lines at the top."""
    lines = [f"# pad {i}" for i in range(pad)] + text.splitlines()
    at = run_line + pad
    return {"content": [{"ab": lines[:at]}, {"b": new_lines},
                        {"ab": lines[at:]}]}


def _test_lines(tid):
    return ["", f"test_{tid}() {{", "\ttrue", "}", f'run_test {tid} "new"']


DIFFS = {
    1001: _insert_after(FIXTURE, 15, _test_lines("3")),
    1002: _insert_after(FIXTURE, 15, _test_lines("5"), pad=10),
    1003: _insert_after(FIXTURE, 30, _test_lines("14")),
}


FRAG_DIR = "lustre/tests/sanity.d/"


class FakeClient:
    """diffs: {change: diff of PATH, or {path: diff}}.  fragments: the
    tip's .ltsh files on master, {name: text}."""

    def __init__(self, diffs=DIFFS, files=None, ex=None, fragments=None):
        self.diffs = {n: d if "content" not in d else {PATH: d}
                      for n, d in diffs.items()}
        self.files = files or {"master": FIXTURE}
        self.ex = ex or {}
        self.fragments = fragments or {}
        self.queries = []
        self.rest = self

    def get(self, endpoint):
        """The gitiles listing of master's sanity.d/."""
        assert endpoint.startswith("/plugins/gitiles/fs/lustre-release/+/")
        if "/refs/heads/master/" + FRAG_DIR not in endpoint or not self.fragments:
            raise RuntimeError("404 Client Error: Not Found")
        return {"entries": [{"type": "blob", "name": n}
                            for n in self.fragments]
                + [{"type": "blob", "name": "README"}]}

    def search_changes(self, query, limit=25, start=0, options=None):
        self.queries.append((query, start))
        if start:
            return []
        return [{"_number": n, "subject": f"change {n}", "branch": "master",
                 "owner": {"name": "someone"}, "updated": "2026-11-20 00:00",
                 "current_revision": "r",
                 "revisions": {"r": {"files": dict.fromkeys(d, {})}}}
                for n, d in self.diffs.items()]

    def get_text(self, endpoint):
        branch = endpoint.split("/branches/")[1].split("/")[0]
        name = endpoint.rsplit("%2F", 1)[-1].split("/")[0]
        if "sanity.d" in endpoint:
            if branch == "master" and name in self.fragments:
                return self.fragments[name]
        elif "except" in endpoint:
            if branch in self.ex:
                return self.ex[branch]
        elif branch in self.files:
            return self.files[branch]
        raise RuntimeError("404 Client Error: Not Found")

    def get_diff(self, change, path, base):
        return self.diffs[change][path]


def run(client=None, **kw):
    kw.setdefault("suggest_k", 3)
    client = client or FakeClient(**{k: kw.pop(k) for k in
                                     ("diffs", "ex", "fragments") if k in kw})
    return tn.gather(client, ["sanity.sh"], **kw)[PATH]


def _new_fragment(*ids):
    """A Gerrit diff adding a .ltsh file with these subtests."""
    lines = ["# ---", "# summary: new", "# ..."]
    for tid in ids:
        lines += [f"test_{tid}() {{", "\ttrue", "}"]
    return {"content": [{"b": lines}]}


def test_parse_tests_starts_at_the_comment():
    tests = {t["id"]: t for t in tn.parse_tests(FIXTURE)}
    assert tests["2"] == {"id": "2", "run_line": 15, "start_line": 11}
    assert tests["8"]["start_line"] == 17


def test_except_ids_from_script_and_ex_file():
    ex = "# comment\nclient  >  v2_16_54-54-ga2e3a2f5a3  LU-14590 0d 7\n"
    assert tn.except_ids(FIXTURE, [ex]) == {"9", "12", "0d", "7"}


def test_two_changes_in_one_gap_take_it():
    r = run()
    gap = next(s for s in r["slots"] if s["after"] == "2")
    assert gap["numbers"] == ["4", "6", "7"]
    assert gap["gap"] == [15, 17]
    assert gap["taken_by"] == [1001, 1002]
    assert not gap["usable"]


def test_change_on_an_older_base_lands_in_its_own_gap():
    # 1002's hunk is at base line 26, which on the tip would be the gap
    # after test 10; placed by run_test 2 above it, it is at line 16.
    r = run()
    ranges = {c["change"]: c["ranges"] for c in r["changes"]}
    assert ranges[1002] == [[16, 16]]
    gap = next(s for s in r["slots"] if s["after"] == "10")
    assert gap["numbers"] == ["11"] and gap["usable"]


def test_change_at_the_append_point_contests_it():
    r = run()
    assert r["append"]["numbers"] == ["15"]
    assert r["append"]["after"] == "13"
    assert r["append"]["taken_by"] == [1003]
    assert not r["append"]["usable"]


def test_suggest_prefers_a_free_gap_inside_the_range():
    r = run()
    assert [s["number"] for s in r["suggest"]] == ["11"]
    assert r["suggest"][0]["gap"] == [25, 27]


def test_suggest_falls_back_to_a_free_append_point():
    r = run(diffs={1001: DIFFS[1001]})
    assert [s["number"] for s in r["suggest"]] == ["11", "14"]
    assert r["append"]["usable"] and r["append"]["numbers"] == ["14"]


def test_except_listed_numbers_are_skipped():
    r = run(ex={"b2_15": "client > v LU-2 11\n"})
    assert "11" in r["except_listed"]
    assert all("11" not in s["numbers"] for s in r["slots"])
    assert r["suggest"] == []


def test_collision_and_shared_number():
    diffs = dict(DIFFS)
    diffs[1004] = _insert_after(FIXTURE, 25, _test_lines("3"))
    r = run(diffs=diffs)
    assert r["collisions"] == {"3": [1001, 1004]}
    assert [1001, 1002] in r["near_conflicts"]


FAMILY = """test_5() { true; }
run_test 5 "five"

test_5a() { true; }
run_test 5a "a"

# about 5b
test_5b() { true; }
run_test 5b "b"

test_6() { true; }
run_test 6 "six"
"""


def test_family_next_suffix_and_rival():
    rival = _insert_after(FAMILY, 9, _test_lines("5c"))
    info = tn.slots(FAMILY, [{"change": 7, "added": ["5c"], "ranges":
                              tn.map_hunks(*tn.diff_hunks(rival)[:2],
                                           tn.anchors(FAMILY))}],
                    family="5")
    fam = info["family"]
    assert fam["numbers"] == ["5d"] and fam["after"] == "5b"
    assert fam["taken_by"] == [7] and not fam["usable"]
    free = tn.slots(FAMILY, [], family="5")["family"]
    assert free["numbers"] == ["5c"] and free["usable"]
    assert free["gap"] == [9, 11]


def test_next_suffix():
    assert tn.next_suffix("x") == "y"
    assert tn.next_suffix("xb") == "xc"
    assert tn.next_suffix("z") == "A"
    assert tn.next_suffix("Z") == "Za"


def test_maintained_branch_missing_file_is_skipped():
    # b2_15 etc. answer 404 for the file in FakeClient: no error.
    assert run()["tip_max"] == 13


def test_cli_json(monkeypatch, capsys):
    from gerrit_cli import cli
    monkeypatch.setattr(cli, "GerritCommentsClient", lambda: FakeClient())
    monkeypatch.setattr("sys.argv", ["gerrit", "test-numbers", "sanity.sh",
                                     "--suggest", "2"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    data = json.loads(capsys.readouterr().out)
    assert data["files"][PATH]["suggest"][0]["number"] == "11"


def test_cli_human(monkeypatch, capsys):
    from gerrit_cli import cli
    monkeypatch.setattr(cli, "GerritCommentsClient", lambda: FakeClient())
    monkeypatch.setattr("sys.argv", ["gerrit", "test-numbers", "sanity.sh",
                                     "--suggest", "3", "--human"])
    with pytest.raises(SystemExit):
        cli.main()
    out = capsys.readouterr().out
    assert "TAKEN 4, 6-7 (after 2, lines 15-17): change(s) 1001, 1002" in out
    assert "append point 15 (after 13, line 30): CONTESTED by change(s) 1003" in out
    assert "suggest: 11 (after 10, lines 25-27, no open change touches it)" in out


def test_append_ignores_far_numbers():
    """A change adding 99p must not move the append point to 100."""
    tip = FIXTURE
    far = {"change": 1009, "added": ["99p"], "ranges": [[29, 29]]}
    info = tn.slots(tip, [far])
    assert info["append"]["numbers"] == ["14"]
    assert info["append"]["taken_by"] == [1009]


def test_tip_fragment_numbers_are_used():
    r = run(fragments={"test_11.ltsh": "test_11() {\n\ttrue\n}\n"})
    assert r["fragments"] == {FRAG_DIR + "test_11.ltsh": ["11"]}
    assert all("11" not in s["numbers"] for s in r["slots"])
    assert r["suggest"] == []


def test_open_change_fragment_numbers_are_used_but_take_no_gap():
    # 1005 adds 11 and 14 in a fragment: both numbers are used, but it
    # edits no gap, so the append point (now 15) stays usable.
    diffs = {1001: DIFFS[1001],
             1005: {FRAG_DIR + "test_11.ltsh": _new_fragment("11", "14")}}
    r = run(diffs=diffs)
    c = next(c for c in r["changes"] if c["change"] == 1005)
    assert c["added"] == ["11", "14"] and c["in_fragment"] == ["11", "14"]
    assert c["ranges"] == []
    assert all("11" not in s["numbers"] for s in r["slots"])
    assert r["append"]["numbers"] == ["15"] and r["append"]["usable"]


def test_fragment_number_collides_with_a_script_change():
    diffs = dict(DIFFS)
    diffs[1006] = {FRAG_DIR + "test_3.ltsh": _new_fragment("3")}
    assert run(diffs=diffs)["collisions"] == {"3": [1001, 1006]}


def test_move_to_a_fragment_is_not_an_add():
    lines = FIXTURE.splitlines()
    first = next(i for i, l in enumerate(lines) if l.startswith("test_10()"))
    last = next(i for i, l in enumerate(lines) if l.startswith("run_test 10"))
    move = {PATH: {"content": [{"ab": lines[:first]},
                               {"a": lines[first:last + 1]},
                               {"ab": lines[last + 1:]}]},
            FRAG_DIR + "test_10.ltsh": _new_fragment("10")}
    r = run(diffs={1007: move})
    c = r["changes"][0]
    assert c["added"] == [] and c["removed"] == []
    assert r["collisions"] == {}


def test_query_covers_the_fragment_directory():
    client = FakeClient()
    run(client)
    assert 'path:"^lustre/tests/sanity[.]d/.*"' in client.queries[0][0]


def test_cli_human_marks_fragments(monkeypatch, capsys):
    from gerrit_cli import cli
    diffs = {1005: {FRAG_DIR + "test_11.ltsh": _new_fragment("11")}}
    monkeypatch.setattr(cli, "GerritCommentsClient", lambda: FakeClient(
        diffs=diffs, fragments={"test_3.ltsh": "test_3() { true; }\n"}))
    monkeypatch.setattr("sys.argv", ["gerrit", "test-numbers", "sanity.sh",
                                     "--human"])
    with pytest.raises(SystemExit):
        cli.main()
    out = capsys.readouterr().out
    assert "in .ltsh fragments at tip: 3" in out
    assert "someone: 11 (.ltsh)" in out
