"""conflicts: one change against the open changes likely to land around it.

The target (a change, or a local commit standing in for it with
--commit) and its in-flight parents form the focus stack. The open
changes on the same branch that touch its files are the candidates:
those that need a new patchset anyway are skipped, the rest tiered
(conflict_candidates.py). Each candidate in a checked tier is
trial-merged against the target in both landing orders, both stacks on
the branch tip as cherry-pick submit lands them (conflicts.py, focus
mode), and each collision says which side should move (`fix_side`).
Where a change sits does not matter: two changes collide only when they
do not land together. A target that does not land on the tip is paired
with nothing until it is rebased.

A merge change (a merge commit uploaded so that a change can be built
on two series) never lands: it is no candidate, and a target or
candidate on one stands on both series, the in-flight changes under
each of its parents. An octopus merge (three or more parents, a test
build) is ignored. The engine lands such a stack series by series.

A batch merge (an octopus merge change listed in BATCH_MERGES, the next
-next batch) is ignored the same way, but the target is also landed on
its commit, as on -next, and the open changes in it rank right below
the -next ones.

run_conflicts runs the steps in order: open target -> related changes
and branch tips -> uploaded focus stack -> branch and -next (fetched with that stack)
-> local focus stack -> candidate selection -> engine -> older parent
patchsets; conflict_report.py turns the result into the printed JSON.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import requests

from ..conflict_candidates import (
    DEFAULT_RANKS,
    Ranks,
    Selection,
    classify,
    phrase,
    query_candidates,
)
from ..conflict_human import render as render_human, use_color
from ..conflict_report import Checked, compact, report, target_tier
from ..conflicts import (
    MERGE_REASON,
    OCTOPUS,
    Batch,
    ConflictCheckError,
    ConflictRepoError,
    Patch,
    Repo,
    base_info,
    batch_merges,
    change_id_lookup,
    change_ref,
    changes_by_commit,
    check_conflicts,
    commit_lookup,
    read_batches,
)
from ..errors import ErrorCode
from ..parallel import parallel_map
from ._helpers import _cli, error_code_for, exit_code_for, output_error, output_success

_DETAIL = ("CURRENT_REVISION", "CURRENT_COMMIT", "LABELS", "DETAILED_LABELS",
           "DETAILED_ACCOUNTS")
_OPTIONS = "".join(f"&o={o}" for o in _DETAIL)
# with ALL_REVISIONS, which changes_by_commit adds
_WALK_OPTIONS = "".join(f"&o={o}" for o in _DETAIL[1:])
_MAX_DEPTH = 100
# classify with this age only skips for a vote that needs a new patchset
_NEVER_STALE = 10 ** 6


def _client() -> Any:
    return _cli().GerritCommentsClient()


def _current(change: dict[str, Any]) -> tuple[str, int, str]:
    """(commit, patchset, parent commit) of the current revision."""
    sha = change.get("current_revision") or ""
    rev = (change.get("revisions") or {}).get(sha) or {}
    parents = (rev.get("commit") or {}).get("parents") or []
    return sha, rev.get("_number", 0), parents[0].get("commit", "") if parents else ""


def _parents(change: dict[str, Any]) -> list[str]:
    """Every parent commit of the current revision."""
    rev = (change.get("revisions") or {}).get(change.get("current_revision") or "") or {}
    return [p.get("commit", "") for p in (rev.get("commit") or {}).get("parents") or []]


def _entry_parents(entry: dict[str, Any]) -> list[str]:
    """Every parent commit of a /related entry."""
    return [p.get("commit", "") for p in entry["commit"].get("parents") or []]


def _query(client: Any, q: str, options: str = _OPTIONS) -> list[dict[str, Any]]:
    return client.rest.get(f"/changes/?q={quote(q, safe='')}{options}&n=500") or []


class _Patchsets:
    """Which patchset of which change each known commit is, and each
    change's current patchset."""

    def __init__(self) -> None:
        self.of: dict[str, tuple[int, int]] = {}
        self.current: dict[int, int] = {}

    def add_change(self, change: dict[str, Any]) -> None:
        cn = change.get("_number", 0)
        for sha, rev in (change.get("revisions") or {}).items():
            if rev.get("_number"):
                self.of[sha] = (cn, rev["_number"])
        if ps := _current(change)[1]:
            self.current[cn] = ps

    def add_related(self, entry: dict[str, Any]) -> None:
        cn = entry["_change_number"]
        self.of[entry["commit"]["commit"]] = (cn, entry.get("_revision_number", 0))
        if entry.get("_current_revision_number"):
            self.current[cn] = entry["_current_revision_number"]

    def older(self, commit: str, below: int | None = None) -> dict[str, int] | None:
        """{"of", "ps", "current"} when `commit` is an older patchset (of
        change `below`, when given)."""
        cn, ps = self.of.get(commit, (0, 0))
        cur = self.current.get(cn)
        if not ps or not cur or ps == cur or (below is not None and cn != below):
            return None
        return {"of": cn, "ps": ps, "current": cur}


