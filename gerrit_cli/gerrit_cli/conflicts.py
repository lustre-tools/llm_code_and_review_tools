"""Trial merges of in-flight changes: a graph's (`gc graph --conflicts
REPO`), or one change against the changes likely to land around it
(`gc conflicts`, which passes `focus`).

A change lands the way Gerrit's cherry-pick submit lands it: its own diff
(parent commit -> commit) picked onto the branch after the in-flight
changes it stands on. Every pick is `git merge-tree --merge-base=<parent>
<onto> <commit>`, the ort merge `git cherry-pick` runs, done in memory.

1. Against the branch tip: each change is picked onto the result of the
   changes below it, so one pass says for every change whether its stack
   applies, where it stops applying (conflict) and what sits above that
   (blocked). A change at the bottom whose parent is not on the branch
   (an abandoned change, a change outside the graph, a stray commit) is
   tried with its own diff alone, so its result says that ("base"). A
   change on an older patchset of the change below it that does not
   apply is also tried with that older patchset in the stack instead:
   its own diff picked where the current one went, then the change.
   When the change lands that way, the cause is the parent's new
   patchset ("parent"); when it fails both ways, or the older patchset
   does not land itself, it is the branch.
   A change on a merge change (a merge commit uploaded so a change can
   be built on two series; it never lands itself) lands the way its
   series do: the in-flight changes under each merge parent are picked
   one series after the other, then the change's own diff (base: the
   merge commit). Merge parents already on the branch drop out. When
   every series lands alone but not after the one before it, the
   series conflict with each other ("merge_conflict"). A merge of three
   or more parents (an octopus test build) is not followed: a change on
   one is tried with its own diff alone.
2. Against <branch>-next (master-next: the patches queued to land, on
   top of the branch tip), when it exists: each change that applies on
   the branch and is not queued itself lands the same way on the
   -next tip, its queued ancestors being there already. When it does
   not apply, the -next commits touching the conflicting files are
   tried in queue order, each as the tip; the first one it fails on is
   the queued patch it collides with ("with").
3. Against each other: for two changes neither of which stands on the
   other, one stack is applied and the other's own part picked on top.
   Only pairs whose own diffs share a file are tried: a conflict on a
   file needs both sides to change it, and the change lower in a stack
   that changes it is the one that collides. A pair is reported only
   for the files no change below it on its side already collides on, so
   a conflict shows once, between the two changes that cause it.

Merge results are written to a private object directory that is deleted
afterwards; the repository only gains the fetched branch and changes.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import quote

from .parallel import parallel_map

_OID_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_CHANGE_ID_RE = re.compile(r"^Change-Id:\s*(I[0-9a-f]{40})\s*$", re.M)
# merge-tree --write-tree with --merge-base
_MIN_GIT = (2, 40)
_TIMED_OUT = -1
_FETCH_BATCH = 50
_LOOKUP_BATCH = 30
# The throwaway commits get fixed ids and need no user.name/email.
_COMMIT_ENV = {
    "GIT_AUTHOR_NAME": "gerrit-cli trial merge",
    "GIT_AUTHOR_EMAIL": "trial-merge@gerrit-cli.invalid",
    "GIT_AUTHOR_DATE": "@0 +0000",
    "GIT_COMMITTER_NAME": "gerrit-cli trial merge",
    "GIT_COMMITTER_EMAIL": "trial-merge@gerrit-cli.invalid",
    "GIT_COMMITTER_DATE": "@0 +0000",
}


# a patch in one shape whatever the user's diff configuration (noprefix,
# interHunkContext, an external diff, textconv)
_PLAIN_DIFF = ("-c", "core.quotePath=false", "-c", "diff.interHunkContext=0",
               "diff-tree", "-r", "-p", "-U0", "--no-renames", "--no-color",
               "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/")


# a merge change never lands; a commit with more parents is an octopus
# test build, whose parents are not followed
MERGE_REASON = "merge: never lands"
OCTOPUS = 3
_WALK_DEPTH = 200
BATCH_ENV = "GERRIT_CONFLICTS_BATCH_MERGES"
# octopus merge changes that build the next batch for <branch>-next:
# change -> name. Changes are tested against them and stack on them.
BATCH_MERGES = {72334: "master-next-next"}


class ConflictCheckError(Exception):
    """The repository can't be used or the branch can't be fetched."""


class ConflictRepoError(ConflictCheckError):
    """The --conflicts argument is not a usable repository."""


@dataclass(frozen=True)
class Patch:
    cn: int
    ps: int
    commit: str
    # the commit its own diff starts from when that is not its parent: a
    # local change whose stack has commits without a change of their own
    base: str = ""


@dataclass(frozen=True)
class _Pick:
    status: str  # "clean" | "empty" | "conflict" | "error"
    commit: str = ""
    files: tuple[str, ...] = ()
    detail: str = ""
    onto: str = ""  # conflicts only: the commit the pick was tried on

    @property
    def ok(self) -> bool:
        return self.status in ("clean", "empty")


def change_ref(cn: int, ps: int) -> str:
    return f"refs/changes/{cn % 100:02d}/{cn}/{ps}"


def changes_by_commit(get: Callable[[str], Any], shas: list[str], batch: int = _LOOKUP_BATCH,
                      options: str = "") -> list[dict[str, Any]]:
    """The changes (all revisions) that have one of `shas` as a patch set.
    `get` is a REST client's get; `options` extra `&o=` parameters."""
    def one(chunk: list[str]) -> list[dict[str, Any]]:
        query = " OR ".join(f"commit:{h}" for h in chunk)
        return get(f"/changes/?q={quote(query, safe=':+ ')}&o=ALL_REVISIONS{options}&n=500") or []

    return [c for page in parallel_map(one, [shas[i:i + batch]
                                              for i in range(0, len(shas), batch)])
            for c in page]


def commit_lookup(get: Callable[[str], Any], batch: int = _LOOKUP_BATCH
                  ) -> Callable[[list[str]], dict[str, tuple[int, str]]]:
    """check_conflicts' `lookup`: (change, status) owning each commit."""
    def lookup(shas: list[str]) -> dict[str, tuple[int, str]]:
        found = {}
        for change in changes_by_commit(get, shas, batch):
            for h in change.get("revisions") or {}:
                if h in shas:
                    found[h] = (change.get("_number", 0), change.get("status", ""))
        return found
    return lookup


def change_id_lookup(get: Callable[[str], Any], project: str, branch: str,
                     batch: int = _LOOKUP_BATCH) -> Callable[[list[str]], dict[str, int]]:
    """check_conflicts' `change_lookup`: Change-Id -> change number."""
    def one(chunk: list[str]) -> list[dict[str, Any]]:
        ids = " OR ".join(f"change:{c}" for c in chunk)
        query = f"({ids}) project:{project} branch:{branch}"
        return get(f"/changes/?q={quote(query, safe=':+ ()')}&n=500") or []

    def change_lookup(change_ids: list[str]) -> dict[str, int]:
        found = {}
        for page in parallel_map(one, [change_ids[i:i + batch]
                                       for i in range(0, len(change_ids), batch)]):
            for change in page:
                found[change.get("change_id", "")] = change.get("_number", 0)
        return found
    return change_lookup


def batch_merges(env: Mapping[str, str]) -> dict[int, str]:
    """BATCH_MERGES, or the `CHANGE=NAME,...` list in BATCH_ENV when it
    is set (empty: none)."""
    raw = env.get(BATCH_ENV)
    if raw is None:
        return dict(BATCH_MERGES)
    out: dict[int, str] = {}
    for item in (x.strip() for x in raw.split(",")):
        if not item:
            continue
        cn, sep, name = (x.strip() for x in item.partition("="))
        if not sep or not cn.isdigit() or not name:
            raise ConflictRepoError(f"{BATCH_ENV}: {item!r} is not CHANGE=NAME")
        out[int(cn)] = name
    return out


