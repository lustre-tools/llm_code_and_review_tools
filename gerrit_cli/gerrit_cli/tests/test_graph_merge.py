"""Merge changes in `gerrit graph`: a merge change (two parents, built so
a change can stand on two series) is not drawn; its child gets an edge
from each merge parent's change and an on_merge note. An octopus test
build goes with all its edges."""

from types import SimpleNamespace
from unittest.mock import MagicMock

from gerrit_cli.conflicts import Repo
from gerrit_cli.graph import build as build_mod
from gerrit_cli.graph.build import (
    BuildContext, _assemble_payload, _check_conflicts, _make_edge,
)
from gerrit_cli.graph.nodes import _make_node
from gerrit_cli.tests.test_graph_conflicts import (  # noqa: F401
    _git, _text, gerrit, local,
)
from gerrit_cli.tests.test_graph_layout_js import _drawn, _edge, _node, _payload, _render


def _ctx(nodes, edges, merges):
    """`nodes`: {cn: status}; `edges`: (from, to) on ps1; `merges`:
    {cn: parent cns}. Change cn's commit is "c<cn>"."""
    client = MagicMock()
    client.rest.get.return_value = []
    ctx = BuildContext(
        client=client, change_number=100, base_url="https://gerrit.invalid",
        progress=False, fetch_details=False, fetch_comments=False,
        include_topic=True, include_hashtag=True, extra_topics=[],
        extra_hashtags=[], extra_tickets=[],
    )
    for cn, status in nodes.items():
        node = _make_node(cn, f"LU-1 change {cn}", status, 1, "A", ctx.base_url)
        node["current_commit"] = f"c{cn}"
        node["submitted"] = "2026-01-01 00:00:00.000000000" if status == "MERGED" else ""
        node["review"] = {}
        ctx.nodes[cn] = node
        ctx.commit_to_change_ps[f"c{cn}"] = (cn, 1)
    for m, parents in merges.items():
        ctx.merge_parents[f"c{m}"] = [f"c{p}" for p in parents]
    for a, b in edges:
        ctx.revision_parents[f"c{b}"] = f"c{a}"
        ctx.edges.append(_make_edge(a, 1, 1, b, 1, 1))
        ctx.seen_edges.add((a, b))
    ctx.raw_entries = [{"cn": cn, "commit": f"c{cn}", "parent_commit": "", "ps": 1,
                        "latest": 1} for cn in nodes]
    return ctx


def _merge_graph():
    """10 merged; series 20 and 30 on it; merge 70 of both, 100 on it;
    octopus 80 of 20, 30 and 10, 110 on it."""
    return _ctx({10: "MERGED", 20: "NEW", 30: "NEW", 70: "NEW", 100: "NEW",
                 80: "NEW", 110: "NEW"},
                [(10, 20), (10, 30), (20, 70), (70, 100), (20, 80), (80, 110)],
                {70: [20, 30], 80: [20, 30, 10]})


def test_a_merge_change_is_not_drawn_its_child_stands_on_both_parents():
    payload = _assemble_payload(_merge_graph())
    ids = {n["id"] for n in payload["nodes"]}
    assert 70 not in ids and 80 not in ids
    edges = {(e["from"], e["to"]): e for e in payload["edges"]}
    assert edges[(20, 100)]["merge"] == 70 and edges[(30, 100)]["merge"] == 70
    assert not any(70 in k or 80 in k for k in edges)
    child = next(n for n in payload["nodes"] if n["id"] == 100)
    assert child["on_merge"] == {"cn": 70, "parents": [20, 30]}


def test_an_octopus_child_gets_no_edge_from_it():
    payload = _assemble_payload(_merge_graph())
    into = [e for e in payload["edges"] if e["to"] == 110]
    # hooked to the trunk by date, like any change standing on nothing
    assert all(e.get("inferred") and "merge" not in e for e in into)
    assert "on_merge" not in next(n for n in payload["nodes"] if n["id"] == 110)


def test_merges_count_nowhere():
    stats = _assemble_payload(_merge_graph())["stats"]
    assert stats["node_count"] == 5
    assert stats["status_counts"] == {"MERGED": 1, "NEW": 4}


def test_a_graph_without_merges_is_unchanged(monkeypatch):
    def plain():
        return _ctx({10: "MERGED", 20: "NEW", 30: "NEW", 100: "NEW"},
                    [(10, 20), (20, 30), (30, 100)], {})

    def strip(p):
        return {k: v for k, v in p.items() if k != "generated_at"} \
            | {"stats": {k: v for k, v in p["stats"].items() if k != "generated_at"}}

    # generated_ts also lands in stats.summary.as_of: a second boundary
    # between the two builds would differ there
    monkeypatch.setattr(build_mod.time, "time", lambda: 1_800_000_000.0)
    now = strip(_assemble_payload(plain()))
    monkeypatch.setattr(build_mod, "_collapse_merges", lambda ctx: 0)
    assert strip(_assemble_payload(plain())) == now