def _fetch(repo: Repo, remote: str, refs: dict[str, str]) -> None:
    """Fetch the refs ({commit: ref}) whose commits are not in repo."""
    missing = repo.missing(list(refs))
    if missing:
        repo.fetch_refs(remote, [refs[c] for c in refs if c in missing])


def _ancestors(client: Any, project: str, branch: str, changes: dict[int, dict[str, Any]],
               known: set[int], owners: dict[str, tuple[int, str]],
               merges: dict[int, list[str]] | None = None,
               start: set[str] | None = None) -> dict[int, dict[str, Any]]:
    """The in-flight changes `changes` (and the commits `start`) stand
    on, transitively, that are not in `known`. Every revision seen goes
    into `owners`. A merge change is walked through, not found: its
    current parents go into `merges`; an octopus merge is not walked."""
    found: dict[int, dict[str, Any]] = {}
    known = set(known) | set(changes)
    merges = {} if merges is None else merges
    todo = {p for c in changes.values() if len(ps := _parents(c)) < OCTOPUS for p in ps if p}
    todo |= start or set()
    force = set(start or ())  # looked up even when their owner is known
    seen: set[str] = set()
    for _ in range(_MAX_DEPTH):
        shas = sorted(s for s in todo if s not in seen and (s not in owners or s in force))
        if not shas:
            break
        seen.update(shas)
        todo = set()
        for c in changes_by_commit(client.rest.get, shas, options=_WALK_OPTIONS):
            cn = c.get("_number", 0)
            for h in c.get("revisions") or {}:
                owners[h] = (cn, c.get("status", ""))
            if (c.get("status") != "NEW" or c.get("project") != project
                    or c.get("branch") != branch or cn in known):
                continue
            known.add(cn)
            parents = _parents(c)
            if len(parents) >= OCTOPUS:
                continue
            if len(parents) == 2:
                merges[cn] = parents
                todo.update(parents)
                continue
            found[cn] = c
            if parent := _current(c)[2]:
                todo.add(parent)
    return found


def _target_stack(client: Any, change: dict[str, Any], related: list[dict[str, Any]],
                  owners: dict[str, tuple[int, str]], patchsets: _Patchsets,
                  own_merges: set[int] | None = None,
                  ) -> tuple[list[Patch], dict[int, dict[str, Any]]]:
    """The uploaded target and its in-flight parents, bottom first (not
    fetched: _branch fetches them with the branch). Below the related
    list's chain come the changes the bottom parent's current patchset
    stands on: the engine picks that patchset, so its parents are part
    of the stack whether or not the target's chain has them. A merge
    change in the chain stands for the chains under each of its
    parents, one after the other; an octopus merge for nothing."""
    cn = change["_number"]
    by_sha = {e["commit"]["commit"]: e for e in related}
    bottoms: list[int] = []

    def walk(sha: str, depth: int) -> list[int]:
        chain: list[int] = []
        while sha in by_sha and by_sha[sha].get("status") == "NEW" \
                and by_sha[sha]["_change_number"] != cn:
            e = by_sha[sha]
            parents = _entry_parents(e)
            if len(parents) >= 2:
                under: list[int] = []
                if len(parents) < OCTOPUS and depth < _MAX_DEPTH:
                    if own_merges is not None:
                        own_merges.add(e["_change_number"])
                    for p in parents:
                        under += [n for n in walk(p, depth + 1) if n not in under]
                return under + chain[::-1]
            chain.append(e["_change_number"])
            sha = parents[0] if parents else ""
        if chain:
            bottoms.append(chain[-1])
        return chain[::-1]

    below = walk(_current(change)[2], 0)
    details = {c["_number"]: c for c in _query(client, " OR ".join(f"change:{n}" for n in below))} \
        if below else {}
    for d in details.values():
        patchsets.add_change(d)
    in_chain = {e["_change_number"]: e["commit"]["commit"] for e in related}
    merges: dict[int, list[str]] = {}
    for b in dict.fromkeys(bottoms):
        bottom = details.get(b)
        # the chain already goes below the patchset it names
        if bottom is None or _current(bottom)[0] == in_chain.get(b):
            continue
        found = _ancestors(client, change["project"], change["branch"],
                           {b: bottom}, set(below) | {cn}, owners, merges)
        if own_merges is not None:
            own_merges.update(merges)
        deeper = [n for n in _stands_on(b, {**found, b: bottom}, owners, merges)
                  if n not in below]
        for n in deeper:
            details[n] = found[n]
            patchsets.add_change(found[n])
        at = below.index(b)
        below[at:at] = deeper[::-1]
    patches = []
    for n in below:
        if n in details:
            commit, ps, _ = _current(details[n])
        else:
            e = next(e for e in related if e["_change_number"] == n)
            commit, ps = e["commit"]["commit"], e["_revision_number"]
        owners[commit] = (n, "NEW")
        patches.append(Patch(n, ps, commit))
    commit, ps, _ = _current(change)
    patches.append(Patch(cn, ps, commit))
    return patches, details


