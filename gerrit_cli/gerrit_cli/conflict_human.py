"""Human-readable report of `gc conflicts` (--human).

Rendered only from the compact result dict that the JSON output prints,
so the two cannot disagree.  Pairs that collide only through an
ancestor (`via`) are grouped under that ancestor, the change whose lines
actually conflict.
"""
from __future__ import annotations

import os
import shlex
from typing import Any, TextIO

_CODES = {"red": "31", "green": "32", "yellow": "33", "magenta": "35",
          "bold": "1", "dim": "2"}

_READINESS = {"ready": "ready", "pending": "not ready", "cr-1": "has a Code-Review -1"}


def use_color(stream: TextIO) -> bool:
    """Colour only on a terminal, and never with NO_COLOR set."""
    if os.environ.get("NO_COLOR"):
        return False
    isatty = getattr(stream, "isatty", None)
    return bool(isatty and isatty())


class _Style:
    def __init__(self, color: bool):
        self.color = color

    def __call__(self, text: str, *styles: str) -> str:
        if not self.color or not styles:
            return text
        codes = ";".join(_CODES[s] for s in styles)
        return f"\x1b[{codes}m{text}\x1b[0m"


def group_by_root(entries: list[dict[str, Any]]) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    """Each change whose own lines collide, with the entries that collide
    only because they carry it (`via`).  A `via` change that is not itself
    an entry is built from `via_change`."""
    roots: dict[int, dict[str, Any]] = {}
    children: dict[int, list[dict[str, Any]]] = {}
    order: list[int] = []
    for e in entries:
        key = e.get("via") or e["cn"]
        if key not in children:
            children[key] = []
            order.append(key)
        if e.get("via"):
            children[key].append(e)
            if key not in roots:
                roots[key] = {**(e.get("via_change") or {"cn": key}), "synthesized": True}
        else:
            roots[key] = e
    return [(roots[k], children[k]) for k in order]


def _tier(tier: str | None, branch: str, batch: str | None = None) -> str:
    return {"frozen": f"in {branch}-next", "batch": f"in {batch or 'a batch merge'}",
            "lands-first": "ready to land",
            "same-effort": "same effort (shared hashtag or topic)",
            "other": "not close to landing"}.get(tier or "", tier or "?")


def _tags(e: dict[str, Any]) -> str:
    tags = e.get("release_hashtags") or []
    return f" [{', '.join(tags)}]" if tags else ""


def _landing(landing: str | None, cn: int) -> str:
    return {"conflict/conflict": "conflicts in both landing orders",
            "conflict/clean": "conflicts only if this change lands first",
            "clean/conflict": f"conflicts only if {cn} lands first",
            "clean/clean": "merges cleanly in both orders"}.get(landing or "", landing or "?")


def _who_moves(e: dict[str, Any], cn: int, target: int, owner: str | None = None) -> str:
    side = e.get("fix_side")
    if e.get("own_via"):
        parent = e["own_via"]
        if side == "target":
            return f"this change's parent {parent}"
    if side == "target":
        return f"this change ({target})"
    if side == "candidate":
        owner = owner if owner is not None else e.get("owner")
        return f"{cn} ({owner})" if owner else str(cn)
    if side == "coordinate":
        return "either side: agree on an order"
    return side or "?"


def _join_by_tier(entries: list[dict[str, Any]], branch: str) -> str:
    parts: list[str] = []
    cns: list[str] = []
    tier = None
    batch = None
    for e in entries:
        if cns and (e.get("tier"), e.get("batch")) != (tier, batch):
            parts.append(f"{', '.join(cns)} ({_tier(tier, branch, batch)})")
            cns = []
        tier, batch = e.get("tier"), e.get("batch")
        cns.append(str(e["cn"]))
    if cns:
        parts.append(f"{', '.join(cns)} ({_tier(tier, branch, batch)})")
    return ", ".join(parts)


def _hunk_lines(e: dict[str, Any], cn: int, target: int, s: _Style) -> list[str]:
    """The conflict regions, markers labelled with the change numbers
    instead of commit hashes (the change landed first is "ours")."""
    out: list[str] = []
    for path, hunks in ((e.get("hunks") or {}).get("landing") or {}).items():
        for h in hunks:
            target_first = h.get("order") == "target_first"
            first = "this change" if target_first else str(cn)
            ours, theirs = ((f"{target} (this change)", str(cn)) if target_first
                            else (str(cn), f"{target} (this change)"))
            labels = {"<<<<<<<": ours, "|||||||": "base", ">>>>>>>": theirs}
            head = f"    {path}:{h.get('line', '?')}  {h.get('kind', '?')}, {first} lands first"
            if h.get("truncated"):
                head += " (truncated)"
            out.append(s(head, "bold"))
            for line in (h.get("text") or "").splitlines():
                mark = line[:7]
                if mark in labels and (len(line) == 7 or line[7] == " "):
                    line = f"{mark} {labels[mark]}"
                if mark in labels or line == "=======":
                    line = s(line, "magenta")
                out.append("      " + line)
    return out