@dataclass
class Batch:
    """An open batch merge, as Gerrit has it."""
    cn: int
    ps: int
    name: str
    commit: str
    revisions: frozenset[str]
    # the open changes in it -> the older patchset it has of one, None
    # when it has the current one
    members: dict[int, int | None]
    # the in-flight series under its parents, in landing order: each
    # bottom first, [(change, its commit in the batch)]
    series: list[list[tuple[int, str]]] = field(default_factory=list)


def read_batches(get: Callable[[str], Any], project: str, branch: str,
                 listed: dict[int, str]) -> tuple[list[Batch], list[dict[str, Any]]]:
    """(the listed batch merges open on `branch`, the others with the
    reason). Its members are the in-flight series under its parents,
    found in its related changes (Gerrit walks every parent), down to a
    landed change: a merge in a series stands for the series under its
    own parents, which come first."""
    batches: list[Batch] = []
    skipped: list[dict[str, Any]] = []
    for cn, name in sorted(listed.items()):
        try:
            change = get(f"/changes/{cn}?o=ALL_REVISIONS") or {}
        except Exception:  # not found, or not visible
            change = {}
        where = (change.get("project"), change.get("branch"))
        why = ""
        if not change.get("current_revision"):
            why = "not found"
        elif change.get("status") != "NEW":
            why = (change.get("status") or "?").lower()
        elif where != (project, branch):
            why = f"on {where[0]} {where[1]}"
        if why:
            skipped.append({"cn": cn, "name": name, "reason": why})
            continue
        sha = change["current_revision"]
        try:
            related = (get(f"/changes/{cn}/revisions/current/related") or {}) \
                .get("changes") or []
        except Exception as e:  # its members are unknown
            skipped.append({"cn": cn, "name": name, "reason": f"related changes: {e}"})
            continue
        by_sha = {e["commit"]["commit"]: e for e in related}
        members: dict[int, int | None] = {}
        series: list[list[tuple[int, str]]] = []

        walked: set[str] = set()

        def walk(head: str, depth: int) -> None:
            chain: list[tuple[int, str]] = []
            while (e := by_sha.get(head)) is not None and head not in walked \
                    and depth < _WALK_DEPTH:
                walked.add(head)
                parents = [p.get("commit", "") for p in e["commit"].get("parents") or []]
                if len(parents) > 1:
                    for p in parents:
                        walk(p, depth + 1)
                    break
                n = e.get("_change_number", 0)
                # a landed change (cherry-picked before its parent) is no
                # member, the open ones below it are
                if e.get("status") == "NEW" and n not in members:
                    ps = e.get("_revision_number", 0)
                    members[n] = None if ps == e.get("_current_revision_number") else ps
                    chain.append((n, head))
                head = parents[0] if parents else ""
            if chain:
                series.append(chain[::-1])

        own = by_sha.get(sha)
        for p in (own["commit"].get("parents") or []) if own else []:
            walk(p.get("commit", ""), 0)
        batches.append(Batch(cn, change["revisions"][sha]["_number"], name, sha,
                             frozenset(change.get("revisions") or {}), members, series))
    return batches, skipped