def _local_commits(repo: Repo, tip: str, sha: str) -> list[str]:
    """The commits from the branch to `sha` along first parents, bottom
    first, the commits under a merge's other parents right before it."""
    out: list[str] = []
    seen: set[str] = set()

    def walk(head: str, depth: int) -> None:
        commits = [c for c in repo.first_parent_range(tip, head) if c not in seen]
        seen.update(commits)
        parents = repo.parents(commits)
        for c in commits:
            ps = parents.get(c) or []
            if 2 <= len(ps) < OCTOPUS and depth < _MAX_DEPTH:
                for p in ps[1:]:
                    walk(p, depth + 1)
            out.append(c)

    walk(sha, 0)
    return out


def _local_stack(client: Any, repo: Repo, remote: str, change: dict[str, Any], commit: str,
                 tip: str, owners: dict[str, tuple[int, str]], patchsets: _Patchsets,
                 own_merges: set[int] | None = None,
                 ) -> tuple[list[Patch], dict[int, dict[str, Any]]]:
    """The local commit and the changes below it, bottom first. A commit
    without an open change of its own belongs to the change above it,
    the ones above the top change to the target. A change below the
    target whose local commit is an older patchset of it is its current
    patchset instead, the commit above standing on the older one as on
    Gerrit; a local commit that is no patchset stays (the user edits
    that change too).

    A merge commit is no change's, whatever its Change-Id says: the
    commits under each of its parents come first, the first parent's
    then the second's, and the commit above it stands on it. Commits
    without a change of their own directly under a merge belong to no
    change, so their edits are not tried; a parent that only they reach
    is a base off the branch."""
    cn, project, branch = change["_number"], change["project"], change["branch"]
    sha = repo.rev_parse(commit)
    if sha is None:
        raise ConflictRepoError(f"{commit}: not in {repo.path}")
    if len(repo.parents([sha]).get(sha) or []) > 1:
        raise ConflictRepoError(f"{commit} is a merge commit; merges never land: pass the "
                                f"commit of change {cn}")
    local = _local_commits(repo, tip, sha)
    msgs = repo.messages(local)
    ids = sorted({cid for _subject, cid in msgs.values() if cid})
    by_id: dict[str, dict[str, Any]] = {}
    if ids:
        q = (f"({' OR '.join(f'change:{i}' for i in ids)}) "
             f"project:{phrase(project)} branch:{phrase(branch)}")
        by_id = {c["change_id"]: c for c in _query(client, q, _OPTIONS + "&o=ALL_REVISIONS")
                 if c.get("status") == "NEW"}
        for c in by_id.values():
            patchsets.add_change(c)
    of = repo.parents(local)
    groups: list[list[Any]] = []  # [change, commit, base], bottom first
    run_base, prev = "", None
    for c in local:
        first = (of.get(c) or [""])[0]
        if first != prev:  # the bottom of a series
            run_base = first
        prev = c
        if len(of.get(c) or []) > 1:
            if (merge := by_id.get(msgs.get(c, ("", ""))[1])) is not None:
                owners[c] = (merge["_number"], "NEW")
                if own_merges is not None:
                    own_merges.add(merge["_number"])
            run_base = c
            continue
        found = by_id.get(msgs.get(c, ("", ""))[1])
        if found is None:
            continue
        # the same change twice: its first commit belongs to its last
        earlier = next((g for g in groups if g[0]["_number"] == found["_number"]), None)
        if earlier is not None:
            groups.remove(earlier)
        groups.append([found, c, earlier[2] if earlier else run_base])
        run_base = c
    at = next((i for i, g in enumerate(groups) if g[0]["_number"] == cn), None)
    if at is None:
        raise ConflictRepoError(
            f"{commit}: no commit between {branch} and it belongs to change {cn}")
    if at != len(groups) - 1:
        above = ", ".join(str(g[0]["_number"]) for g in groups[at + 1:])
        raise ConflictRepoError(f"{commit}: change(s) {above} sit above {cn}; pass {cn}'s commit")
    groups[-1][1] = sha
    parents = repo.parents([g[1] for g in groups])
    patches = []
    newer: dict[str, str] = {}
    for found, top, base in groups:
        n = found["_number"]
        owners[top] = (n, "NEW")
        cur, cur_ps, _ = _current(found)
        if n != cn and patchsets.older(top, n):
            owners[cur] = (n, "NEW")
            newer[cur] = change_ref(n, cur_ps)
            patches.append(Patch(n, cur_ps, cur))
        else:
            patches.append(Patch(n, 0, top, "" if parents.get(top) == [base] else base))
    _fetch(repo, remote, newer)
    return patches, {g[0]["_number"]: g[0] for g in groups[:-1]}


