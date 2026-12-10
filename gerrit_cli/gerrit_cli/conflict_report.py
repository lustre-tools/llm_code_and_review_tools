"""The JSON `gc conflicts` prints: the engine's result for the focus
stack and the selected candidates, sorted into what the reader acts on.
`report` builds the full output (--full); `compact` cuts it down to
what deciding needs, the default.

Nothing here talks to Gerrit or runs git; the command gathers every
input first (commands/conflicts.py).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Collection

from .conflict_candidates import DEFAULT_RANKS, Ranks, Selection, fix_side, readiness, \
    release_rank
from .conflicts import Patch, own_stack

TIER_ORDER = {"frozen": 0, "batch": 1, "lands-first": 2, "same-effort": 3, "other": 4}


def owner_name(change: dict[str, Any]) -> str:
    owner = change.get("owner") or {}
    return owner.get("name") or owner.get("username") or ""


def is_mine(change: dict[str, Any], me: str | None) -> bool | None:
    """Whether account `me` (a username) owns the change; None when no
    account is known."""
    if not me:
        return None
    return (change.get("owner") or {}).get("username") == me


def target_tier(change: dict[str, Any], queued_ids: set[str],
                ranks: Ranks = DEFAULT_RANKS, batched: Collection[int] = ()) -> str:
    """A target's own tier (the fix_side row)."""
    if change.get("change_id") in queued_ids:
        return "frozen"
    if change.get("_number") in batched:
        return "batch"
    if readiness(change) == "ready" or release_rank(change.get("hashtags") or [], ranks) > 0:
        return "lands-first"
    return "pending"


@dataclass
class Checked:
    """The target as tried, and everything the engine said about it."""
    target: dict[str, Any]
    cn: int
    ps: int
    uploaded: str  # the target's current patchset commit
    stack: list[Patch]  # bottom first, the target (or its local commit) last
    children: list[int]
    queued_ids: set[str]
    result: dict[str, Any]  # check_conflicts in focus mode
    on_branch: dict[str, Any]  # the target's own result on the branch
    outdated: dict[str, Any] | None  # its parent's newer patchset
    old: dict[int, dict[str, int]]  # the other stack members on an older parent
    current_ps: dict[int, int]  # change -> its current patchset
    base: dict[str, Any]  # base_info
    hunks: bool | set[int]
    parents_detail: dict[int, dict[str, Any]] = field(default_factory=dict)
    batch_merges: dict[int, str] = field(default_factory=dict)  # as listed
    batches_skipped: list[dict[str, Any]] = field(default_factory=list)
    on_batch: dict[str, Any] | None = None  # the batch merge the stack sits on

    @property
    def landed(self) -> bool:
        return self.on_branch["status"] == "clean"


def on_next(result: dict[str, Any], cn: int, next_branch: str) -> dict[str, Any]:
    nxt = result.get("next")
    if nxt is None:
        return {"status": "no-next", "branch": next_branch}
    if "skipped" in nxt:
        return {"status": "stale", "branch": next_branch, "reason": nxt["skipped"]}
    return nxt["results"].get(str(cn)) or {"status": "not-tried"}


def on_batches(result: dict[str, Any], cn: int) -> dict[str, dict[str, Any]]:
    """The change's result on each batch merge, by name."""
    out: dict[str, dict[str, Any]] = {}
    for b in result.get("batches") or []:
        e: dict[str, Any] = {"cn": b["cn"], "ps": b["ps"]}
        res = (b.get("results") or {}).get(str(cn))
        if "skipped" in b:
            e.update({"status": "skipped", "reason": b["skipped"]})
        elif "does_not_apply" in b and res is None:
            e.update({"status": "batch-does-not-apply", "at": b["does_not_apply"]})
        else:
            e.update(res or {"status": "not-tried"})
            # blocked by a stack member: the members that one conflicts with
            by = (b.get("results") or {}).get(str(e.get("by"))) or {}
            if e["status"] == "blocked" and by.get("with"):
                e["with"] = by["with"]
        out[b["name"]] = e
    return out