class Repo:
    """A local clone used for fetching and trial merges."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path).expanduser().resolve()
        if not self.path.is_dir():
            raise ConflictRepoError(f"{self.path}: no such directory")
        version = self._run("version").stdout.split()
        nums = tuple(int(x) for x in re.findall(r"\d+", version[2] if len(version) > 2 else "")[:2])
        if nums < _MIN_GIT:
            raise ConflictCheckError(
                f"git {'.'.join(map(str, _MIN_GIT))} or newer is needed "
                f"for merge-tree --merge-base (found {' '.join(version[2:3])})"
            )
        r = self._run("rev-parse", "--path-format=absolute", "--git-path", "objects")
        if r.returncode != 0:
            raise ConflictRepoError(f"{self.path}: not a git repository")
        self.objects = r.stdout.strip()
        self._scratch: str | None = None
        self._trees: dict[str, str] = {}

    def _run(self, *args: str, scratch: bool = False, input: str | bytes | None = None,
             timeout: int = 600, binary: bool = False) -> subprocess.CompletedProcess[Any]:
        env = None
        if scratch:
            env = dict(os.environ, GIT_OBJECT_DIRECTORY=self._scratch or "",
                       GIT_ALTERNATE_OBJECT_DIRECTORIES=self.objects, **_COMMIT_ENV)
        try:
            return subprocess.run(
                ["git", "-C", str(self.path), *args], capture_output=True,
                text=not binary, input=input, timeout=timeout, env=env,
            )
        except subprocess.TimeoutExpired:
            empty: str | bytes = b"" if binary else ""
            return subprocess.CompletedProcess(args, _TIMED_OUT, empty,
                                               f"timed out after {timeout} s")

    def resolve_remote(self, project: str) -> str | None:
        """The remote that fetches Gerrit `project`, "origin" first."""
        r = self._run("remote", "-v")
        pattern = re.compile(r"[/:]" + re.escape(project) + r"(?:\.git)?/?$")
        names = []
        for line in r.stdout.splitlines():
            parts = line.split()
            if len(parts) == 3 and parts[2] == "(fetch)" and pattern.search(parts[1]):
                names.append(parts[0])
        if "origin" in names:
            return "origin"
        return names[0] if names else None

    def branch_tips(self, remote: str, branches: list[str]) -> dict[str, str]:
        """Tip of each branch on the remote; a missing branch is left out."""
        r = self._run("ls-remote", remote, *(f"refs/heads/{b}" for b in branches))
        if r.returncode != 0:
            raise ConflictCheckError(f"git ls-remote {remote} failed: {r.stderr.strip()}")
        tips = {}
        for line in r.stdout.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1].startswith("refs/heads/"):
                tips[parts[1][len("refs/heads/"):]] = parts[0]
        return tips

    def first_parent_range(self, base: str, head: str) -> list[str]:
        r = self._run("rev-list", "--reverse", "--first-parent", f"{base}..{head}")
        return r.stdout.split()

    def messages(self, commits: list[str]) -> dict[str, tuple[str, str]]:
        """(subject, last Change-Id or "") of each commit."""
        if not commits:
            return {}
        r = self._run("log", "--no-walk=unsorted", "--format=%H%x00%s%x00%B%x01", *commits)
        out = {}
        for rec in r.stdout.split("\x01"):
            parts = rec.strip("\n").split("\x00", 2)
            if len(parts) == 3:
                ids = _CHANGE_ID_RE.findall(parts[2])
                out[parts[0]] = (parts[1], ids[-1] if ids else "")
        return out

    def rev_parse(self, rev: str) -> str | None:
        """The commit `rev` names, None when there is none."""
        r = self._run("rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}")
        return (r.stdout.strip() or None) if r.returncode == 0 else None

    def is_ancestor(self, commit: str, of: str) -> bool:
        return self._run("merge-base", "--is-ancestor", commit, of).returncode == 0

    def count(self, range_: str) -> int:
        return int(self._run("rev-list", "--count", range_).stdout.strip() or 0)

    def merge_base(self, a: str, b: str) -> str:
        return self._run("merge-base", a, b).stdout.strip()

    def missing(self, commits: list[str]) -> set[str]:
        r = self._run("cat-file", "--batch-check=%(objectname) %(objecttype)",
                      input="".join(c + "\n" for c in commits))
        out = set()
        for line in r.stdout.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1] == "missing":
                out.add(parts[0])
        return out

    def fetch_refs(self, remote: str, refs: list[str]) -> None:
        """Fetch refs into the object store (no refs, no FETCH_HEAD).

        A batch that fails is retried ref by ref so one deleted ref does
        not lose the rest; after a timeout nothing more is fetched and
        what is missing is reported missing."""
        # an empty --refmap: a named remote's fetch refspec would
        # otherwise move its remote-tracking branches. No auto-maintenance:
        # the fetched commits are referenced by nothing, so a `gc --auto`
        # started here may prune the older ones while another build on the
        # same clone is about to merge them. Packing the clone is left to
        # its owner (README: "Sharing a clone").
        args = ("fetch", "--quiet", "--no-tags", "--no-write-fetch-head",
                "--no-auto-maintenance", "--refmap=", remote)
        for i in range(0, len(refs), _FETCH_BATCH):
            batch = refs[i:i + _FETCH_BATCH]
            rc = self._run(*args, *batch).returncode
            if rc == _TIMED_OUT:
                return
            if rc == 0:
                continue
            for ref in batch:
                if self._run(*args, ref).returncode == _TIMED_OUT:
                    return

    def parents(self, commits: list[str]) -> dict[str, list[str]]:
        if not commits:
            return {}
        r = self._run("rev-list", "--no-walk", "--parents", *commits)
        out = {}
        for line in r.stdout.splitlines():
            parts = line.split()
            if parts:
                out[parts[0]] = parts[1:]
        return out

    def changed_files(self, pairs: dict[str, str]) -> dict[str, set[str]]:
        """Paths each commit changes against the given parent."""
        if not pairs:
            return {}
        r = self._run("diff-tree", "--stdin", "-r", "--name-only", "--no-renames",
                      input="".join(f"{c} {p}\n" for c, p in pairs.items()))
        out: dict[str, set[str]] = {c: set() for c in pairs}
        cur = None
        for line in r.stdout.splitlines():
            if line in out:
                cur = line
            elif line and cur is not None:
                out[cur].add(line)
        return out

    def tree_of(self, commit: str) -> str:
        if commit not in self._trees:
            r = self._run("rev-parse", f"{commit}^{{tree}}", scratch=True)
            self._trees[commit] = r.stdout.strip()
        return self._trees[commit]

    def pick(self, onto: str, commit: str, parent: str) -> _Pick:
        r = self._run("merge-tree", "--write-tree", "--name-only", "--no-messages",
                      f"--merge-base={parent}", onto, commit, scratch=True)
        lines = r.stdout.splitlines()
        # exit 1 is also what an unknown object gets; only a real merge
        # prints the result tree first
        tree = lines[0] if lines and _OID_RE.match(lines[0]) else ""
        if r.returncode == 1 and tree:
            files = tuple(dict.fromkeys(x for x in lines[1:] if x))
            return _Pick("conflict", onto=onto, files=files)
        if r.returncode != 0 or not tree:
            return _Pick("error", detail=r.stderr.strip() or f"exit {r.returncode}")
        if tree == self.tree_of(onto):
            return _Pick("empty", commit=onto)
        c = self._run("commit-tree", tree, "-p", onto, "-m", commit, scratch=True)
        if c.returncode != 0:
            return _Pick("error", detail=c.stderr.strip())
        new = c.stdout.strip()
        self._trees[new] = tree
        return _Pick("clean", commit=new)

    def commit_worktree(self) -> tuple[str, str]:
        """(HEAD, a commit of HEAD's tree with the tracked working-tree
        edits, on HEAD's parent with HEAD's message). Built in a
        temporary index; the user's index, HEAD and branches stay as
        they are, the commit is referenced by nothing."""
        head = self.rev_parse("HEAD")
        if head is None:
            raise ConflictRepoError(f"{self.path}: no commit checked out")
        parents = self.parents([head]).get(head) or []
        if len(parents) != 1:
            raise ConflictRepoError(f"{self.path}: HEAD is a root or merge commit")
        message = self._run("log", "-1", "--format=%B", head).stdout
        tmp = tempfile.mkdtemp(prefix="gc-conflicts-index-")
        env = dict(os.environ, GIT_INDEX_FILE=os.path.join(tmp, "index"), **_COMMIT_ENV)

        def git(*args: str, input: str | None = None) -> str:
            r = subprocess.run(["git", "-C", str(self.path), *args], capture_output=True,
                               text=True, input=input, env=env, timeout=600)
            if r.returncode != 0:
                raise ConflictRepoError(f"git {args[0]} failed: {r.stderr.strip()}")
            return r.stdout.strip()

        try:
            git("read-tree", head)
            git("add", "-u")
            commit = git("commit-tree", git("write-tree"), "-p", parents[0], "-F", "-",
                         input=message)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        return head, commit

    def merge_tree_diff3(self, onto: str, commit: str, parent: str) -> str | None:
        """The tree of the trial merge, conflicted files written with
        diff3 markers (the base section is what classifies a region)."""
        r = self._run("-c", "merge.conflictStyle=diff3", "merge-tree", "--write-tree",
                      "--no-messages", f"--merge-base={parent}", onto, commit, scratch=True)
        lines = r.stdout.splitlines()
        if r.returncode not in (0, 1) or not lines or not _OID_RE.match(lines[0]):
            return None
        return lines[0]

    def blob(self, tree: str, path: str) -> str | None:
        r = self._run("cat-file", "-p", f"{tree}:{path}", scratch=True, binary=True)
        return r.stdout.decode(errors="replace") if r.returncode == 0 else None

    def own_added(self, commit: str, parent: str, paths: list[str]) -> dict[str, set[str]]:
        """The `+` lines of commit's own diff against parent, per path."""
        out: dict[str, set[str]] = {}
        for path in paths:
            r = self._run(*_PLAIN_DIFF, parent, commit, "--", path, scratch=True, binary=True)
            out[path] = set()
            if r.returncode != 0:
                continue
            in_hunk = False
            for ln in r.stdout.decode(errors="replace").splitlines():
                if ln.startswith("diff --git "):
                    in_hunk = False
                elif ln.startswith("@@"):
                    in_hunk = True
                elif in_hunk and ln.startswith("+"):
                    out[path].add(ln[1:])
        return out

    def functions(self, commit: str, parent: str) -> dict[str, set[str]]:
        """The functions commit's own diff against parent edits, per
        path. Plumbing with every option that shapes the patch given, so
        the user's diff configuration (noprefix, interHunkContext, an
        external diff, textconv) does not change what is parsed; a path
        the repository's attributes mark binary has no hunks."""
        from gerrit_cli.conflict_functions import edited_functions, parse_diff

        r = self._run(*_PLAIN_DIFF, parent, commit, binary=True)
        if r.returncode != 0:
            return {}
        hunks = parse_diff(r.stdout.decode(errors="replace"))
        return edited_functions(hunks, self.texts(parent, sorted({h.path for h in hunks})))

    def texts(self, rev: str, paths: list[str]) -> dict[str, str]:
        """The text of each path that exists at rev."""
        if not paths:
            return {}
        r = self._run("cat-file", "--batch", input="".join(f"{rev}:{p}\n" for p in paths)
                      .encode(), binary=True)
        out: dict[str, str] = {}
        data, pos = r.stdout or b"", 0
        for path in paths:
            nl = data.find(b"\n", pos)
            if nl < 0:
                break
            head = data[pos:nl].split()
            pos = nl + 1
            if len(head) != 3 or head[1] != b"blob":
                continue
            size = int(head[2])
            out[path] = data[pos:pos + size].decode(errors="replace")
            pos += size + 1
        return out

    def __enter__(self) -> "Repo":
        self._scratch = tempfile.mkdtemp(prefix="gc-conflicts-")
        return self

    def __exit__(self, *exc: object) -> None:
        if self._scratch:
            shutil.rmtree(self._scratch, ignore_errors=True)
            self._scratch = None
        self._trees.clear()