@dataclass
class _Branch:
    """The checkout and the branch the target lands on."""
    repo: Repo
    remote: str
    project: str
    branch: str
    tip: str
    next_branch: str
    queued_ids: set[str]  # Change-Ids queued on a current -next
    heads: dict[str, str]  # branch and -next tips; a missing one left out
    batches: list[Batch] = field(default_factory=list)

    @property
    def batched(self) -> dict[int, str]:
        """The open changes in a batch merge -> its name."""
        out: dict[int, str] = {}
        for b in self.batches:
            for n in b.members:
                out.setdefault(n, b.name)
        return out


@dataclass
class _Around:
    """What the target's related list says: who owns each commit seen,
    and the open children above it."""
    related: list[dict[str, Any]]
    owners: dict[str, tuple[int, str]]
    patchsets: _Patchsets
    children: list[Patch]
    child_base: dict[int, str]  # child -> the commit it stands on
    # the merge changes in the target's stack or above it: never
    # candidates
    merges: set[int] = field(default_factory=set)
    # the other parents of the merges a child stands on: the changes
    # under them land before the child
    merge_sides: set[str] = field(default_factory=set)


@dataclass
class _Focus:
    """The stack being checked: the target (or its local commit) on top
    of its in-flight parents."""
    stack: list[Patch]  # bottom first
    parents_detail: dict[int, dict[str, Any]]
    diff_of: dict[str, str]  # commit -> the commit its own diff starts from
    paths: list[str]  # every file the stack changes

    @property
    def cns(self) -> list[int]:
        return [p.cn for p in self.stack]


def _open_target(client: Any, change: str, listed: dict[int, str]
                 ) -> tuple[int, dict[str, Any]]:
    _base, cn = _cli().GerritCommentsClient.parse_gerrit_url(change)
    target = client.rest.get(f"/changes/{cn}?{_OPTIONS[1:]}")
    if target.get("status") != "NEW":
        raise ConflictRepoError(f"change {cn} is {target.get('status')}; only an open "
                                "change can be checked")
    if (name := listed.get(cn)) is not None:
        raise ConflictRepoError(f"{cn} is {name} (a batch merge); it never lands. Run it on "
                                f"a change to see whether it lands on {name}.")
    if len(_parents(target)) > 1:
        raise ConflictRepoError(_merge_refusal(client, cn, len(_parents(target))))
    return cn, target


def _merge_refusal(client: Any, cn: int, parents: int) -> str:
    """Why a merge change is not checked, and the open changes on top of
    it (on any of its patchsets) to check instead."""
    revisions = set((client.rest.get(f"/changes/{cn}?o=ALL_REVISIONS") or {})
                    .get("revisions") or {})
    related = (client.rest.get(f"/changes/{cn}/revisions/current/related") or {}) \
        .get("changes") or []
    children = sorted({e["_change_number"] for e in related
                       if e.get("status") == "NEW" and e["_change_number"] != cn
                       and len(_entry_parents(e)) == 1
                       and _entry_parents(e)[0] in revisions})
    what = "a merge change" if parents < OCTOPUS else f"an octopus merge ({parents} parents)"
    on_top = (f"Run it on the change on top of it: {', '.join(map(str, children))}"
              if children else "No open change is on top of it")
    return f"{cn} is {what}; merges never land. {on_top}"


def _related_and_tips(client: Any, repo: Repo, remote: str, cn: int, target: dict[str, Any],
                      listed: dict[int, str]
                      ) -> tuple[list[dict[str, Any]], dict[str, str],
                                 tuple[list[Batch], list[dict[str, Any]]]]:
    """The target's related changes, the branch and -next tips and the
    batch merges (read_batches), read at once."""
    branches = [target["branch"], f"{target['branch']}-next"]
    related, heads, batches = parallel_map(lambda read: read(), [
        lambda: client.rest.get(f"/changes/{cn}/revisions/current/related"),
        lambda: _branch_tips(client, repo, remote, target["project"], branches),
        lambda: read_batches(client.rest.get, target["project"], target["branch"], listed)])
    return (related or {}).get("changes") or [], heads, batches


def _branch_tips(client: Any, repo: Repo, remote: str, project: str,
                 branches: list[str]) -> dict[str, str]:
    """Tip of each branch that exists. By REST: `git ls-remote` over
    SSH costs a connection of seconds; it is the fallback."""
    try:
        revs = parallel_map(lambda b: client.get_branch_revision(project, b), branches)
    except (requests.RequestException, OSError, ValueError):
        return repo.branch_tips(remote, branches)
    return {b: r for b, r in zip(branches, revs) if r}