def test_a_child_of_a_merge_is_checked_on_both_series(gerrit, local):
    """--conflicts: the merge is no node any more; the engine still
    names it and lands both series."""
    _git(local, "remote", "add", "origin", str(gerrit.path))
    a = gerrit.change(20, gerrit.master, {"a.c": _text({2: "s1"})})
    c = gerrit.change(30, gerrit.master, {"b.c": _text({3: "s2"})})
    m = gerrit.merge(70, [a.commit, c.commit])
    t = gerrit.change(100, m.commit, {"a.c": _text({2: "s1", 9: "t"}),
                                      "b.c": _text({3: "t"})})

    def node(cn, commit):
        return {"id": cn, "status": "NEW", "current_commit": commit, "current_patchset": 1,
                "project": "fs/lustre-release", "branch": "master"}

    ctx = SimpleNamespace(
        nodes={20: node(20, a.commit), 30: node(30, c.commit), 100: node(100, t.commit)},
        commit_to_change_ps={a.commit: (20, 1), c.commit: (30, 1), m.commit: (70, 1),
                             t.commit: (100, 1)},
        project="fs/lustre-release", branch="master", base_url="https://gerrit.invalid",
        log=lambda *a, **k: None, external_merged_submitted={}, collapsed_merges={70: "NEW"},
    )
    res = _check_conflicts(ctx, Repo(local))["results"]
    assert res["100"]["status"] == "clean" and res["100"]["under"] == 30
    assert res["100"]["on_merge"]["cn"] == 70
    assert "70" not in res


def test_layout_draws_both_merge_edges_one_dotted(tmp_path):
    nodes = [_node(10, "MERGED", submitted="2026-01-01"), _node(20), _node(30),
             _node(100, on_merge={"cn": 70, "parents": [20, 30]})]
    e1, e2 = _edge(20, 100), _edge(30, 100)
    e1["merge"] = e2["merge"] = 70
    payload = _payload(10, nodes, [_edge(10, 20), _edge(10, 30), e1, e2])
    for view in _render(payload, tmp_path, "a0m1", "a0m0").values():
        assert {(20, 100), (30, 100)} <= _drawn(view)
        merge = [e for e in view["edges"] if e["to"] == 100]
        assert sorted(str(e["dashes"]) for e in merge) == ["False", "[2, 5]"]
        assert all(e["label"].endswith("via #70") for e in merge)
        [child] = [n for n in view["nodes"] if n["id"] == 100]
        assert child["title"] == "on merge #70 (#20 + #30; never lands)"


def test_a_child_on_an_older_patchset_that_is_no_merge():
    """The merge change's current patchset merges, but the child sits on
    ps1, a plain commit: no merge edges, no note."""
    ctx = _merge_graph()
    ctx.commit_to_change_ps["c70v1"] = (70, 1)
    ctx.commit_to_change_ps["c70"] = (70, 2)
    ctx.nodes[70]["current_patchset"] = 2
    ctx.revision_parents["c70v1"] = "c20"
    payload = _assemble_payload(ctx)
    assert not any(e["to"] == 100 and e.get("merge") for e in payload["edges"])
    assert "on_merge" not in next(n for n in payload["nodes"] if n["id"] == 100)


def test_a_child_on_an_unknown_patchset_takes_the_current_ones_parents():
    ctx = _merge_graph()
    ctx.commit_to_change_ps["c70v1"] = (70, 1)
    ctx.commit_to_change_ps["c70"] = (70, 2)
    ctx.nodes[70]["current_patchset"] = 2
    payload = _assemble_payload(ctx)
    assert {(e["from"], e["to"]) for e in payload["edges"] if e.get("merge")} == \
        {(20, 100), (30, 100)}


def test_an_in_flight_change_under_a_merge_parent_joins_the_graph():
    """70's second parent c40 is owned by in-flight 40, which no search
    found: 40 joins as an unrelated parent; merged 50's commit is only
    named."""
    ctx = _ctx({10: "MERGED", 20: "NEW", 70: "NEW", 100: "NEW", 71: "NEW", 101: "NEW"},
               [(10, 20), (20, 70), (70, 100), (20, 71), (71, 101)],
               {70: [20, 40], 71: [20, 50]})

    def get(path):
        if "commit:" not in path:
            return []
        return [c for c in (
            {"_number": 40, "status": "NEW", "project": "fs/lustre-release",
             "branch": "master", "subject": "LU-1 change 40", "owner": {"name": "B"},
             "revisions": {"c40": {"_number": 1}}},
            {"_number": 50, "status": "MERGED", "project": "fs/lustre-release",
             "branch": "master", "subject": "LU-1 change 50", "owner": {"name": "B"},
             "revisions": {"c50": {"_number": 1}}}) if f"commit:c{c['_number']}" in path]

    ctx.client.rest.get.side_effect = get
    assert build_mod._discover_merge_sides(ctx) == 1
    assert ctx.nodes[40]["unrelated_parent"] and 50 not in ctx.nodes
    payload = _assemble_payload(ctx)
    nodes = {n["id"]: n for n in payload["nodes"]}
    assert nodes[100]["on_merge"] == {"cn": 70, "parents": [20, 40]}
    assert nodes[101]["on_merge"] == {"cn": 71, "parents": [20, 50]}
    assert {(e["from"], e["to"]) for e in payload["edges"] if e.get("merge")} == \
        {(20, 100), (40, 100), (20, 101)}