@dataclass
class _State:
    patches: dict[int, Patch]
    base: dict[int, str] = field(default_factory=dict)       # parent commit
    off_branch: dict[int, dict[str, Any]] = field(default_factory=dict)
    under: dict[int, int] = field(default_factory=dict)      # in-flight change below
    # a change on a merge: the series tops it lands after, in order
    below: dict[int, list[int]] = field(default_factory=dict)
    merge: dict[int, dict[str, Any]] = field(default_factory=dict)  # its on_merge
    merge_of: dict[int, list[str]] = field(default_factory=dict)    # its merge's parents
    results: dict[int, dict[str, Any]] = field(default_factory=dict)
    applied: dict[int, str] = field(default_factory=dict)    # stack on the tip
    onto: dict[int, str] = field(default_factory=dict)       # what it was picked onto
    stack: dict[int, list[int]] = field(default_factory=dict)  # bottom-up, incl. self


def check_conflicts(
    repo: Repo,
    remote: str,
    branch: str,
    patches: list[Patch],
    owners: dict[str, tuple[int, str]],
    *,
    lookup: Callable[[list[str]], dict[str, tuple[int, str]]] | None = None,
    next_branch: str | None = None,
    change_lookup: Callable[[list[str]], dict[str, int]] | None = None,
    log: Callable[[str], None] | None = None,
    workers: int | None = None,
    focus: set[int] | None = None,
    hunks: bool | set[int] = False,
    pair_with: set[int] | None = None,
    tips: dict[str, str] | None = None,
    batches: list[Batch] | None = None,
) -> dict[str, Any]:
    """Trial-merge `patches` against the fetched tip of `branch` and
    against each other.

    With `focus`, the changes in it form the target stack and every other
    patch is a candidate: each candidate is tried against the target in
    both merge orders ("focus_pairs") instead of the graph's pairs;
    `pair_with` limits that to the candidates in it (the other patches
    are there for the stacks they hold up). A target that does not apply
    on the tip is paired with nothing.

    `owners` maps known patch set commits to (change, status): a parent
    owned by one of `patches` is the change a patch stands on. `lookup`
    finds the owners of other parent commits that are not on the branch.
    `next_branch` names the queue to check against when the remote has
    it; `change_lookup` turns the Change-Ids of the queued patches the
    changes collide with into change numbers. `tips` are the branch and
    next_branch tips already read (a missing branch left out); without
    them they are read from the remote. Each of `batches` (read_batches)
    is checked like next_branch ("batches").
    """
    say = log or (lambda _msg: None)
    workers = workers or min(8, os.cpu_count() or 2)
    st = _State({p.cn: p for p in patches})

    with repo:
        heads = dict(tips) if tips is not None else repo.branch_tips(
            remote, [branch] + ([next_branch] if next_branch else []))
        if branch not in heads:
            raise ConflictCheckError(f"{remote} has no branch {branch}")
        tip = heads[branch]
        missing = repo.missing(list(heads.values()) + [p.commit for p in patches])
        refs = [f"refs/heads/{b}" for b, sha in heads.items() if sha in missing]
        refs += [change_ref(p.cn, p.ps) for p in patches if p.commit in missing]
        batches = batches or []
        if batches:
            missing |= repo.missing([b.commit for b in batches])
        refs += [change_ref(b.cn, b.ps) for b in batches if b.commit in missing]
        if refs:
            say(f"fetching {len(refs)} ref(s)")
            repo.fetch_refs(remote, refs)
            missing = repo.missing(sorted(missing))
        if tip in missing:
            raise ConflictCheckError(f"could not fetch {branch} from {remote}")
        next_tip = heads.get(next_branch or "")
        if next_tip in missing:
            say(f"could not fetch {next_branch}")
            next_tip = None
        _link(repo, st, missing, owners)
        _off_branch(repo, st, tip, owners, lookup)
        _stacks(st)
        _check_tip(repo, st, tip, workers)
        pairs, tried, errors = [], 0, 0
        focus_pairs: list[dict[str, Any]] = []
        already: list[int] = []
        if focus:
            focus_pairs, already = _check_focus_pairs(repo, st, focus, workers, hunks,
                                                      pair_with)
        else:
            own = repo.changed_files({st.patches[cn].commit: st.base[cn] for cn in st.applied})
            own_by_cn = {cn: own.get(st.patches[cn].commit, set()) for cn in st.applied}
            pairs, tried, errors = _check_pairs(repo, st, own_by_cn, workers)
        queue = (_check_next(repo, st, branch, tip, next_branch, next_tip, change_lookup, workers)
                 if next_branch and next_tip else None)
        batched = [_check_batch(repo, st, branch, tip, next_tip, b, workers)
                   for b in batches]

    for cn, res in st.results.items():
        if cn in st.under:
            res["under"] = st.under[cn]
        if cn in st.merge:
            res["on_merge"] = st.merge[cn]
            seen: set[int] = set()
            for e in st.merge[cn]["parents"]:
                if e["status"] == "in-flight" and "series" not in e:
                    e["series"] = [z for z in st.stack.get(e["cn"]) or [e["cn"]] if z not in seen]
                    seen.update(e["series"])
        # the bottom, or a change on a merge with a parent off the branch
        off = next((z for z in st.stack.get(cn) or [cn] if z in st.off_branch), None)
        if off is not None:
            res["base"] = st.off_branch[off]
    summary = defaultdict(int)
    for res in st.results.values():
        summary[res["status"]] += 1
    say(", ".join(f"{n} {s}" for s, n in sorted(summary.items()))
        + (f"; {len(focus_pairs)} focus pair(s) tried" if focus else
           f"; {tried} pair(s) tried, {len(pairs)} conflicting"
           + (f", {errors} failed" if errors else "")))
    out: dict[str, Any] = {
        "branch": branch,
        "tip": tip,
        "results": {str(cn): st.results[cn] for cn in sorted(st.results)},
    }
    if focus:
        out["focus_pairs"] = focus_pairs
        out["already_conflicting"] = already
    else:
        out.update({"pairs": pairs, "pairs_tried": tried, "pair_errors": errors})
    if queue is not None:
        counts = defaultdict(int)
        for res in queue.get("results", {}).values():
            counts[res["status"]] += 1
        say(f"{next_branch}: " + (", ".join(f"{n} {s}" for s, n in sorted(counts.items()))
                                   or queue.get("skipped", "nothing to try")))
        out["next"] = queue
    if batched:
        out["batches"] = batched
    return out


def _link(repo: Repo, st: _State, missing: set[str],
          owners: dict[str, tuple[int, str]]) -> None:
    """Parent commit and in-flight change below each patch. A merge
    change is skipped; a change on one is linked by _off_branch."""
    present = [p.commit for p in st.patches.values() if p.commit not in missing]
    parents = repo.parents(present)
    merges: set[int] = set()
    for cn, p in st.patches.items():
        if p.commit in missing:
            st.results[cn] = {"status": "error", "reason": "commit could not be fetched"}
            continue
        ps = [p.base] if p.base else parents.get(p.commit, [])
        if len(ps) != 1:
            st.results[cn] = {"status": "skipped",
                              "reason": MERGE_REASON if ps else "root commit"}
            merges.update([cn] if ps else [])
            continue
        st.base[cn] = ps[0]
    of_base = repo.parents(sorted(set(st.base.values())))
    for cn, base in st.base.items():
        if 2 <= len(of_base.get(base) or []) < OCTOPUS:
            st.merge_of[cn] = of_base[base]
            continue
        below = owners.get(base, (None, ""))[0]
        if below is not None and below != cn and below in st.patches and below not in merges:
            st.under[cn] = below