def _clone(repo_path: str, project: str, gerrit_url: str = "<gerrit-url>") -> tuple[Repo, str]:
    """The checkout and its remote for `project`."""
    repo = Repo(repo_path)
    remote = repo.resolve_remote(project)
    if remote is None:
        raise ConflictRepoError(
            f"{repo.path}: no remote fetches {project} from Gerrit, whose refs/changes "
            f"the trial merges need (a mirror has none); add one (git remote add gerrit "
            f"{gerrit_url.rstrip('/')}/{project}) or pass --repo a clone that has one")
    return repo, remote


def _branch(repo: Repo, remote: str, target: dict[str, Any], heads: dict[str, str],
            refs: dict[str, str], batches: list[Batch]) -> _Branch:
    """Fetch the branch and its -next (`heads`, their tips as Gerrit has
    them), with `refs` ({commit: ref}) in the same fetch: each fetch is
    an SSH connection of seconds. A tip the remote does not deliver (a
    mirror behind Gerrit, a -next pushed again since) is read from the
    remote instead. A stale -next holds what already landed, so nothing
    in it counts as queued."""
    project, branch = target["project"], target["branch"]
    next_branch = f"{branch}-next"
    if branch not in heads:
        raise ConflictCheckError(f"{remote} has no branch {branch}")
    refs = {**refs, **{b.commit: change_ref(b.cn, b.ps) for b in batches}}
    _fetch(repo, remote, {**refs, **{sha: f"refs/heads/{b}" for b, sha in heads.items()}})
    if repo.missing(list(heads.values())):
        heads = repo.branch_tips(remote, [branch, next_branch])
        if branch not in heads:
            raise ConflictCheckError(f"{remote} has no branch {branch}")
        _fetch(repo, remote, {sha: f"refs/heads/{b}" for b, sha in heads.items()})
        if repo.missing([heads[branch]]):
            raise ConflictCheckError(f"could not fetch {branch} from {remote}")
    tip, next_tip = heads[branch], heads.get(next_branch)
    queued_ids: set[str] = set()
    if next_tip and not repo.missing([tip, next_tip]) and repo.is_ancestor(tip, next_tip):
        queue = repo.first_parent_range(tip, next_tip)
        queued_ids = {cid for _subject, cid in repo.messages(queue).values() if cid}
    return _Branch(repo, remote, project, branch, tip, next_branch, queued_ids, heads, batches)


def _around(get: Any, cn: int, target: dict[str, Any], related: list[dict[str, Any]]
            ) -> _Around:
    owners: dict[str, tuple[int, str]] = {}
    patchsets = _Patchsets()
    for e in related:
        owners[e["commit"]["commit"]] = (e["_change_number"], e.get("status", ""))
        patchsets.add_related(e)
    owners[_current(target)[0]] = (cn, target.get("status", ""))
    patchsets.add_change(target)
    at = next((i for i, e in enumerate(related) if e.get("_change_number") == cn), 0)
    every = list(reversed(related[:at]))
    sides: set[str] = set()
    above_merges: set[int] = set()
    above = [e for e in every if e.get("status") == "NEW"
             and len(_entry_parents(e)) < OCTOPUS]
    # a child on an older patchset of the change below it: the related
    # list only has the patchsets in the chain
    loose = sorted({p["commit"] for e in above for p in e["commit"].get("parents") or []}
                   - set(owners))
    for c in changes_by_commit(get, loose) if loose else []:
        for h in c.get("revisions") or {}:
            owners[h] = (c.get("_number", 0), c.get("status", ""))
        patchsets.add_change(c)
    if any(len(_entry_parents(e)) > 1 for e in every):
        # through a merge change, which never lands itself, only; an
        # octopus merge holds nothing of the target's
        mine, above = {cn}, []
        for e in every:
            parents = _entry_parents(e)
            if len(parents) >= OCTOPUS or not any(
                    (owners.get(p) or (0, ""))[0] in mine for p in parents):
                continue
            mine.add(e["_change_number"])
            if len(parents) == 1 and e.get("status") == "NEW":
                above.append(e)
            elif len(parents) > 1:
                sides.update(p for p in parents if (owners.get(p) or (0, ""))[0] not in mine)
                above_merges.add(e["_change_number"])
    children = [Patch(e["_change_number"], e["_revision_number"], e["commit"]["commit"])
                for e in above]
    child_base = {e["_change_number"]: (e["commit"].get("parents") or [{}])[0].get("commit", "")
                  for e in above}
    return _Around(related, owners, patchsets, children, child_base, merges=above_merges,
                   merge_sides=sides)