def _in_files(res: dict[str, Any]) -> str:
    files = res.get("files") or []
    return f" in {', '.join(files)}" if files else ""


def _status(res: dict[str, Any]) -> str:
    """A non-clean trial-merge result of the change itself, in words."""
    st = res.get("status", "?")
    if st == "blocked":
        return f"BLOCKED by {res.get('by', '?')} (a change below it does not apply)"
    if st == "error":
        return f"ERROR: {res.get('reason', 'unknown')}"
    line = st.upper() + _in_files(res)
    if res.get("merge_conflict"):
        line += f" (the series under merge {(res.get('on_merge') or {}).get('cn') or '?'} conflict)"
    elif res.get("by"):
        line += f" (blocked by {res['by']})"
    elif res.get("under"):
        line += f" (on top of its parent {res['under']})"
    return line


def _header(r: dict[str, Any], s: _Style) -> list[str]:
    cn, branch = r.get("change"), r.get("branch", "master")
    out = [s(f"{cn} PS{r.get('patchset', '?')}", "bold") + f"  {r.get('subject', '')}"]
    who = [r.get("owner") or "?", _READINESS.get(r.get("readiness"), r.get("readiness") or "?")]
    out.append(" · ".join(who) + _tags(r))
    base = r.get("base") or {}
    if base:
        behind = base.get("behind")
        line = f"base: {behind} behind {branch}" if behind else f"base: on the {branch} tip"
        if base.get("rebase"):
            line += f", rebase {base['rebase']}"
        out.append(s(line, "dim"))
    ob = r.get("on_branch") or {}
    if ob.get("status") == "clean":
        out.append(f"{branch}: " + s("lands cleanly", "green"))
    elif ob:
        out.append(f"{branch}: " + s(_status(ob), "red"))
    nx = r.get("on_next") or {}
    if nx.get("status") == "clean":
        out.append(f"{branch}-next: " + s("lands cleanly", "green"))
    elif nx.get("status") == "conflict":
        w = nx.get("with") or {}
        out.append(f"{branch}-next: " + s(f"CONFLICTS with {w.get('cn', '?')}"
                                          + _in_files(nx), "red")
                   + (f"  {w['subject']}" if w.get("subject") else ""))
    elif nx.get("status") == "queued":
        out.append(f"{branch}-next: " + s("queued in it already", "green"))
    elif nx.get("status") in ("blocked", "error"):
        out.append(f"{branch}-next: " + s(_status(nx), "red"))
    elif nx:
        why = nx.get("status", "?") + (f": {nx['reason']}" if nx.get("reason") else "")
        out.append(s(f"{branch}-next: not checked ({why})", "dim"))
    for name, b in (r.get("batches") or {}).items():
        out.append(_batch_line(name, b, r.get("patchset"), branch, s))
    return out


def _batch_line(name: str, b: dict[str, Any], ps: Any, branch: str, s: _Style) -> str:
    """The change on a batch merge (on_batches)."""
    st = b.get("status")
    if st == "queued":
        return f"{name}: " + s(f"in {branch}-next already", "green")
    if st == "clean":
        return f"{name}: " + s("lands cleanly", "green")
    if st == "member":
        what = (f"in it at PS{b['member_ps']}, current PS{ps}" if b.get("member_ps")
                else "in it already")
        return f"{name}: " + s(what, "yellow" if b.get("member_ps") else "green")
    if st == "conflict":
        with_ = ", ".join(str(w.get("cn")) for w in b.get("with") or [])
        return f"{name}: " + s("CONFLICTS" + (f" with {with_}" if with_ else "")
                               + _in_files(b), "red")
    if st == "batch-does-not-apply":
        at = b.get("at") or {}
        why = _in_files(at) or (f": {at['reason']}" if at.get("reason") else "")
        return s(f"{name}: not checked, the batch does not apply ({at.get('cn', '?')}{why})",
                 "yellow")
    if st in ("blocked", "error"):
        with_ = ", ".join(f"{w.get('cn')}{_in_files(w)}" for w in b.get("with") or [])
        return f"{name}: " + s(_status(b) + (f"; it conflicts with {with_}" if with_ else ""),
                               "red")
    why = (st or "?") + (f": {b['reason']}" if b.get("reason") else "")
    return s(f"{name}: not checked ({why})", "dim")