def _change_info(n: int, change: dict[str, Any], tier: str, ranks: Ranks,
                 me: str | None = None, batch: str | None = None) -> dict[str, Any]:
    out = {"cn": n, "owner": owner_name(change), "mine": is_mine(change, me), "tier": tier,
           "readiness": readiness(change),
           "release_hashtags": sorted(h for h in change.get("hashtags") or []
                                      if release_rank([h], ranks) > 0)}
    if tier == "batch" and batch:
        out["batch"] = batch
    return out


def pair_entry(pair: dict[str, Any], sel: Selection, t_tier: str,
               t_rank: int, parents: dict[int, dict[str, Any]] | None = None,
               queued_ids: set[str] | frozenset[str] = frozenset(),
               me: str | None = None) -> dict[str, Any]:
    """One tried candidate, as listed under conflicts.
    `parents`: the details of the target's in-flight parents."""
    n = pair["other"]
    c = sel.every[n]
    # a collision at via / own_via is that change's: its tier decides
    # who moves on its side
    mover = pair["via"] if pair.get("via") in sel.every else n
    m_tier = sel.tiers.get(mover) or sel.ancestor_tiers.get(mover, "other")
    ours = (parents or {}).get(pair.get("own_via"))
    if ours is not None:
        t_tier = target_tier(ours, queued_ids, sel.ranks, sel.batched)
        t_rank = release_rank(ours.get("hashtags") or [], sel.ranks)
    sha = c.get("current_revision") or ""
    e: dict[str, Any] = {
        "cn": n, "commit": sha,
        "ps": ((c.get("revisions") or {}).get(sha) or {}).get("_number", 0),
        "subject": c.get("subject", ""), "owner": owner_name(c),
        "owner_username": (c.get("owner") or {}).get("username"), "mine": is_mine(c, me),
        "tier": sel.tiers[n],
        **({"batch": sel.batched[n]} if sel.tiers[n] == "batch" else {}),
        "readiness": readiness(c),
        "hashtags": sorted(c.get("hashtags") or []),
        "fix_side": fix_side(t_tier, t_rank, m_tier,
                             release_rank(sel.every[mover].get("hashtags") or [], sel.ranks)),
        "files": pair["landing"]["files"],
        "landing": {k: pair["landing"][k] for k in ("target_first", "candidate_first")},
    }
    e["via"] = pair["via"]
    e["own_via"] = pair.get("own_via")
    if mover != n:
        e["via_change"] = _change_info(mover, sel.every[mover], m_tier, sel.ranks, me,
                                       sel.batched.get(mover))
    if ours is not None:
        e["own_via_change"] = _change_info(pair["own_via"], ours, t_tier, sel.ranks, me,
                                           sel.batched.get(pair["own_via"]))
    e["silent"] = pair["silent"]
    if pair.get("same_function"):
        e["same_function"] = pair["same_function"]
    if "hunks" in pair:
        e["hunks"] = pair["hunks"]
    if n in sel.forced:
        e["forced"] = True
    return e


def _sorted_by_tier(entries: list[dict[str, Any]], sel: Selection) -> list[dict[str, Any]]:
    return sorted(entries, key=lambda e: (
        TIER_ORDER[e["tier"]], -release_rank(sel.every[e["cn"]].get("hashtags") or [], sel.ranks),
        e["cn"]))


@dataclass
class _Buckets:
    conflicts: list[dict[str, Any]]
    silent_only: list[dict[str, Any]]
    watch: list[dict[str, Any]]  # clean merge, a function edited on both sides
    clean: list[int]
    errors: list[dict[str, Any]]
    skipped: list[dict[str, Any]]


def _buckets(chk: Checked, sel: Selection, t_tier: str, t_rank: int,
             me: str | None = None) -> _Buckets:
    """Each tried candidate under the one heading that says what to do
    about it; the ones the engine could not try under errors/skipped."""
    res = chk.result["results"]
    b = _Buckets([], [], [], [], [], list(sel.skipped))
    b.errors = [{"cn": n, "reason": res.get(str(n), {}).get("reason", "")}
                for n in sel.kept if res.get(str(n), {}).get("status") == "error"]
    b.skipped += [{"cn": n, "reason": res[str(n)].get("reason", "")}
                  for n in sel.kept if res.get(str(n), {}).get("status") == "skipped"]
    b.skipped.sort(key=lambda s: s["cn"])
    for pair in chk.result["focus_pairs"]:
        e = pair_entry(pair, sel, t_tier, t_rank, chk.parents_detail, chk.queued_ids, me)
        landing = list(e["landing"].values())
        if "conflict" in landing:
            b.conflicts.append(e)
        elif "error" in landing:
            b.errors.append({"cn": e["cn"], "reason": "trial merge failed"})
        elif pair["silent"]:
            keys = ("cn", "commit", "ps", "tier", "batch", "fix_side", "silent",
                    "same_function")
            b.silent_only.append({k: e[k] for k in keys if k in e})
        elif "same_function" in e:
            b.watch.append(e)
        else:
            b.clean.append(e["cn"])
    b.conflicts = _sorted_by_tier(b.conflicts, sel)
    b.silent_only = _sorted_by_tier(b.silent_only, sel)
    b.watch = _sorted_by_tier(b.watch, sel)
    return b