def _stacks(st: _State) -> None:
    """Each patch's stack, bottom first: the stacks of what it lands
    after, in order, each change once. Changes that stand on each other
    (each on an old patch set of the other) are an error: no order
    lands both."""
    links = {cn: st.below.get(cn) or ([st.under[cn]] if cn in st.under else [])
             for cn in st.patches}
    state: dict[int, int] = {}  # 1 on the path, 2 done
    for root in sorted(st.patches):
        if root in state:
            continue
        path, todo = [root], [iter(links[root])]
        state[root] = 1
        while todo:
            nxt = next(todo[-1], None)
            if nxt is None:
                state[path.pop()] = 2
                todo.pop()
            elif state.get(nxt) == 1:
                for c in path[path.index(nxt):]:
                    links[c] = []
                    st.under.pop(c, None)
                    st.below.pop(c, None)
                    st.results[c] = {"status": "error", "reason": "circular dependency"}
            elif nxt not in state and nxt in links:
                state[nxt] = 1
                path.append(nxt)
                todo.append(iter(links[nxt]))
    for root in sorted(st.patches):
        todo = [root]
        while todo:
            cn = todo[-1]
            if cn in st.stack:
                todo.pop()
                continue
            wait = [b for b in links[cn] if b not in st.stack]
            if wait:
                todo.extend(wait)
                continue
            out: list[int] = []
            for b in links[cn]:
                out += [z for z in st.stack[b] if z not in out]
            st.stack[cn] = out + [cn]
            todo.pop()


def _landed(repo: Repo, tip: str, commits: list[str], owners: dict[str, tuple[int, str]],
            lookup: Callable[[list[str]], dict[str, tuple[int, str]]] | None,
            ask: set[str], names: dict[str, tuple[int, str]],
            ) -> dict[str, tuple[int, str] | None]:
    """The owner of each commit not on the branch (None when no change
    owns it); a commit on the branch, or of a merged change, is left
    out. A merged change's old patchset counts as on the branch:
    cherry-pick submit landed it under another commit. The commits in
    `ask` are looked up whatever `owners` says; `names` gets the owners
    the lookup found."""
    out: dict[str, tuple[int, str] | None] = {}
    unknown = []
    for c in commits:
        owner = owners.get(c)
        if owner is None or c in ask:
            unknown.append(c)
        elif owner[1] != "MERGED":
            out[c] = owner
    unknown = [c for c in unknown if not repo.is_ancestor(c, tip)]
    found: dict[str, tuple[int, str]] = {}
    if unknown and lookup is not None:
        try:
            found = lookup(sorted(unknown))
        except Exception:  # the base stays "unknown"
            found = {}
    names.update(found)
    for c in unknown:
        owner = found.get(c)
        if owner is None or owner[1] != "MERGED":
            out[c] = owner
    return out


def _off_branch(repo: Repo, st: _State, tip: str, owners: dict[str, tuple[int, str]],
                lookup: Callable[[list[str]], dict[str, tuple[int, str]]] | None) -> None:
    """The bottom changes whose parent is not on the branch: what they
    sit on instead. A change on a merge lands after the in-flight
    changes under each of its parents; a parent neither in flight nor
    landed is where it sits instead."""
    bottoms: dict[str, list[int]] = defaultdict(list)
    for cn, parent in st.base.items():
        if cn in st.under or cn in st.results or cn in st.merge_of:
            continue
        owner = owners.get(parent)
        if owner is not None and owner[0] != cn and owner[1] != "MERGED":
            st.off_branch[cn] = {"cn": owner[0], "status": owner[1]}
        elif owner is None or owner[0] == cn:
            bottoms[parent].append(cn)
    for cn in [cn for cn in st.merge_of if repo.is_ancestor(st.base[cn], tip)]:
        del st.merge_of[cn]
    sides = {cn: _merge_sides(repo, st, owners, ps) for cn, ps in st.merge_of.items()}
    rest = {c for ss in sides.values() for c, top in ss if top is None}
    names: dict[str, tuple[int, str]] = {}
    off = _landed(repo, tip, sorted(set(bottoms) | rest), owners, lookup,
                  {p for p in bottoms if p in owners}, names)
    for parent, cns in bottoms.items():
        if parent not in off:
            continue
        owner = off[parent]
        for cn in cns:
            if owner is None:
                st.off_branch[cn] = {"status": "unknown"}
            elif owner[0] == cn:
                st.off_branch[cn] = {"status": "own"}
            else:
                st.off_branch[cn] = {"cn": owner[0], "status": owner[1]}
    for cn, ss in sides.items():
        merge = owners.get(st.base[cn])
        entries, tops = [], []
        for commit, top in ss:
            if top is not None:
                tops.append(top)
                entries.append({"cn": top, "status": "in-flight"})
                continue
            owner = (owners.get(commit) or names.get(commit) or (None, ""))[0]
            if commit not in off:
                entries.append({"cn": owner, "status": "landed"})
                continue
            entries.append({"cn": owner, "status": "off-branch"})
            o = off[commit]
            st.off_branch.setdefault(cn, {"status": "unknown"} if o is None
                                     else {"cn": o[0], "status": o[1]})
        st.merge[cn] = {"cn": merge[0] if merge else None, "parents": entries}
        if tops:
            st.below[cn] = list(dict.fromkeys(tops))
            st.under[cn] = st.below[cn][-1]


def _merge_sides(repo: Repo, st: _State, owners: dict[str, tuple[int, str]],
                 parents: list[str], depth: int = 0) -> list[tuple[str, int | None]]:
    """(parent commit, the in-flight change owning it or None) for each
    parent of a merge; a parent that is a merge itself stands for its
    own parents."""
    out: list[tuple[str, int | None]] = []
    for c in parents:
        owner = (owners.get(c) or (None, ""))[0]
        if owner in st.patches and st.results.get(owner, {}).get("reason") != MERGE_REASON:
            out.append((c, owner))
            continue
        more = repo.parents([c]).get(c) or [] if depth < 10 else []
        if 2 <= len(more) < OCTOPUS:
            out += _merge_sides(repo, st, owners, more, depth + 1)
        else:
            out.append((c, None))
    return out


def _split(stack_of: Callable[[int], list[int] | None], prefix: list[int]) -> int:
    """How much of `prefix` (a stack without its top) is the stack of
    one change, whose landing result can be reused: all of it, bar the
    series a change on a merge adds above the first one."""
    for k in range(len(prefix), 0, -1):
        if stack_of(prefix[k - 1]) == prefix[:k]:
            return k
    return 0


def _blocked_by(results: dict[int, dict[str, Any]], z: int) -> int:
    res = results[z]
    return res.get("by", z) if res["status"] == "blocked" else z