def _focus(client: Any, br: _Branch, target: dict[str, Any], commit: str | None,
           ar: _Around, uploaded: tuple[list[Patch], dict[int, dict[str, Any]]] | None
           ) -> _Focus:
    """`uploaded`: _target_stack's result, for the uploaded target."""
    if commit:
        stack, parents_detail = _local_stack(client, br.repo, br.remote, target, commit, br.tip,
                                             ar.owners, ar.patchsets, ar.merges)
    else:
        assert uploaded is not None
        stack, parents_detail = uploaded
    bases = br.repo.parents([p.commit for p in stack if not p.base])
    diff_of = {p.commit: p.base or (bases.get(p.commit) or [""])[0] for p in stack}
    paths = sorted(set().union(*br.repo.changed_files(
        {c: b for c, b in diff_of.items() if b}).values()))
    return _Focus(stack, parents_detail, diff_of, paths)


def _query_step(client: Any, br: _Branch, paths: list[str], own: set[int], with_: list[int],
                max_age: int, sel: Selection) -> None:
    """The open changes on the target's files, plus the --with ones. An
    octopus merge is a test build: never a candidate, never listed."""
    sel.found = {c["_number"]: c for c in query_candidates(
        client, br.project, br.branch, paths, max_age, frozenset(br.queued_ids), sel.ranks,
        frozenset(sel.batched))
        if c["_number"] not in own and len(_parents(c)) < OCTOPUS}
    sel.forced = set(with_ or []) - own
    sel.skipped = [{"cn": n, "reason": "own stack"} for n in sorted(set(with_ or []) & own)]
    if sel.forced - set(sel.found):
        extra = _query(client, " OR ".join(f"change:{n}"
                                           for n in sorted(sel.forced - set(sel.found))))
        for c in extra:
            if c.get("status") == "NEW" and c.get("project") == br.project \
                    and c.get("branch") == br.branch and c["_number"] in sel.forced:
                sel.found[c["_number"]] = c
        sel.skipped += [{"cn": n, "reason": f"not open on {br.project} {br.branch}"}
                        for n in sorted(sel.forced - set(sel.found))]


def _tier_step(target: dict[str, Any], queued_ids: set[str], max_age: int, now: datetime,
               sel: Selection) -> None:
    """A tier for each found change, or the reason it is dropped."""
    for n in sorted(sel.found):
        if len(_parents(sel.found[n])) > 1:
            sel.skipped.append({"cn": n, "reason": MERGE_REASON})
            continue
        tier, reason = classify(sel.found[n], target, queued_ids, max_age, now, sel.ranks,
                                sel.batched)
        if tier is None and n in sel.forced:
            tier = "other"
        if tier is None:
            sel.skipped.append({"cn": n, "reason": reason})
        else:
            sel.tiers[n] = tier


def _stands_on(n: int, every: dict[int, dict[str, Any]], owners: dict[str, tuple[int, str]],
               merges: dict[int, list[str]] | None = None) -> list[int]:
    """The changes of `every` that change `n` stands on, nearest first;
    a merge change (in `merges`: its parents) stands for the changes
    under each of its parents, one parent after the other."""
    out: list[int] = []

    def down(sha: str, depth: int) -> None:
        o = owners.get(sha)
        while o is not None:
            if merges and o[0] in merges:
                for p in merges[o[0]] if depth < _MAX_DEPTH else []:
                    down(p, depth + 1)
                return
            if o[0] not in every or o[0] in out or o[0] == n:
                return
            out.append(o[0])
            o = owners.get(_current(every[o[0]])[2])

    down(_current(every[n])[2], 0)
    return out


def _stacked_step(client: Any, br: _Branch, target: dict[str, Any], own: set[int],
                  owners: dict[str, tuple[int, str]], all_: bool, now: datetime,
                  sel: Selection) -> None:
    """Drop a change standing on one that needs a new patchset; keep an
    "other" one for --all only."""
    tiered = {n: sel.found[n] for n in sel.tiers}
    for n, c in tiered.items():
        owners[_current(c)[0]] = (n, "NEW")
    merges: dict[int, list[str]] = {}
    ancestors = _ancestors(client, br.project, br.branch, tiered, own, owners, merges)
    sel.every = {**ancestors, **tiered}
    for n in ancestors:
        if n not in sel.tiers:
            tier = classify(ancestors[n], target, br.queued_ids, _NEVER_STALE, now, sel.ranks,
                            sel.batched)[0]
            sel.ancestor_tiers[n] = tier or "other"
    for n in sorted(sel.tiers):
        chain = _stands_on(n, sel.every, owners, merges)
        if n not in sel.forced and sel.tiers[n] not in ("frozen", "batch"):
            reason = next(((a, r) for a in chain
                           if (r := classify(sel.every[a], target, br.queued_ids,
                                             _NEVER_STALE, now, sel.ranks, sel.batched)[1])),
                          None)
            if reason:
                sel.skipped.append({"cn": n, "reason": f"stacked on {reason[0]} ({reason[1]})"})
                continue
        if sel.tiers[n] == "other" and not all_ and n not in sel.forced:
            sel.not_tried.append(n)
        else:
            sel.kept.append(n)
    sel.skipped.sort(key=lambda s: s["cn"])
    sel.needed = {a for n in sel.kept
                  for a in _stands_on(n, sel.every, owners, merges)} | set(sel.kept)