def _merge_line(m: dict[str, Any]) -> str:
    """A merge the stack stands on: its parents and what became of each."""
    names = [str(p.get("cn") or "?") for p in m.get("parents") or []]
    what = {"landed": "landed", "in-flight": "lands first",
            "off-branch": "does not land (left out)"}
    fates = []
    for p in m.get("parents") or []:
        who = ", ".join(map(str, p.get("series") or [])) or str(p.get("cn") or "?")
        fates.append(f"{who} {what.get(p.get('status'), p.get('status') or '?')}")
    merge = m.get("cn") or "(a local merge commit)"
    return f"on merge {merge} ({' + '.join(names)}; never lands): {'; '.join(fates)}"


def _series_clash(mc: dict[str, Any]) -> str:
    """The needs-rebase line for series under a merge that conflict."""
    series = mc.get("series") or []
    at = mc.get("at")
    i = next((i for i, x in enumerate(series) if at in x), len(series))
    before = " + ".join(", ".join(map(str, x)) for x in series[:i]) or "the branch"
    files = f" ({', '.join(mc['files'])})" if mc.get("files") else ""
    line = (f"does not land: the series under merge {mc.get('merge') or '?'} conflict, "
            f"{at} does not apply on {before}{files}")
    return line + (f" (for {mc['for']})" if mc.get("for") else "")


def _own_stack(r: dict[str, Any], s: _Style) -> list[str]:
    out: list[str] = []
    if r.get("status") == "needs-rebase":
        onto = r.get("rebase_onto")
        if r.get("rebase_cause") == "merge" and r.get("merge_conflict"):
            out.append(s(_series_clash(r["merge_conflict"]), "red"))
        elif r.get("rebase_cause") == "parent" and onto:
            line = f"needs a rebase onto {onto['cn']}"
            if onto.get("ps") is not None:
                line += f" PS{onto['ps']}"
            if onto.get("for"):
                line += f" (for {onto['for']})"
            out.append(s(line + ": it does not apply on its parent's current patchset", "red"))
        else:
            out.append(s(f"needs a rebase onto {r.get('branch', 'the branch')}: "
                         "it does not apply on the tip", "red"))
    op = r.get("outdated_parent")
    if op:
        if op.get("status") == "clean":
            out.append(s(f"on an older patchset of parent {op.get('cn')}, "
                         "but lands with the current one: leave it", "dim"))
        elif op.get("status") == "conflict":
            files = f" ({', '.join(op['files'])})" if op.get("files") else ""
            out.append(s(f"on an older patchset of parent {op.get('cn')}, "
                         f"and conflicts with the current one{files}", "red"))
        else:
            out.append(s(f"on an older patchset of parent {op.get('cn')}; does not land "
                         f"with the current one for another reason ({op.get('status')})",
                         "yellow"))
    stack = r.get("own_stack") or {}
    for kind in ("parents", "children"):
        for m in stack.get(kind) or []:
            if m.get("batch"):
                out.append(s(f"on {m['batch']} ({m.get('cn')}; never lands)", "dim"))
                continue
            if m.get("merge"):
                out.append(s(_merge_line(m), "dim"))
                continue
            if m.get("status") == "clean":
                continue
            line = (f"{kind[:-1] if kind == 'parents' else 'child'} {m.get('cn')}: "
                    f"{m.get('status')}{_in_files(m)}")
            par = m.get("parent")
            if par:
                line += (f" (conflicts with the current patchset of {par.get('cn')}"
                         f"{_in_files(par)})")
            old = m.get("on_old_patchset")
            if old:
                line += f" (on PS{old.get('ps')} of {old.get('of')}, current {old.get('current')})"
            out.append(s(line, "yellow"))
    return ["", s("OWN STACK", "bold"), *("  " + x for x in out)] if out else []


def _collisions(r: dict[str, Any], s: _Style) -> list[str]:
    entries = r.get("conflicts")
    if not entries:
        return []
    target, branch = r.get("change"), r.get("branch", "master")
    groups = group_by_root(entries)
    out = ["", s(f"COLLISIONS  {len(groups)} root patch{'es' if len(groups) != 1 else ''}"
                 f" ({len(entries)} pair{'s' if len(entries) != 1 else ''})", "bold")]
    for root, kids in groups:
        cn = root["cn"]
        ref = kids[0] if root.get("synthesized") else root
        subject = root.get("subject") or "(collides only through the changes stacked on it)"
        out.append(s("✗ ", "red") + s(str(cn), "bold", "red") + f"  {subject}"
                   + s(f"  {root.get('owner', '?')}", "dim"))
        out.append(f"    {_tier(root.get('tier'), branch, root.get('batch'))}{_tags(root)} · "
                   f"{_landing(ref.get('landing'), cn)}")
        files = ref.get("files") if not root.get("synthesized") else sorted(
            {f for k in kids for f in k.get("files") or []})
        if files:
            out.append(f"    files: {', '.join(files)}")
        if root.get("own_via"):
            oc = root.get("own_via_change") or {}
            out.append(f"    in this change's parent {root['own_via']} ({oc.get('owner', '?')})")
        out.append(f"    who moves: {_who_moves(ref, cn, target, root.get('owner'))}")
        if kids:
            out.append(s(f"    stacked on it, same conflict: {_join_by_tier(kids, branch)}", "dim"))
        out.extend(_hunk_lines(root, cn, target, s))
        for k in kids:
            if k.get("hunks"):
                out.append(s(f"    trial merge with {k['cn']}, stacked on {cn}:", "dim"))
                out.extend(_hunk_lines(k, k["cn"], target, s))
    return out