def _check_tip(repo: Repo, st: _State, tip: str, workers: int) -> None:
    levels: dict[int, list[int]] = defaultdict(list)
    for cn in st.patches:
        if cn not in st.results:
            levels[len(st.stack[cn])].append(cn)

    def on_old_parent(cn: int, below: int) -> bool:
        """Does cn land with the older patchset of `below` it sits on in
        place of the current one?"""
        old = st.base[cn]
        old_base = repo.parents([old]).get(old) or []
        if len(old_base) != 1:
            return False
        parent = repo.pick(st.onto[below], old, old_base[0])
        return parent.ok and repo.pick(parent.commit, st.patches[cn].commit, old).ok

    def one(cn: int) -> tuple[int, _Pick | None, bool, int | None, str]:
        """(cn, its pick or None when blocked, the parent's new
        patchset is the cause, the change of a later merge series that
        does not land on the ones before it / the blocker, the commit it
        was picked onto)."""
        prefix = st.stack[cn][:-1]
        k = _split(st.stack.get, prefix)
        for z in prefix[k - 1:k] + prefix[k:]:
            if z not in st.applied:
                return cn, None, False, z, ""
        cur = st.applied[prefix[k - 1]] if k else tip
        for z in prefix[k:]:
            pick = repo.pick(cur, st.patches[z].commit, st.base[z])
            if not pick.ok:
                return cn, pick, False, z, ""
            cur = pick.commit
        below = st.under.get(cn)
        commit, base = st.patches[cn].commit, st.base[cn]
        pick = repo.pick(cur, commit, base)
        by_parent = (pick.status == "conflict" and below is not None and cn not in st.merge
                     and base != st.patches[below].commit and on_old_parent(cn, below))
        return cn, pick, by_parent, None, cur

    with ThreadPoolExecutor(workers) as pool:
        for depth in sorted(levels):
            for cn, pick, by_parent, at, onto in pool.map(one, sorted(levels[depth])):
                if pick is None:
                    st.results[cn] = {"status": "blocked", "by": _blocked_by(st.results, at)}
                elif pick.ok:
                    st.applied[cn] = pick.commit
                    st.onto[cn] = onto
                    st.results[cn] = {"status": "clean"}
                    if pick.status == "empty":
                        st.results[cn]["empty"] = True
                elif pick.status == "conflict":
                    st.results[cn] = {"status": "conflict", "files": list(pick.files)}
                    if by_parent:
                        st.results[cn]["parent"] = {"cn": st.under[cn],
                                                    "files": list(pick.files)}
                    if at is not None:
                        st.results[cn]["merge_conflict"] = {"at": at, "files": list(pick.files)}
                else:
                    st.results[cn] = {"status": "error", "reason": pick.detail[:300]}


def _check_next(repo: Repo, st: _State, branch: str, tip: str, name: str, next_tip: str,
                change_lookup: Callable[[list[str]], dict[str, int]] | None,
                workers: int) -> dict[str, Any]:
    # Landing puts new commits on the branch (not -next's), so until
    # -next is rebuilt on the new tip it holds what already landed.
    if not repo.is_ancestor(tip, next_tip):
        return {"branch": name, "tip": next_tip,
                "skipped": f"{name} is stale, {branch} has moved on since it was built"}
    queue = repo.first_parent_range(tip, next_tip)
    pos = {c: i for i, c in enumerate(queue)}
    info = repo.messages(queue + [st.patches[cn].commit for cn in st.base])
    queued_ids = {info[c][1]: c for c in queue if info.get(c, ("", ""))[1]}
    # change -> its commit in the queue
    queued = {cn: queued_ids[cid] for cn in st.base
              if (cid := info.get(st.patches[cn].commit, ("", ""))[1]) in queued_ids}
    results = _land_on(repo, st, next_tip, {cn: {"status": "queued"} for cn in queued},
                       workers)
    touched = repo.changed_files({c: (queue[i - 1] if i else tip) for i, c in enumerate(queue)})

    def lands_on(i: int, cn: int) -> bool | None:
        """Does cn apply with the queue cut after commit i? The queued
        changes its stack stands on that come later are added first;
        None when one of those or a change below cn fails there, which
        says nothing about cn itself."""
        cur = queue[i]
        for z in st.stack[cn]:
            if z in queued:
                c = queued[z]
                if pos[c] <= i:
                    continue
                pick = repo.pick(cur, c, queue[pos[c] - 1] if pos[c] else tip)
            else:
                pick = repo.pick(cur, st.patches[z].commit, st.base[z])
            if not pick.ok:
                return False if z == cn else None
            cur = pick.commit
        return True

    def culprit(cn: int) -> tuple[int, int | None]:
        files = set(results[cn]["files"])
        for i, c in enumerate(queue):
            if touched.get(c, set()) & files and lands_on(i, cn) is False:
                return cn, i
        return cn, None

    failing = [cn for cn, r in results.items()
               if r["status"] == "conflict" and "merge_conflict" not in r]
    found: dict[int, int] = {}
    with ThreadPoolExecutor(workers) as pool:
        for cn, i in pool.map(culprit, failing):
            if i is not None:
                found[cn] = i
    numbers: dict[str, int] = {}
    ids = sorted({cid for i in found.values() if (cid := info.get(queue[i], ("", ""))[1])})
    if ids and change_lookup is not None:
        try:
            numbers = change_lookup(ids)
        except Exception:  # the patch is still named by subject
            numbers = {}
    for cn, i in found.items():
        subject, cid = info.get(queue[i], ("", ""))
        results[cn]["with"] = {"cn": numbers.get(cid), "subject": subject,
                               "commit": queue[i], "position": i + 1}
    return {"branch": name, "tip": next_tip, "ahead": len(queue),
            "results": {str(cn): results[cn] for cn in sorted(results)}}


def _land_on(repo: Repo, st: _State, onto: str, done: dict[int, dict[str, Any]],
             workers: int) -> dict[int, dict[str, Any]]:
    """`done` and the result of each other change that lands on the
    branch, landed on `onto` with the changes of its stack not in
    `done`, which are there already."""
    results = dict(done)
    todo = [cn for cn in st.applied if cn not in done]
    own = {cn: [z for z in st.stack[cn] if z not in done] for cn in todo}
    applied: dict[int, str] = {}

    def one(cn: int) -> tuple[int, _Pick | None, int | None]:
        prefix = own[cn][:-1]
        k = _split(own.get, prefix)
        for z in prefix[k - 1:k] + prefix[k:]:
            if z not in applied:
                return cn, None, z
        cur = applied[prefix[k - 1]] if k else onto
        for z in prefix[k:]:
            pick = repo.pick(cur, st.patches[z].commit, st.base[z])
            if not pick.ok:
                return cn, pick, z
            cur = pick.commit
        return cn, repo.pick(cur, st.patches[cn].commit, st.base[cn]), None

    levels: dict[int, list[int]] = defaultdict(list)
    for cn in todo:
        levels[len(own[cn])].append(cn)
    with ThreadPoolExecutor(workers) as pool:
        for depth in sorted(levels):
            for cn, pick, at in pool.map(one, sorted(levels[depth])):
                if pick is None:
                    results[cn] = {"status": "blocked", "by": _blocked_by(results, at)}
                elif pick.ok:
                    applied[cn] = pick.commit
                    results[cn] = {"status": "clean"}
                elif pick.status == "conflict":
                    results[cn] = {"status": "conflict", "files": list(pick.files)}
                    if at is not None:
                        results[cn]["merge_conflict"] = {"at": at, "files": list(pick.files)}
                else:
                    results[cn] = {"status": "error", "reason": pick.detail[:300]}
    return results