def _select(client: Any, br: _Branch, target: dict[str, Any], focus: _Focus, ar: _Around,
            max_age: int, with_: list[int], all_: bool, now: datetime,
            ranks: Ranks) -> Selection:
    """query -> drop the own stack -> tier -> drop what stands on a
    change that needs a new patchset -> park "other" without --all."""
    own = set(focus.cns) | {p.cn for p in ar.children} | ar.merges
    sel = Selection(ranks=ranks, batched=br.batched)
    _query_step(client, br, focus.paths, own, with_, max_age, sel)
    _tier_step(target, br.queued_ids, max_age, now, sel)
    _stacked_step(client, br, target, own, ar.owners, all_, now, sel)
    return sel


def _try(client: Any, br: _Branch, focus: _Focus, ar: _Around, sel: Selection,
         hunks: bool | set[int]) -> dict[str, Any]:
    get = client.rest.get
    patches = focus.stack + ar.children + [
        Patch(n, _current(sel.every[n])[1], _current(sel.every[n])[0]) for n in sorted(sel.needed)]
    if ar.merge_sides:
        known = {p.cn for p in patches}
        sides = _ancestors(client, br.project, br.branch, {}, known, ar.owners,
                           start=ar.merge_sides)
        patches += [Patch(n, _current(c)[1], _current(c)[0]) for n, c in sorted(sides.items())]
    return check_conflicts(
        br.repo, br.remote, br.branch, patches, ar.owners, lookup=commit_lookup(get),
        next_branch=br.next_branch, change_lookup=change_id_lookup(get, br.project, br.branch),
        focus=set(focus.cns), hunks=hunks, pair_with=set(sel.kept), tips=br.heads,
        batches=br.batches)


def _on_branch(result: dict[str, Any], cn: int) -> dict[str, Any]:
    on_branch = dict(result["results"].get(str(cn)) or {"status": "error"})
    if on_branch["status"] in ("error", "skipped"):
        raise ConflictCheckError(
            f"change {cn} could not be tried: {on_branch.get('reason', 'unknown')}")
    return on_branch


def _older_parents(focus: _Focus, ar: _Around, cn: int, on_branch: dict[str, Any]
                   ) -> tuple[dict[str, Any] | None, dict[int, dict]]:
    """(the target's parent's newer patchset and whether the target
    lands with it, the other stack members on an older patchset). Its
    status comes from the landing on the tip: clean when the target
    landed on its parents' current patchsets, conflict when the engine
    found the parent's new patchset to be the cause, unknown when the
    target does not land for another reason."""
    stack = focus.stack
    old = {p.cn: o for below_p, p in zip(stack, stack[1:])
           if (o := ar.patchsets.older(focus.diff_of[p.commit], below_p.cn))}
    old.update({n: o for n, sha in ar.child_base.items() if (o := ar.patchsets.older(sha))})
    outdated = old.pop(cn, None)
    if outdated is not None:
        outdated = {"cn": outdated.pop("of"), **outdated}
        if on_branch["status"] == "clean":
            outdated["status"] = "clean"
        elif on_branch.get("parent"):
            outdated["status"] = "conflict"
            outdated["files"] = on_branch["parent"]["files"]
        else:
            outdated["status"] = "unknown"
    return outdated, old


def _worktree_commit(repo: Repo, target: dict[str, Any]) -> str:
    """The throwaway commit standing for the checkout's uncommitted
    edits of the change at HEAD."""
    head, commit = repo.commit_worktree()
    cid = repo.messages([head]).get(head, ("", ""))[1]
    if cid != target.get("change_id"):
        raise ConflictRepoError(
            f"HEAD ({head[:12]}) is " + (f"change {cid}" if cid else "no change")
            + f", not {target['_number']}; check out the change to test its edits")
    return commit