def _silent(r: dict[str, Any], s: _Style) -> list[str]:
    entries = r.get("silent_only") or []
    if not entries:
        return []
    target, branch = r.get("change"), r.get("branch", "master")
    out = ["", s("SILENT  merge cleanly but define the same thing twice", "bold")]
    for e in entries:
        out.append(s("! ", "yellow") + s(str(e["cn"]), "bold")
                   + (f"  {e['subject']}" if e.get("subject") else "")
                   + (s(f"  {e['owner']}", "dim") if e.get("owner") else ""))
        out.append(f"    {_tier(e.get('tier'), branch, e.get('batch'))}{_tags(e)}")
        for x in e.get("silent") or []:
            out.append(f"    {x.get('check')} in {x.get('file')}: {x.get('what')}")
        out.append(f"    who moves: {_who_moves(e, e['cn'], target)}")
    return out


def _watch(r: dict[str, Any], s: _Style) -> list[str]:
    entries = r.get("watch") or []
    if not entries:
        return []
    branch = r.get("branch", "master")
    out = ["", s("WATCH  merge cleanly but edit the same function", "bold")]
    for e in entries:
        out.append(s("~ ", "yellow") + s(str(e["cn"]), "bold") + f"  {e.get('subject', '')}"
                   + s(f"  {e.get('owner', '?')} · {_tier(e.get('tier'), branch, e.get('batch'))}"
                     f"{_tags(e)}", "dim"))
        for sf in e.get("same_function") or []:
            out.append(f"    {', '.join(sf.get('functions') or [])} in {sf.get('file')}")
    return out


def _counts(r: dict[str, Any], s: _Style) -> list[str]:
    out: list[str] = []
    errors = r.get("errors") or []
    if errors:
        out += ["", s("TRIAL MERGE FAILED  not known to be clean", "bold")]
        out += [f"  {e.get('cn')}: {e.get('reason', '')}" for e in errors]

    def n(key: str) -> int:
        v = r.get(key)
        return v if isinstance(v, int) else len(v or [])

    out += ["", s(f"{n('clean')} clean · {n('already_conflicting')} already conflicting · "
                  f"{n('not_tried')} not tried · {n('skipped')} skipped", "dim")]
    reasons: dict[str, int] = {}
    for sk in r.get("skipped") or []:
        reason = sk.get("reason") or "?"
        if reason.startswith("stacked on "):
            reason = "stacked on a skipped change"
        else:
            reason = reason.split(" (", 1)[0]
        reasons[reason] = reasons.get(reason, 0) + 1
    if reasons:
        out.append(s("skipped: " + ", ".join(f"{n} {k}" for k, n in reasons.items()), "dim"))
    out += [s(f"note: {x}", "dim") for x in r.get("notes") or []]
    return out


def render(result: dict[str, Any], color: bool, rerun: list[str] | None = None) -> str:
    """The --human report for one `gc conflicts` result (compact form).
    `rerun` is the command line that produced it, which the hint repeats
    with --hunks-for so it can be pasted as is."""
    s = _Style(color)
    lines = _header(result, s) + _own_stack(result, s)
    body = _collisions(result, s) + _silent(result, s) + _watch(result, s)
    if result.get("status") == "ok" and not result.get("conflicts") \
            and not result.get("silent_only"):
        body = ["", s("no collisions", "green")] + body
    lines += body + _counts(result, s)
    roots = group_by_root(result.get("conflicts") or [])
    if roots and not any(e.get("hunks") for e in result.get("conflicts") or []):
        root, kids = roots[0]
        tried = kids[0]["cn"] if root.get("synthesized") else root["cn"]
        argv = rerun or ["gerrit", "conflicts", str(result.get("change")), "--human"]
        lines.append(s("to see the conflicting lines: "
                       + shlex.join([*argv, "--hunks-for", str(tried)]), "dim"))
    return "\n".join(lines)