def _check_batch(repo: Repo, st: _State, branch: str, tip: str, next_tip: str | None,
                 batch: Batch, workers: int) -> dict[str, Any]:
    """Land each change on a batch merge as it would land: on
    <branch>-next (the branch when it has none or it is stale), the
    batch's members not in it picked on top, series by series, then the
    change's stack bar the members. A member that does not apply there
    leaves nothing to check ("does_not_apply"); a change queued in -next
    is there already ("queued"). A change that does not apply names the
    members it conflicts with ("with"): each tried with only the members
    it and the change stand on below it."""
    out: dict[str, Any] = {"name": batch.name, "cn": batch.cn, "ps": batch.ps,
                           "tip": batch.commit}
    if batch.commit in repo.missing([batch.commit]):
        return {**out, "skipped": f"could not fetch {batch.name} ({batch.cn})"}
    onto, queued = tip, set()
    if next_tip and repo.is_ancestor(tip, next_tip):
        onto = next_tip
        queued = {cid for _s, cid in repo.messages(repo.first_parent_range(tip, next_tip))
                  .values() if cid}
        out["onto"] = f"{branch}-next"
    else:
        out["onto"] = branch
    commits = [c for chain in batch.series for _n, c in chain]
    info = repo.messages(commits)
    base = {c: (ps or [""])[0] for c, ps in repo.parents(commits).items()}
    series = [[(n, c) for n, c in chain if info.get(c, ("", ""))[1] not in queued]
              for chain in batch.series]
    series = [chain for chain in series if chain]
    done: dict[int, dict[str, Any]] = {}
    for cn in st.patches:
        if cn in batch.members:
            old = batch.members[cn]
            done[cn] = {"status": "member", **({"member_ps": old} if old else {})}
    if queued:
        ids = repo.messages([st.patches[cn].commit for cn in st.base if cn not in done])
        for cn in st.base:
            if cn not in done and ids.get(st.patches[cn].commit, ("", ""))[1] in queued:
                done[cn] = {"status": "queued"}
    cur = onto
    for n, c in (x for chain in series for x in chain):
        pick = repo.pick(cur, c, base.get(c, ""))
        if not pick.ok:
            out["does_not_apply"] = {"cn": n, "files": list(pick.files)} \
                if pick.status == "conflict" else {"cn": n, "reason": pick.detail[:300]}
            out["results"] = {str(cn): done[cn] for cn in sorted(done)}
            return out
        cur = pick.commit
    out["lands"] = [n for chain in series for n, _c in chain]
    results = _land_on(repo, st, cur, done, workers)
    touched = repo.changed_files({c: base.get(c, "") for chain in series for _n, c in chain})

    def lands_after(prefix: list[tuple[int, str]], cn: int) -> bool | None:
        """Does cn's stack land on `onto` with `prefix` picked first?
        None when the prefix does not."""
        at = onto
        for _n, c in prefix:
            pick = repo.pick(at, c, base.get(c, ""))
            if not pick.ok:
                return None
            at = pick.commit
        for z in st.stack[cn]:
            if z in done:
                continue
            pick = repo.pick(at, st.patches[z].commit, st.base[z])
            if not pick.ok:
                return False
            at = pick.commit
        return True

    order = [x for chain in series for x in chain]
    commit_of = dict(order)
    below_of: dict[str, set[int]] = {}

    def below(c: str) -> set[int]:
        """The picked members whose commit `c` stands on."""
        if c not in below_of:
            below_of[c] = {n for n, d in order if d != c and repo.is_ancestor(d, c)}
        return below_of[c]

    def culprits(cn: int) -> tuple[int, list[dict[str, Any]]]:
        files = set(results[cn]["files"])
        mine: set[int] = set()
        for z in st.stack[cn]:
            if z in commit_of:
                mine |= {z} | below(commit_of[z])
        found = []
        for n, c in order:
            if n in mine or not touched.get(c, set()) & files:
                continue
            need = mine | below(c)
            if lands_after([x for x in order if x[0] in need], cn) and lands_after(
                    [x for x in order if x[0] in need | {n}], cn) is False:
                found.append({"cn": n, "files": sorted(touched[c] & files)})
        return cn, found

    failing = [cn for cn, r in results.items()
               if r["status"] == "conflict" and "merge_conflict" not in r]
    with ThreadPoolExecutor(workers) as pool:
        for cn, found in pool.map(culprits, failing):
            if found:
                results[cn]["with"] = found
    out["results"] = {str(cn): results[cn] for cn in sorted(results)}
    return out


def _check_pairs(repo: Repo, st: _State, own: dict[int, set[str]],
                 workers: int) -> tuple[list[dict[str, Any]], int, int]:
    by_file: dict[str, list[int]] = defaultdict(list)
    for cn in sorted(own):
        for f in own[cn]:
            by_file[f].append(cn)
    stack_set = {cn: set(st.stack[cn]) for cn in own}

    def side_start(x: int, other: int) -> int:
        return next(n for n in st.stack[x] if n not in stack_set[other])

    # Oriented by the first change of each side above their common part,
    # which is the same for every change further up that side: the pair
    # (a, b) and (a's ancestor, b) are tried the same way round.
    todo: dict[int, set[int]] = defaultdict(set)
    for cns in by_file.values():
        for i, x in enumerate(cns):
            for y in cns[i + 1:]:
                if x in stack_set[y] or y in stack_set[x]:
                    continue
                a, b = (x, y) if side_start(x, y) < side_start(y, x) else (y, x)
                todo[a].add(b)

    def run(a: int) -> list[tuple[int, int, _Pick, int]]:
        # memo[(.., z)] = stack(a) and then b's changes above the
        # common part up to z, which on a merge depend on b, not on z
        memo: dict[tuple[int, ...], _Pick] = {}
        out = []
        for b in sorted(todo[a]):
            cur, fail, at, seq = st.applied[a], None, b, ()
            for z in st.stack[b]:
                if z in stack_set[a]:
                    continue
                seq += (z,)
                if seq not in memo:
                    memo[seq] = repo.pick(cur, st.patches[z].commit, st.base[z])
                if not memo[seq].ok:
                    fail, at = memo[seq], z
                    break
                cur = memo[seq].commit
            out.append((a, b, fail or _Pick("clean"), at))
        return out

    tried: dict[tuple[int, int], tuple[_Pick, int]] = {}
    with ThreadPoolExecutor(workers) as pool:
        for chunk in pool.map(run, sorted(todo)):
            for a, b, pick, at in chunk:
                tried[(a, b)] = (pick, at)

    errors = sum(1 for pick, _ in tried.values() if pick.status == "error")
    pairs = []
    for (a, b), (pick, at) in sorted(tried.items()):
        if pick.status != "conflict" or at != b:
            continue
        files = set(pick.files) & own[a]
        for lower in st.stack[a][:-1]:
            if lower in stack_set[b]:
                continue
            prev = tried.get((lower, b))
            if prev and prev[0].status == "conflict" and prev[1] == b:
                files -= set(prev[0].files) & own[lower]
            # on a merge a stack's changes need not all start their
            # side at the same change, so the pair may be the other way
            prev = None if (lower, b) in tried else tried.get((b, lower))
            if prev and prev[0].status == "conflict" and prev[1] == lower:
                files -= set(prev[0].files) & own[lower]
        if files:
            pairs.append({"a": a, "b": b, "files": sorted(files)})
    return pairs, len(tried), errors


