"""Batch merges in `gerrit graph` (conflicts.BATCH_MERGES): the batch merge
is not drawn; its members are labelled with its name, the changes on it
say so, and --conflicts lands each change on it as on master-next."""

import json
from types import SimpleNamespace

from gerrit_cli.conflicts import BATCH_ENV, Batch, Repo
from gerrit_cli.graph import build as build_mod
from gerrit_cli.graph.build import _assemble_payload, _check_conflicts
from gerrit_cli.tests.test_graph_conflicts import (  # noqa: F401
    _git, _text, gerrit, local,
)
from gerrit_cli.tests import test_graph_layout_js as layout
from gerrit_cli.tests.test_graph_layout_js import _edge, _eval, _node
from gerrit_cli.tests.test_graph_merge import _ctx

NAME = "master-next-next"


def _entry(cn, sha, parents, ps=1, cur=1, status="NEW"):
    return {"_change_number": cn, "_revision_number": ps, "_current_revision_number": cur,
            "status": status, "commit": {"commit": sha,
                                         "parents": [{"commit": p} for p in parents]}}


def _graph():
    """10 merged; 20, 30 (ps2, ps1 in the batch) and 40 open; batch 900
    of 20, 30 and 40; 100 and the next batch 901 on the batch."""
    ctx = _ctx({10: "MERGED", 20: "NEW", 30: "NEW", 40: "NEW", 900: "NEW", 100: "NEW",
                901: "NEW"},
               [(10, 20), (10, 30), (10, 40), (900, 100), (900, 901)],
               {900: [20, 30, 40, 10], 901: [900, 20, 30]})
    ctx.nodes[30]["current_patchset"] = 2

    def get(path):
        if path.startswith("/changes/900?"):
            return {"_number": 900, "status": "NEW", "project": "fs/lustre-release",
                    "branch": "master", "current_revision": "c900",
                    "revisions": {"c900": {"_number": 1}}}
        if path == "/changes/900/revisions/current/related":
            return {"changes": [_entry(100, "c100", ["c900"]),
                                _entry(900, "c900", ["c20", "c30v1", "c40", "c10"]),
                                _entry(20, "c20", ["c10"]),
                                _entry(30, "c30v1", ["c10"], ps=1, cur=2),
                                _entry(40, "c40", ["c10"]),
                                _entry(10, "c10", ["c0"], status="MERGED")]}
        raise AssertionError(path)

    ctx.client.rest.get.side_effect = get
    return ctx


def _strip(p):
    return {k: v for k, v in p.items() if k not in ("generated_at", "generated_ts")} \
        | {"stats": {k: v for k, v in p["stats"].items() if k != "generated_at"}}


def test_members_and_changes_on_the_batch_are_labelled(monkeypatch):
    monkeypatch.setenv(BATCH_ENV, f"900={NAME}")
    ctx = _graph()
    assert build_mod._mark_batches(ctx) == 4
    payload = _assemble_payload(ctx)
    nodes = {n["id"]: n for n in payload["nodes"]}
    assert 900 not in nodes and 901 not in nodes  # octopus merges: never drawn
    assert nodes[20]["batch"] == nodes[40]["batch"] == NAME and "batch_ps" not in nodes[20]
    assert (nodes[30]["batch"], nodes[30]["batch_ps"]) == (NAME, 1)
    assert nodes[100]["on_batch"] == {"cn": 900, "name": NAME}
    assert "batch" not in nodes[10] and "on_batch" not in nodes[20]
    assert payload["batches"] == [{"cn": 900, "ps": 1, "name": NAME}]


def test_without_a_batch_the_graph_is_unchanged(monkeypatch):
    """An empty list reads nothing and changes no byte of the payload."""
    monkeypatch.setenv(BATCH_ENV, "")
    ctx = _graph()
    assert build_mod._mark_batches(ctx) == 0
    assert not ctx.client.rest.get.called
    now = _strip(_assemble_payload(ctx))
    assert _strip(_assemble_payload(_graph())) == now
    assert "batches" not in now
    assert not any({"batch", "batch_ps", "on_batch"} & set(n) for n in now["nodes"])


def test_a_closed_batch_marks_nothing(monkeypatch):
    monkeypatch.setenv(BATCH_ENV, f"900={NAME}")
    ctx = _graph()
    get = ctx.client.rest.get.side_effect
    ctx.client.rest.get.side_effect = lambda p: {**get(p), "status": "MERGED"} \
        if p.startswith("/changes/900?") else get(p)
    assert build_mod._mark_batches(ctx) == 0
    assert "batches" not in _assemble_payload(ctx)