def _rebase_info(chk: Checked) -> dict[str, Any]:
    """Why a target that does not apply needs a rebase, and onto what:
    a blocked target's `by` is the stack member that does not apply."""
    res = chk.result["results"]
    stuck, seen = chk.cn, set()
    while res.get(str(stuck), {}).get("status") == "blocked" and stuck not in seen:
        seen.add(stuck)
        stuck = res[str(stuck)].get("by", stuck)
    if mc := res.get(str(stuck), {}).get("merge_conflict"):
        return {"rebase_cause": "merge", "merge_conflict": _merge_conflict(
            res[str(stuck)], mc, stuck if stuck != chk.cn else None)}
    parent = res.get(str(stuck), {}).get("parent")
    out: dict[str, Any] = {"rebase_cause": "parent" if parent else "branch"}
    if parent:
        onto = {"cn": parent["cn"]}
        if (cur := chk.current_ps.get(parent["cn"])) is not None:
            onto["ps"] = cur
        if stuck != chk.cn:
            onto["for"] = stuck
        out["rebase_onto"] = onto
    return out


def _merge_conflict(res: dict[str, Any], mc: dict[str, Any], for_: int | None
                    ) -> dict[str, Any]:
    """The series under a merge that do not land together: each in-flight
    parent's series, bottom first, the change of a later series that
    does not apply on the ones before it, and the files."""
    out: dict[str, Any] = {
        "merge": res["on_merge"]["cn"],
        "series": [p["series"] for p in res["on_merge"]["parents"] if p.get("series")],
        "at": mc["at"], "files": mc["files"]}
    if for_ is not None:
        out["for"] = for_
    return out


def report(chk: Checked, sel: Selection, next_branch: str, me: str | None) -> dict[str, Any]:
    target, cn, landed = chk.target, chk.cn, chk.landed
    hashtags = target.get("hashtags") or []
    ranks = sel.ranks
    t_tier = target_tier(target, chk.queued_ids, ranks, sel.batched)
    t_rank = release_rank(hashtags, ranks)
    b = _buckets(chk, sel, t_tier, t_rank, me)
    tried = {pair["other"] for pair in chk.result["focus_pairs"]}
    notes = [f"hunks-for {n}: not a tried candidate"
             for n in sorted(chk.hunks - tried)] if isinstance(chk.hunks, set) else []
    focus_stack = [p.cn for p in chk.stack]

    out: dict[str, Any] = {
        "change": cn,
        "patchset": chk.ps,
        "commit": chk.uploaded,
        "tested_commit": chk.stack[-1].commit,
        "subject": target.get("subject", ""),
        "owner": owner_name(target),
        "owner_username": (target.get("owner") or {}).get("username"),
        "me": me,
        "mine": is_mine(target, me),
        "readiness": readiness(target),
        "tier_of_target": t_tier,
        "release_hashtags": sorted(h for h in hashtags if release_rank([h], ranks) > 0),
        "ranks": ranks.as_dict(),
        "batch_merges": {str(n): name for n, name in sorted(chk.batch_merges.items())},
        "project": target["project"],
        "branch": target["branch"],
        "tip": chk.result["tip"],
        "status": "ok" if landed else "needs-rebase",
    }
    if not landed:
        out.update(_rebase_info(chk))
    if chk.outdated is not None:
        out["outdated_parent"] = chk.outdated
    stack = own_stack(chk.result, focus_stack, chk.children, chk.old)
    if chk.on_batch is not None:
        stack["parents"].insert(0, chk.on_batch)
    out.update({
        "base": chk.base,
        "on_branch": chk.on_branch,
        "on_next": on_next(chk.result, cn, next_branch),
        "batches": on_batches(chk.result, cn),
        "own_stack": stack,
        "conflicts": b.conflicts if landed else None,
    })
    out.update({
        "silent_only": b.silent_only,
        "watch": b.watch,
        "already_conflicting": sorted(chk.result["already_conflicting"]),
        "not_tried": {"other": sel.not_tried},
        "clean": b.clean,
        "skipped": b.skipped,
        "errors": b.errors,
        "counts": {
            "candidates": len(sel.found),
            "after_filters": len(sel.kept) + len(sel.not_tried),
            "tried": len(chk.result["focus_pairs"]),
            "conflicting": len(b.conflicts) + len(b.silent_only),
            "watch": len(b.watch),
        },
    })
    if notes:
        out["notes"] = notes
    if chk.batches_skipped:
        out["batches_skipped"] = chk.batches_skipped
    return out