def run_conflicts(client: Any, repo_path: str, change: str, commit: str | None, max_age: int,
                  with_: list[int], all_: bool, hunks: bool | set[int], now: datetime,
                  ranks: Ranks = DEFAULT_RANKS, worktree: bool = False,
                  batches: dict[int, str] | None = None) -> dict[str, Any]:
    """Check one change, or a local commit standing in for it, against
    the open changes that touch its files. `worktree`: test the
    checkout's uncommitted edits of the change at HEAD. `hunks`: True for every
    pair's conflict regions, a set of change numbers for those pairs;
    `ranks`: the release hashtags (the command reads them from the
    environment and the options); `batches`: the batch merges, by
    default batch_merges() of the environment."""
    listed = batch_merges(os.environ) if batches is None else batches
    cn, target = _open_target(client, change, listed)
    repo, remote = _clone(repo_path, target["project"], getattr(client, "url", None)
                          or "<gerrit-url>")
    if worktree:
        commit = _worktree_commit(repo, target)
    related, heads, (batches_read, batches_skipped) = _related_and_tips(
        client, repo, remote, cn, target, listed)
    ar = _around(client.rest.get, cn, target, related)
    uploaded = None if commit else _target_stack(client, target, ar.related, ar.owners,
                                                 ar.patchsets, ar.merges)
    br = _branch(repo, remote, target, heads,
                 {p.commit: change_ref(p.cn, p.ps) for p in uploaded[0]} if uploaded else {},
                 batches_read)
    focus = _focus(client, br, target, commit, ar, uploaded)
    sel = _select(client, br, target, focus, ar, max_age, with_, all_, now, ranks)
    result = _try(client, br, focus, ar, sel, hunks)

    on_branch = _on_branch(result, cn)
    outdated, old = _older_parents(focus, ar, cn, on_branch)
    tiers_of_parents = {n: target_tier(d, br.queued_ids, ranks, br.batched)
                        for n, d in focus.parents_detail.items()}
    base = base_info(br.repo, {p.cn: p for p in focus.stack}, focus.cns, result["tip"],
                     tiers_of_parents, result,
                     lambda c: (ar.owners.get(c) or ar.patchsets.of.get(c) or (None,))[0])
    uploaded, ps, _ = _current(target)
    bottom = focus.diff_of.get(focus.stack[0].commit, "")
    on_batch = next(({"cn": b.cn, "batch": b.name} for b in br.batches
                     if bottom in b.revisions), None)
    chk = Checked(target, cn, ps, uploaded, focus.stack, [p.cn for p in ar.children],
                  br.queued_ids, result, on_branch, outdated, old, ar.patchsets.current, base,
                  hunks, focus.parents_detail, listed, batches_skipped, on_batch)
    return report(chk, sel, br.next_branch,
                  getattr(client, "username", None) or os.environ.get("GERRIT_USER"))


def _rerun(args: Any) -> list[str]:
    """The command line of this --human run, minus --hunks/--hunks-for."""
    argv = ["gerrit"]
    if getattr(args, "user", None):
        argv += ["--user", args.user]
    argv.append("conflicts")
    if args.repo != ".":
        argv += ["--repo", args.repo]
    argv.append(args.change)
    if args.commit:
        argv += ["--commit", args.commit]
    if getattr(args, "worktree", False):
        argv.append("--worktree")
    for cn in args.with_ or []:
        argv += ["--with", str(cn)]
    if args.all:
        argv.append("--all")
    if args.max_age != 30:
        argv += ["--max-age", str(args.max_age)]
    for flag, values in (("--blocker-tag", args.blocker_tag),
                         ("--priority-tag", args.priority_tag)):
        for v in values or []:
            argv += [flag, v]
    return [*argv, "--human"]


def cmd_conflicts(args: Any) -> None:
    """Which open changes the given change collides with, and who moves."""
    command = "conflicts"
    pretty = getattr(args, "pretty", False)
    human = getattr(args, "human", False)
    if human:
        clash = [flag for flag, on in (("--pretty", pretty), ("--full", args.full),
                                       ("--envelope", getattr(args, "envelope", False)))
                 if on]
        if clash:
            sys.exit(output_error(ErrorCode.INVALID_INPUT,
                                  f"argument {clash[0]}: not allowed with argument --human",
                                  command, False))
    if args.max_age <= 0:
        if human:
            print("gerrit conflicts: --max-age must be positive", file=sys.stderr)
            sys.exit(exit_code_for(ErrorCode.INVALID_INPUT))
        sys.exit(output_error(ErrorCode.INVALID_INPUT, "--max-age must be positive",
                              command, pretty))
    try:
        result = run_conflicts(
            _client(), args.repo, args.change, args.commit, args.max_age,
            args.with_ or [], args.all,
            True if args.hunks else set(getattr(args, "hunks_for", None) or []),
            datetime.now(timezone.utc).replace(tzinfo=None),
            Ranks.from_env(os.environ, args.blocker_tag, args.priority_tag),
            worktree=getattr(args, "worktree", False))
        if human:
            print(render_human(compact(result), use_color(sys.stdout), _rerun(args)))
        else:
            output_success(result if args.full else compact(result), command, pretty)
    except Exception as e:
        if human:
            print(f"gerrit conflicts: {e}", file=sys.stderr)
            sys.exit(exit_code_for(error_code_for(e)))
        sys.exit(output_error(error_code_for(e), str(e), command, pretty))