def test_conflicts_land_each_change_on_the_batch(gerrit, local):
    _git(local, "remote", "add", "origin", str(gerrit.path))
    a = gerrit.change(20, gerrit.master, {"a.c": _text({2: "a"})})
    c = gerrit.change(30, gerrit.master, {"a.c": _text({15: "c"})})
    b = gerrit.merge(900, [a.commit, c.commit, gerrit.master])
    t = gerrit.change(100, gerrit.master, {"a.c": _text({15: "t"})})

    def node(cn, commit):
        return {"id": cn, "status": "NEW", "current_commit": commit, "current_patchset": 1,
                "project": "fs/lustre-release", "branch": "master"}

    ctx = SimpleNamespace(
        nodes={20: node(20, a.commit), 30: node(30, c.commit), 100: node(100, t.commit)},
        commit_to_change_ps={a.commit: (20, 1), c.commit: (30, 1), t.commit: (100, 1)},
        project="fs/lustre-release", branch="master", base_url="https://gerrit.invalid",
        log=lambda *a, **k: None, external_merged_submitted={}, collapsed_merges={},
        batches=[Batch(900, 1, NAME, b.commit, frozenset({b.commit}), {20: None, 30: None},
                       [[(20, a.commit)], [(30, c.commit)]])],
    )
    result = _check_conflicts(ctx, Repo(local))
    assert result["results"]["100"]["status"] == "clean"
    [nn] = result["batches"]
    assert nn["name"] == NAME and nn["results"] == {
        "20": {"status": "member"}, "30": {"status": "member"},
        "100": {"status": "conflict", "files": ["a.c"], "with": [{"cn": 30, "files": ["a.c"]}]}}
    ctx.batches = []
    assert "batches" not in _check_conflicts(ctx, Repo(local))


class TestLayout:
    """The node label, tooltip and panel (TestConflicts' graph)."""

    _payload = layout.TestConflicts._payload
    _panel = layout.TestConflicts._panel

    def _batch_payload(self):
        payload = self._payload()
        by_id = {n["id"]: n for n in payload["nodes"]}
        by_id[104].update(batch=NAME)
        by_id[103].update(batch=NAME, batch_ps=1, current_patchset=2)
        payload["nodes"].append(_node(105, on_batch={"cn": 900, "name": NAME}))
        payload["edges"].append(_edge(10, 105))
        payload["conflicts"]["results"]["105"] = {"status": "clean", "base": {
            "cn": 900, "status": "NEW"}}
        payload["batches"] = [{"cn": 900, "ps": 1, "name": NAME}]
        payload["conflicts"]["batches"] = [{
            "name": NAME, "cn": 900, "ps": 1, "tip": "f" * 40, "onto": "master",
            "lands": [104, 103],
            "results": {"101": {"status": "conflict", "files": ["a.c"],
                                "with": [{"cn": 103, "files": ["a.c"]}]},
                        "102": {"status": "blocked", "by": 101},
                        "103": {"status": "member", "member_ps": 1},
                        "104": {"status": "member"},
                        "105": {"status": "conflict", "files": ["y.c"]}}}]
        return payload

    def test_label_and_tooltip(self, tmp_path):
        expr = """(() => {
            document.getElementById('chk-conflicts').checked = true;
            renderGraph();
            return JSON.stringify([101, 103, 104, 105].map(id => {
                const n = nodesDS.get(id);
                return [n.label.split('\\n')[0], n.title || ''];
            }));
        })()"""
        got = json.loads(_eval(self._batch_payload(), tmp_path, expr))
        assert got[0][0].endswith(f"✗ conflicts with {NAME} #103") and got[0][1] == ""
        assert got[1][1] == f"in {NAME} at ps1" and got[2][1] == f"in {NAME}"
        assert got[3][1] == f"on {NAME} (#900)"
        assert got[3][0].endswith(f"✗ conflicts with {NAME}")

    def test_panel(self, tmp_path):
        payload = self._batch_payload()
        info = self._panel(payload, tmp_path, 101)
        assert f"{NAME}<small>" in info and "2 members on master</small>" in info
        assert "Conflicts with</span> " in info and "clickNode(103)" in info
        assert "<code>a.c</code>" in info
        assert "In it at ps1, current ps2." in self._panel(payload, tmp_path, 103)
        info = self._panel(payload, tmp_path, 104)
        assert f"In it: this change is on {NAME}." in info
        assert f">in {NAME}</span>" in info  # the chip
        payload["conflicts"]["batches"][0]["results"]["104"] = {"status": "queued"}
        assert "Queued: this change is on master already." in self._panel(payload, tmp_path, 104)
        info = self._panel(payload, tmp_path, 105)
        assert f"On {NAME} (" in info and "a batch merge: it never lands" in info
        assert f"✗ On {NAME}</span>" in info

    def test_no_batches_no_trace(self, tmp_path):
        expr = """(() => {
            document.getElementById('chk-conflicts').checked = true;
            renderGraph();
            showNodeInfo(101);
            return JSON.stringify([nodesDS.get().map(n => n.title || ''),
                                   document.getElementById('info').innerHTML]);
        })()"""
        titles, info = json.loads(_eval(self._payload(), tmp_path, expr))
        assert titles == [""] * len(titles)
        assert "batch" not in info

    def test_a_batch_that_does_not_apply(self, tmp_path):
        payload = self._batch_payload()
        nn = payload["conflicts"]["batches"][0]
        del nn["lands"]
        nn["does_not_apply"] = {"cn": 103, "files": ["z.c"]}
        nn["results"] = {"103": {"status": "member", "member_ps": 1}, "104": {"status": "member"}}
        info = self._panel(payload, tmp_path, 101)
        assert "Not checked: the batch does not apply" in info and "<code>z.c</code>" in info
        assert "✗ On" not in info