SUBJECT_MAX = 70
ORDERS = {"landing": ("target_first", "candidate_first")}
# full-only top-level keys: hashes, and what branch already says
_FULL_ONLY = ("commit", "tested_commit", "project", "tip", "batches_skipped")
_COUNTED = ("already_conflicting", "clean")
_ENTRY_KEYS = ("cn", "subject", "owner", "mine", "tier", "batch", "readiness", "fix_side",
               "files")


def _short(subject: str) -> str:
    return subject if len(subject) <= SUBJECT_MAX else subject[:SUBJECT_MAX - 3] + "..."


def compact_entry(e: dict[str, Any], ranks: Ranks = DEFAULT_RANKS,
                  same_function: bool = True) -> dict[str, Any]:
    """One pair of the full output, its per-order results joined in
    ORDERS order and only the fields that say something. A pair that
    conflicts anyway drops same_function (`same_function` False)."""
    out = {k: e[k] for k in _ENTRY_KEYS if k in e and e[k] != []}
    if "subject" in out:
        out["subject"] = _short(out["subject"])
    release = [h for h in e.get("hashtags") or [] if release_rank([h], ranks) > 0]
    if release:
        out["release_hashtags"] = release
    for model, orders in ORDERS.items():
        if model in e:
            out[model] = "/".join(e[model][o] for o in orders)
    for key in ("via", "own_via"):
        if e.get(key) is not None:
            out[key] = e[key]
        if e.get(f"{key}_change"):
            out[f"{key}_change"] = {k: e[f"{key}_change"][k]
                                    for k in ("cn", "owner", "mine", "tier", "batch")
                                    if k in e[f"{key}_change"]}
    for key in ("silent", "same_function", "forced", "hunks"):
        if e.get(key) and (key != "same_function" or same_function):
            out[key] = e[key]
    return out


def compact(full: dict[str, Any]) -> dict[str, Any]:
    """The default output: `report`'s with the change lists that are
    only counted (clean, already_conflicting, not_tried) as numbers,
    each pair through compact_entry, and no commit hashes."""
    r = full.get("ranks") or {}
    ranks = Ranks(tuple(r.get("blocker", DEFAULT_RANKS.blocker)),
                  tuple(r.get("priority", DEFAULT_RANKS.priority)),
                  tuple(r.get("ignore", DEFAULT_RANKS.ignore)),
                  tuple(r.get("ignore_tickets", DEFAULT_RANKS.ignore_tickets)))
    out: dict[str, Any] = {}
    for key, value in full.items():
        if key in _FULL_ONLY:
            continue
        if key in _COUNTED:
            out[key] = len(value)
        elif key == "not_tried":
            out[key] = sum(len(v) for v in value.values())
        elif key in ("conflicts", "silent_only", "watch") and value is not None:
            out[key] = [compact_entry(e, ranks, key in ("silent_only", "watch"))
                        for e in value]
        else:
            out[key] = value
    if full.get("tested_commit") != full.get("commit"):
        out["tested_commit"] = full["tested_commit"]
    out["orders"] = {m: "/".join(o) for m, o in ORDERS.items()}
    out["full"] = ("--full adds commit hashes (each pair's commit and ps too), every "
                   "hashtag and the changes behind clean, already_conflicting and "
                   "not_tried")
    return out