def _check_focus_pairs(repo: Repo, st: _State, focus: set[int], workers: int,
                       hunks: bool | set[int] = False, pair_with: set[int] | None = None,
                       ) -> tuple[list[dict[str, Any]], list[int]]:
    """Every candidate (a patch outside `focus`) against the focus stack
    in both landing orders: each side's stack part above the common part
    picked onto the other's stack applied on the tip. Returns (pairs,
    candidates whose own stack does not apply on the tip). A target that
    does not apply on the tip has no pairs: where it collides is only
    known once it lands. A pair whose sides' own diffs edit the same
    function carries same_function. A conflict at a candidate's
    in-flight ancestor names it in via, one at a target's parent in
    own_via. With `hunks`, each pair carries the conflict regions of
    every order that conflicts; a set of candidates limits that to their
    pairs."""
    targets = [cn for cn in focus if cn in st.stack
               and not any(cn in st.stack[o] for o in focus if o != cn)]
    if not targets:
        return [], []
    if len(targets) > 1:
        raise ConflictCheckError(
            "focus is not one stack: tops " + ", ".join(map(str, sorted(targets))))
    target = targets[0]
    tstack = set(st.stack[target])
    candidates = sorted(cn for cn in st.patches if cn not in focus
                        and cn not in tstack and target not in st.stack[cn]
                        and (pair_with is None or cn in pair_with))
    already = [cn for cn in candidates
               if st.results[cn]["status"] in ("conflict", "blocked")]
    if target not in st.applied:
        return [], already
    # candidates on one stack share their lower changes' picks
    memo: dict[tuple[int, ...], _Pick] = {}

    def land(start: str, zs: list[int], cache: dict[tuple[int, ...], _Pick] | None
             ) -> tuple[_Pick, int | None]:
        cur = start
        for i, z in enumerate(zs):
            # keyed by what lies below: on a merge, a series' change
            # lands on another series in one stack and alone in another
            key = tuple(zs[:i + 1])
            pick = cache.get(key) if cache is not None else None
            if pick is None:
                pick = repo.pick(cur, st.patches[z].commit, st.base[z])
                if cache is not None:
                    cache[key] = pick
            if not pick.ok:
                return pick, z
            cur = pick.commit
        return _Pick("clean", commit=cur), None

    def regions(into: dict[str, list], pick: _Pick, onto: str, z: int,
                carried: list[int], order: str) -> None:
        """Regions of `pick` conflicting at change `z`; `carried` are the
        changes `onto` holds on top of the branch tip."""
        if pick.status != "conflict":
            return
        from gerrit_cli.conflict_hunks import conflict_regions

        added: dict[str, set[str]] = {}
        for y in carried:
            for path, lines in repo.own_added(st.patches[y].commit, st.base[y],
                                              list(pick.files)).items():
                added.setdefault(path, set()).update(lines)
        found = conflict_regions(repo, onto, st.patches[z].commit, st.base[z],
                                 list(pick.files), added)
        for path, regs in found.items():
            into.setdefault(path, []).extend(dict(r, order=order) for r in regs)

    def silent(c: int, merged: _Pick) -> list[dict]:
        if merged.status != "clean":
            return []
        commits = {st.patches[z].commit: st.base[z] for z in st.stack[target] + st.stack[c]}
        own = repo.changed_files(commits)
        both = set().union(*(own.get(st.patches[z].commit, set()) for z in st.stack[target])) \
            & set().union(*(own.get(st.patches[z].commit, set()) for z in st.stack[c]))
        if not both:
            return []
        from gerrit_cli.conflict_hunks import silent_collisions

        texts = {path: (repo.blob(st.applied[target], path) or "",
                        repo.blob(st.applied[c], path) or "",
                        repo.blob(merged.commit, path) or "")
                 for path in sorted(both)}
        return silent_collisions(texts)

    edited: dict[int, dict[str, set[str]]] = {}

    def functions(zs: list[int]) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        for z in zs:
            if z not in edited:
                edited[z] = repo.functions(st.patches[z].commit, st.base[z])
            for path, names in edited[z].items():
                out.setdefault(path, set()).update(names)
        return out

    def one(c: int) -> dict[str, Any]:
        cset = set(st.stack[c])
        tz = [z for z in st.stack[c] if z not in tstack]
        cz = [z for z in st.stack[target] if z not in cset]
        t_first, at = land(st.applied[target], tz, memo)
        c_first, cat = land(st.applied[c], cz, None)
        via = at if t_first.status == "conflict" else None
        own_via = cat if c_first.status == "conflict" else None
        pair: dict[str, Any] = {
            "target": target, "other": c,
            "landing": {"target_first": t_first.status, "candidate_first": c_first.status,
                        "files": sorted(set(t_first.files) | set(c_first.files))},
            "via": via if via != c else None,
            "own_via": own_via if own_via != target else None,
        }
        pair["silent"] = silent(c, t_first)
        from gerrit_cli.conflict_functions import shared_functions

        if same := shared_functions(functions(cz), functions(tz)):
            pair["same_function"] = same
        if hunks is True or (isinstance(hunks, set) and c in hunks):
            landing: dict[str, list] = {}
            if at is not None:
                regions(landing, t_first, t_first.onto, at,
                        st.stack[target] + tz[:tz.index(at)], "target_first")
            if cat is not None:
                regions(landing, c_first, c_first.onto, cat,
                        st.stack[c] + cz[:cz.index(cat)], "candidate_first")
            pair["hunks"] = {"landing": landing}
            textless = {p for p, regs in landing.items() if not regs}
            if textless:
                pair["hunks"]["notes"] = {p: "no text regions" for p in sorted(textless)}
        return pair

    todo = [c for c in candidates if c in st.applied]
    with ThreadPoolExecutor(workers) as pool:
        return list(pool.map(one, todo)), already


def _merge_entry(on_merge: dict[str, Any]) -> dict[str, Any]:
    return {"cn": on_merge["cn"], "merge": True, "parents": on_merge["parents"]}


def base_info(repo: Repo, patches: dict[int, Patch], focus_stack: list[int],
              tip: str, tiers: dict[int, str], result: dict | None = None,
              owner_of: Callable[[str], int | None] | None = None) -> dict:
    """Whether the target stack sits on the branch and what a rebase
    would move. The target is the top of focus_stack. On a merge (its
    on_merge in `result`), every series' base and every merge parent
    outside the stack counts; `owner_of` names a commit's change."""
    res = (result or {}).get("results", {})
    below: list[dict[str, Any]] = []
    merges = False
    for cn in focus_stack:
        if m := res.get(str(cn), {}).get("on_merge"):
            below.append({**_merge_entry(m), "parents": [p["cn"] for p in m["parents"]]})
            merges = True
        if cn != focus_stack[-1]:
            below.append({"cn": cn, "tier": tiers.get(cn, "other")})
    if merges:
        roots = _roots(repo, patches, focus_stack, tip, owner_of or (lambda _c: None))
    else:
        bottom = patches[focus_stack[0]]
        parents = [bottom.base] if bottom.base else repo.parents([bottom.commit]).get(bottom.commit)
        roots = parents[:1] if parents else []
    on_branch = bool(roots) and all(repo.is_ancestor(r, tip) for r in roots)
    behind = 0
    for r in roots:
        mb = repo.merge_base(r, tip)
        behind = max(behind, repo.count(f"{mb}..{tip}") if mb else 0)
    moves = any(p.get("tier") in ("frozen", "batch", "lands-first") for p in below)
    return {"on_branch": on_branch, "behind": behind, "parents": below,
            "rebase": "would move ready/queued parents" if moves else "possible"}


def _roots(repo: Repo, patches: dict[int, Patch], focus_stack: list[int], tip: str,
           owner_of: Callable[[str], int | None]) -> list[str]:
    """The commits outside the stack its changes and merges stand on."""
    members, roots = set(focus_stack), []
    for cn in focus_stack:
        p = patches[cn]
        todo = [p.base] if p.base else list(repo.parents([p.commit]).get(p.commit) or [])
        while todo:
            c = todo.pop(0)
            if owner_of(c) in members or c in roots:
                continue
            more = repo.parents([c]).get(c) or []
            if 2 <= len(more) < OCTOPUS and not repo.is_ancestor(c, tip):
                todo += more
                continue
            roots.append(c)
    return roots


def own_stack(result: dict, focus_stack: list[int], children: list[int],
              old: dict[int, dict] | None = None) -> dict:
    """How the target's own parents and children fare against the branch.
    `old`: change -> the older patchset of the change below it that it
    sits on ({"of", "ps", "current"}). A merge the stack stands on is
    listed before the change on it ({"cn", "merge": true, "parents"})."""
    res = result["results"]
    old = old or {}

    def entry(cn: int) -> dict:
        r = res.get(str(cn), {})
        e: dict[str, Any] = {"cn": cn, "status": r.get("status", "skipped")}
        if r.get("files"):
            e["files"] = r["files"]
        if r.get("parent"):
            e["parent"] = r["parent"]
        if r.get("merge_conflict"):
            e["merge_conflict"] = r["merge_conflict"]
        if cn in old:
            e["on_old_patchset"] = old[cn]
        return e

    parents = []
    for cn in focus_stack:
        if m := res.get(str(cn), {}).get("on_merge"):
            parents.append(_merge_entry(m))
        if cn != focus_stack[-1]:
            parents.append(entry(cn))
    return {"parents": parents, "children": [entry(cn) for cn in children]}
