"""Tests for `gerrit upload`, against local bare repositories.

Nothing here talks to a real Gerrit.  Most tests push to a bare
repository through a file:// GERRIT_PUSH_URL, with the REST lookups
answered by FakeGerrit.  The end-to-end test runs the real CLI against
a local HTTP server that fronts `git http-backend` with Basic auth, so
the askpass path, a password containing '/' and --user are exercised
the way a run uses them.
"""

import base64
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote

import pytest

from gerrit_cli.errors import ErrorCode, ExitCode
from gerrit_cli.upload import (
    ASKPASS_PASS_VAR,
    MAX_COMMITS,
    PUSH_URL_VAR,
    REDACTED,
    UploadError,
    _transport_error,
    push_url,
    upload,
)

PROJECT = "fs/lustre-release"
OPERATOR = ("Patrick Farrell", "patrick@thelustrecollective.com")
BOT = ("patrick bot", "patrick-bot@mulberrytree.us")
OWNER = ("Patch Owner", "owner@example.com")
BOT_USER = "Patrickbot"
BOT_PASS = "bot/pass+w=rd"


def change_id(name: str) -> str:
    return "I" + hashlib.sha1(name.encode()).hexdigest()


CID_A = change_id("a")
CID_B = change_id("b")
CID_NEW = change_id("new")


def git(repo, *args, env=None, input=None) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, env=env, input=input,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def commit(
    repo, subject, cid=None, committer=OPERATOR, author=OWNER,
    filename=None, extra_trailer=None, signoff=None,
):
    path = Path(repo) / (filename or re.sub(r"\W+", "_", subject))
    path.write_text(subject + "\n")
    git(repo, "add", path.name)
    signer = signoff or author
    message = f"{subject}\n\nBody of {subject}.\n\nSigned-off-by: {signer[0]} <{signer[1]}>\n"
    if extra_trailer:
        message += extra_trailer + "\n"
    if cid:
        message += f"Change-Id: {cid}\n"
    env = dict(os.environ)
    env.update({
        "GIT_AUTHOR_NAME": author[0],
        "GIT_AUTHOR_EMAIL": author[1],
        "GIT_AUTHOR_DATE": "@1700000000 +0200",
        "GIT_COMMITTER_NAME": committer[0],
        "GIT_COMMITTER_EMAIL": committer[1],
    })
    git(repo, "commit", "-q", "--cleanup=verbatim", "-F", "-",
        env=env, input=message)
    return git(repo, "rev-parse", "HEAD")


class FakeGerrit:
    """The REST calls upload makes, answered from a dict and a bare repo.

    A ref pushed under refs/for/ is absorbed the way Gerrit would: a new
    patchset of the open change with that Change-Id on that branch, or a
    new change.
    """

    def __init__(self, url, bare, username=BOT_USER, password=BOT_PASS):
        self.url = url
        self.bare = bare
        self.username = username
        self.password = password
        self.account = {
            "_account_id": 1000, "name": BOT[0], "email": BOT[1],
            "username": BOT_USER,
        }
        self.emails = [{"email": BOT[1], "preferred": True}]
        self.changes: dict[int, dict] = {}
        self.absorbed: set[str] = set()
        self.queries: list[str] = []
        self.calls: list[tuple] = []
        self.edits: dict[int, dict] = {}
        self.fail_publish = False
        self.fail_rebase = False

    @property
    def authenticated(self):
        return bool(self.username and self.password)

    def add_change(self, number, cid, branch="master", status="NEW",
                   revisions=None, subject=None, project=PROJECT):
        revisions = revisions or {"a" * 40: 1}
        self.changes[number] = {
            "_number": number, "project": project, "branch": branch,
            "change_id": cid, "status": status,
            "subject": subject or f"change {number}",
            "revisions": {sha: {"_number": n} for sha, n in revisions.items()},
            "current_revision": max(revisions, key=revisions.get),
        }

    def _absorb(self):
        refs = git(self.bare, "for-each-ref", "refs/for/",
                   "--format=%(objectname) %(refname)")
        for line in refs.splitlines():
            tip, ref = line.split(" ", 1)
            branch = ref[len("refs/for/"):].split("%")[0]
            shas = git(self.bare, "rev-list", "--reverse", tip,
                       "--not", "--branches").split()
            for sha in shas:
                if sha in self.absorbed:
                    continue
                self.absorbed.add(sha)
                if any(sha in c["revisions"] for c in self.changes.values()):
                    continue
                self._absorb_one(sha, branch)

    def _absorb_one(self, sha, branch):
        cid = git(self.bare, "log", "-1",
                  "--format=%(trailers:key=Change-Id,valueonly)", sha)
        for change in self.changes.values():
            if change["change_id"] == cid and change["branch"] == branch:
                ps = max(r["_number"] for r in change["revisions"].values())
                change["revisions"][sha] = {"_number": ps + 1}
                change["current_revision"] = sha
                return
        number = max(self.changes, default=90000) + 1
        self.add_change(number, cid, branch=branch, revisions={sha: 1})

    def _summary(self, change, with_revisions):
        out = {k: v for k, v in change.items()
               if k not in ("revisions", "current_revision")}
        if with_revisions:
            out["revisions"] = copy.deepcopy(change["revisions"])
            out["current_revision"] = change["current_revision"]
        return out

    def search_changes(self, query, limit=25, start=0, options=None):
        self._absorb()
        self.queries.append(query)
        with_revisions = "ALL_REVISIONS" in (options or [])
        shas = re.findall(r"commit:([0-9a-f]+)", query)
        if shas:
            return [
                self._summary(c, with_revisions)
                for c in self.changes.values()
                if set(shas) & set(c["revisions"])
            ]
        terms = dict(t.split(":", 1) for t in query.split())
        found = [
            c for c in self.changes.values()
            if c["change_id"].startswith(terms["change"])
            and terms.get("project", c["project"]) == c["project"]
            and terms.get("branch", c["branch"]) == c["branch"]
        ]
        return [self._summary(c, with_revisions) for c in found][:limit]

    def get_change(self, number, options=None):
        self._absorb()
        if number not in self.changes:
            raise RuntimeError(f"404 Not Found: change {number}")
        return self._summary(self.changes[number], True)

    def get_self_account(self):
        return dict(self.account)

    def get_branch_revision(self, project, branch):
        found = subprocess.run(
            ["git", "-C", str(self.bare), "rev-parse", "--verify", "-q",
             f"refs/heads/{branch}^{{commit}}"],
            capture_output=True, text=True)
        return found.stdout.strip() or None

    def get_self_emails(self):
        return copy.deepcopy(self.emails)

    # Change edits and rebases, as Gerrit makes them: a new patchset
    # under refs/changes/, with no reviewer added.

    def _recommit(self, number, parent=None, author=None, message=None):
        change = self.changes[number]
        sha = change["current_revision"]
        name, email, date, tree, parents, body = git(
            self.bare, "log", "-1", "--format=%an%x00%ae%x00%ad%x00%T%x00%P%x00%B",
            "--date=raw", sha,
        ).split("\x00")
        if author:
            name, email = author
        env = dict(os.environ, GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email,
                   GIT_AUTHOR_DATE=date, GIT_COMMITTER_NAME=BOT[0],
                   GIT_COMMITTER_EMAIL=BOT[1])
        new = git(self.bare, "commit-tree", tree, "-p", parent or parents,
                  env=env, input=message if message is not None else body + "\n")
        ps = max(r["_number"] for r in change["revisions"].values()) + 1
        change["revisions"][new] = {"_number": ps}
        change["current_revision"] = new
        git(self.bare, "update-ref",
            f"refs/changes/{number % 100:02d}/{number}/{ps}", new)
        self.absorbed.add(new)

    def rebase_change_onto(self, number, base):
        self._absorb()
        self.calls.append(("rebase", number, base))
        if self.fail_rebase:
            raise RuntimeError("403 Client Error: Forbidden for url: "
                               f"/a/changes/{number}/rebase")
        self._recommit(number, parent=base)

    def set_edit_author(self, number, name, email):
        self.calls.append(("identity", number, name, email))
        self.edits.setdefault(number, {})["author"] = (name, email)

    def set_edit_message(self, number, message):
        self.calls.append(("message", number))
        self.edits.setdefault(number, {})["message"] = message

    def publish_edit(self, number, notify="NONE"):
        self.calls.append(("publish", number, notify))
        if self.fail_publish:
            raise RuntimeError("409 Conflict: edit not based on current patchset")
        self._absorb()
        edit = self.edits.pop(number)
        self._recommit(number, author=edit.get("author"),
                       message=edit.get("message"))


@pytest.fixture(autouse=True)
def isolated_git(tmp_path, monkeypatch):
    """Keep the host's git config and identity out of every test."""
    config = tmp_path / "gitconfig"
    config.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for var in (
        "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL", "GIT_AUTHOR_DATE", "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL", "GIT_COMMITTER_DATE", PUSH_URL_VAR,
    ):
        monkeypatch.delenv(var, raising=False)
    return config


def make_remote(root: Path) -> tuple[Path, Path]:
    """A bare repo at root/fs/lustre-release with master, and a clone."""
    bare = root / "remotes" / PROJECT
    bare.parent.mkdir(parents=True)
    git(root, "init", "-q", "--bare", "-b", "master", str(bare))
    seed = root / "seed"
    git(root, "init", "-q", "-b", "master", str(seed))
    commit(seed, "base", committer=("Upstream", "upstream@example.com"))
    git(seed, "push", "-q", str(bare), "master")
    work = root / "work"
    git(root, "clone", "-q", str(bare), str(work))
    return bare, work


@pytest.fixture
def gerrit(tmp_path, monkeypatch):
    bare, work = make_remote(tmp_path)
    monkeypatch.setenv(PUSH_URL_VAR, f"file://{tmp_path / 'remotes'}")
    fake = FakeGerrit("https://review.example.com", bare)
    fake.add_change(51164, CID_A, revisions={"a" * 40: 1, "b" * 40: 2},
                    subject="LU-1 llite: the change")
    return fake, bare, work


def pushed_refs(bare) -> dict[str, str]:
    out = git(bare, "for-each-ref", "refs/for/",
              "--format=%(refname) %(objectname)")
    return dict(line.split(" ") for line in out.splitlines())


# ---------------------------------------------------------------------------
# Resolution and the Change-Id guard
# ---------------------------------------------------------------------------

def test_uploads_the_next_patchset_of_the_named_change(gerrit):
    fake, bare, work = gerrit
    head = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    data = upload(fake, repo=str(work), change="51164")

    assert data["pushed"] is True
    assert data["sha"] == head
    assert data["change_number"] == 51164
    assert data["patchset"] == 3
    assert data["new_change"] is False
    assert data["url"] == (
        "https://review.example.com/c/fs/lustre-release/+/51164"
    )
    assert data["committer_amended"] == []
    assert data["account"] == BOT_USER
    assert pushed_refs(bare) == {"refs/for/master": head}


def _bot_rebased(fake, parent):
    """Change 51164's current patchset, as Patch Watcher's rebase left it."""
    change = fake.changes[51164]
    change["revisions"][change["current_revision"]].update(
        uploader={"_account_id": 7, "name": "patrick bot", "username": "Patrickbot"},
        commit={"parents": [{"commit": parent}]},
    )


def test_warns_when_the_push_would_undo_a_bot_rebase(gerrit):
    fake, bare, work = gerrit
    fake.username = "pfarrell2"
    fake.account.update(username="pfarrell2", name=OPERATOR[0], email=OPERATOR[1])
    fake.emails = [{"email": OPERATOR[1], "preferred": True}]
    _bot_rebased(fake, "c" * 40)
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=OPERATOR, signoff=OPERATOR)

    data = upload(fake, repo=str(work), change="51164", dry_run=True)

    [warning] = data["warnings"]
    assert "uploaded by patrick bot onto cccccccccccc" in warning
    assert "gerrit checkout" in warning


def test_no_warning_on_the_bots_own_parent_or_its_own_upload(gerrit):
    fake, bare, work = gerrit
    base = git(work, "rev-parse", "HEAD")
    _bot_rebased(fake, base)
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)
    assert upload(fake, repo=str(work), change="51164", dry_run=True)["warnings"] == []
    # The bot itself re-uploading onto another base is not warned either.
    _bot_rebased(fake, "c" * 40)
    assert upload(fake, repo=str(work), change="51164", dry_run=True)["warnings"] == []


def test_the_change_can_be_named_by_url_or_change_id(gerrit):
    fake, bare, work = gerrit
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    by_url = upload(
        fake, repo=str(work), dry_run=True,
        change="https://review.example.com/c/fs/lustre-release/+/51164",
    )
    by_cid = upload(fake, repo=str(work), change=CID_A, dry_run=True)

    assert by_url["change_number"] == by_cid["change_number"] == 51164


def test_refuses_a_head_carrying_another_changes_change_id(gerrit):
    """The guard for runs whose HEAD picked up a stray Change-Id."""
    fake, bare, work = gerrit
    fake.add_change(60000, CID_B, subject="LU-2 osc: someone else's")
    head = commit(work, "LU-1 llite: fix", cid=CID_B, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164")

    e = err.value
    assert e.code == ErrorCode.CHANGE_ID_MISMATCH
    assert CID_A in e.message and CID_B in e.message
    assert "60000" in e.message
    assert "Nothing was pushed" in e.message
    assert e.details["head_change_id"] == CID_B
    assert pushed_refs(bare) == {}
    assert git(work, "rev-parse", "HEAD") == head


def test_refuses_a_head_without_a_change_id_when_a_change_is_named(gerrit):
    fake, bare, work = gerrit
    commit(work, "LU-1 llite: fix", committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164")

    assert err.value.code == ErrorCode.CHANGE_ID_MISMATCH
    assert "no Change-Id" in err.value.message
    assert pushed_refs(bare) == {}


def test_without_change_head_change_id_finds_the_change(gerrit):
    fake, bare, work = gerrit
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    data = upload(fake, repo=str(work))

    assert data["change_number"] == 51164
    assert data["patchset"] == 3


def test_without_change_head_needs_a_change_id(gerrit):
    fake, bare, work = gerrit
    commit(work, "LU-1 llite: fix", committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work))

    assert err.value.code == ErrorCode.NO_CHANGE_ID


def test_an_unknown_change_id_needs_project_and_branch(gerrit):
    fake, bare, work = gerrit
    commit(work, "LU-3 mdt: new work", cid=CID_NEW, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), branch="master")

    assert err.value.code == ErrorCode.CHANGE_NOT_FOUND
    assert "--project and --branch" in err.value.message
    assert pushed_refs(bare) == {}


def test_uploads_a_new_change_with_project_and_branch(gerrit):
    fake, bare, work = gerrit
    head = commit(work, "LU-3 mdt: new work", cid=CID_NEW, committer=BOT)

    data = upload(fake, repo=str(work), project=PROJECT, branch="master")

    assert data["new_change"] is True
    assert data["change_number"] > 51164
    assert data["commits"][-1]["action"] == "create"
    assert data["patchset"] == 1
    assert data["sha"] == head
    assert pushed_refs(bare) == {"refs/for/master": head}


def test_several_open_changes_with_one_change_id_are_ambiguous(gerrit):
    fake, bare, work = gerrit
    fake.add_change(51165, CID_A, branch="b2_15")
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work))
    assert err.value.code == ErrorCode.AMBIGUOUS_CHANGE
    assert "51164" in err.value.message and "51165" in err.value.message

    data = upload(fake, repo=str(work), branch="master", dry_run=True)
    assert data["change_number"] == 51164


def test_branch_that_contradicts_the_named_change_is_refused(gerrit):
    fake, bare, work = gerrit
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164", branch="b2_15")

    assert err.value.exit_code == ExitCode.INVALID_INPUT
    assert "name no change" in err.value.message


@pytest.mark.parametrize("status", ["MERGED", "ABANDONED"])
def test_a_closed_change_is_refused(gerrit, status):
    fake, bare, work = gerrit
    fake.changes[51164]["status"] = status
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164")

    assert err.value.code == ErrorCode.CHANGE_CLOSED
    assert status in err.value.message


def test_head_that_is_already_a_patchset_is_not_reuploaded(gerrit):
    """Otherwise the committer amend would mint a duplicate patchset."""
    fake, bare, work = gerrit
    head = commit(work, "LU-1 llite: fix", cid=CID_A)
    fake.changes[51164]["revisions"][head] = {"_number": 3}

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164")

    assert err.value.code == ErrorCode.NO_NEW_CHANGES
    assert git(work, "rev-parse", "HEAD") == head


def test_two_change_id_trailers_are_refused(gerrit):
    fake, bare, work = gerrit
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT,
           extra_trailer=f"Change-Id: {CID_B}")

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164")

    assert err.value.code == ErrorCode.MULTIPLE_CHANGE_IDS


# ---------------------------------------------------------------------------
# Committer
# ---------------------------------------------------------------------------

def commit_fields(repo, rev="HEAD"):
    fmt = "%an%x00%ae%x00%ad%x00%cn%x00%ce%x00%T%x00%P%x00%B"
    out = git(repo, "log", "-1", "--date=raw", f"--format={fmt}", rev)
    keys = ["an", "ae", "ad", "cn", "ce", "tree", "parents", "body"]
    return dict(zip(keys, out.split("\x00")))


def test_amends_an_unregistered_committer_on_head_only(gerrit):
    fake, bare, work = gerrit
    old = commit(work, "LU-1 llite: fix", cid=CID_A, committer=OPERATOR)
    before = commit_fields(work)
    (Path(work) / "staged").write_text("not part of the upload\n")
    git(work, "add", "staged")

    data = upload(fake, repo=str(work), change="51164")

    new = git(work, "rev-parse", "HEAD")
    after = commit_fields(work)
    assert new != old
    assert data["sha"] == new
    assert data["committer_amended"] == [{
        "old_sha": old,
        "new_sha": new,
        "subject": "LU-1 llite: fix",
        "from": f"{OPERATOR[0]} <{OPERATOR[1]}>",
        "to": f"{BOT[0]} <{BOT[1]}>",
    }]
    assert (after["cn"], after["ce"]) == BOT
    for key in ("an", "ae", "ad", "tree", "parents", "body"):
        assert after[key] == before[key], key
    # The staged file stayed staged, out of the commit.
    assert "staged" not in git(work, "show", "--name-only", "--format=", "HEAD")
    assert git(work, "diff", "--cached", "--name-only") == "staged"
    assert data["warnings"]
    assert pushed_refs(bare) == {"refs/for/master": new}
    assert git(work, "reflog", "-1", "--format=%gs").startswith(
        "gerrit upload: committer"
    )


def test_no_amend_refuses_instead(gerrit):
    fake, bare, work = gerrit
    old = commit(work, "LU-1 llite: fix", cid=CID_A, committer=OPERATOR)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164", amend=False)

    assert err.value.code == ErrorCode.COMMITTER_NOT_REGISTERED
    assert OPERATOR[1] in err.value.message
    assert git(work, "rev-parse", "HEAD") == old
    assert pushed_refs(bare) == {}


def test_foreign_signoff_refused_before_anything_is_rewritten(gerrit):
    fake, bare, work = gerrit
    old = commit(work, "LU-1 llite: fix", cid=CID_A, committer=OPERATOR,
                 signoff=("Someone Else", "else@example.com"))

    for dry_run in (True, False):
        with pytest.raises(UploadError) as err:
            upload(fake, repo=str(work), change="51164", dry_run=dry_run)

        assert err.value.code == ErrorCode.NO_SIGNOFF
        assert "else@example.com" in err.value.message
        assert git(work, "rev-parse", "HEAD") == old
        assert pushed_refs(bare) == {}


# A commit made where an amend was meant (`git commit -F msg` without
# --amend) is refused for whatever else is wrong with it; the refusal says
# HEAD holds an extra commit.

FOREIGN = ("Someone Else", "else@example.com")


@pytest.mark.parametrize("dry_run", [True, False])
def test_a_commit_on_an_earlier_patchset_of_its_change_is_refused(
    gerrit, dry_run
):
    fake, bare, work = gerrit
    patchset = commit(work, "LU-1 llite: the change", cid=CID_A,
                      committer=BOT)
    fake.add_change(51164, CID_A, revisions={patchset: 2})
    head = commit(work, "LU-1 llite: the change v2", cid=CID_A,
                  committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164", expect_patchset=2,
               dry_run=dry_run)

    e = err.value
    assert e.code == ErrorCode.DUPLICATE_CHANGE_ID
    assert e.exit_code == ExitCode.GENERAL_ERROR
    assert (f"Change-Id {CID_A} is on 2 commits: {patchset[:12]} "
            "'LU-1 llite: the change' (patchset 2 of change 51164), "
            f"{head[:12]} 'LU-1 llite: the change v2'") in e.message
    assert "same Change-Id in multiple changes" in e.message
    assert (f"`git reset --soft HEAD~1 && git commit --amend -C "
            f"{head[:12]}`") in e.message
    assert e.details["duplicates"] == [{"change_id": CID_A, "commits": [
        {"sha": patchset, "subject": "LU-1 llite: the change",
         "patchset": 2, "on_gerrit": True},
        {"sha": head, "subject": "LU-1 llite: the change v2",
         "patchset": None, "on_gerrit": False},
    ]}]
    assert pushed_refs(bare) == {}


def test_the_suggested_squash_makes_the_upload_go_through(gerrit):
    fake, bare, work = gerrit
    patchset = commit(work, "LU-1 llite: the change", cid=CID_A,
                      committer=BOT)
    fake.add_change(51164, CID_A, revisions={patchset: 2})
    commit(work, "LU-1 llite: the change v2", cid=CID_A, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164")
    command = re.search(r"`(git reset[^`]*)`", err.value.message).group(1)
    env = dict(os.environ, GIT_COMMITTER_NAME=BOT[0],
               GIT_COMMITTER_EMAIL=BOT[1])
    subprocess.run(command, shell=True, cwd=work, check=True, env=env)

    data = upload(fake, repo=str(work), change="51164")

    assert data["pushed"] is True
    assert data["patchset"] == 3
    assert git(work, "rev-parse", "HEAD~1") == git(work, "rev-parse",
                                                   "origin/master")
    assert git(work, "log", "-1", "--format=%s") == (
        "LU-1 llite: the change v2"
    )


def test_a_series_with_a_change_id_twice_is_refused(gerrit):
    fake, bare, work = gerrit
    first = commit(work, "LU-1 llite: the change", cid=CID_A, committer=BOT)
    commit(work, "LU-2 osc: other", cid=CID_B, committer=BOT)
    again = commit(work, "LU-1 llite: fixup", cid=CID_A, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), series=True)

    e = err.value
    assert e.code == ErrorCode.DUPLICATE_CHANGE_ID
    assert first[:12] in e.message and again[:12] in e.message
    assert "(patchset" not in e.message
    assert "`git rebase -i " in e.message
    assert pushed_refs(bare) == {}


def test_a_series_commit_opening_a_new_change_hints_at_amend(gerrit):
    fake, bare, work = gerrit
    patchset = commit(work, "LU-1 llite: the change", cid=CID_A,
                      committer=BOT)
    fake.add_change(51164, CID_A, revisions={patchset: 2})
    head = commit(work, "LU-1 llite: the change v2", cid=CID_NEW,
                  committer=BOT, signoff=FOREIGN)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164", series=True,
               dry_run=True)

    e = err.value
    assert e.code == ErrorCode.NO_SIGNOFF
    assert (f"{head[:12]} 'LU-1 llite: the change v2' would open a new "
            "change") in e.message
    assert "`git commit --amend`" in e.message


def test_a_head_with_a_new_change_id_above_the_change_hints_at_amend(gerrit):
    fake, bare, work = gerrit
    patchset = commit(work, "LU-1 llite: the change", cid=CID_A,
                      committer=BOT)
    fake.add_change(51164, CID_A, revisions={patchset: 2})
    commit(work, "LU-1 llite: the change v2", cid=CID_NEW, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164")

    e = err.value
    assert e.code == ErrorCode.CHANGE_ID_MISMATCH
    assert "HEAD~1" in e.message
    assert "HEAD has 1 commit(s) over it" in e.message
    assert "`git commit --amend`" in e.message


def test_a_head_without_a_change_id_names_the_commit_below(gerrit):
    fake, bare, work = gerrit
    patchset = commit(work, "LU-1 llite: the change", cid=CID_A,
                      committer=BOT)
    commit(work, "LU-1 llite: the change v2", committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work))

    e = err.value
    assert e.code == ErrorCode.NO_CHANGE_ID
    assert f"HEAD sits on {patchset[:12]}" in e.message
    assert "change 51164" in e.message
    assert "`git commit --amend`" in e.message


def test_a_new_change_on_a_merged_one_gets_no_amend_hint(gerrit):
    fake, bare, work = gerrit
    fake.add_change(60000, CID_B, status="MERGED")
    commit(work, "LU-2 osc: landed", cid=CID_B, committer=BOT)
    commit(work, "LU-3 mdt: new work", cid=CID_NEW, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work))

    assert err.value.code == ErrorCode.CHANGE_NOT_FOUND
    assert "--amend" not in err.value.message


def test_a_change_on_top_of_another_gets_no_amend_hint(gerrit):
    fake, bare, work = gerrit
    parent = commit(work, "LU-2 osc: parent", cid=CID_B, committer=BOT)
    fake.add_change(60000, CID_B, revisions={parent: 4})
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT,
           signoff=FOREIGN)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164", dry_run=True)

    assert err.value.code == ErrorCode.NO_SIGNOFF
    assert "--amend" not in err.value.message
    assert "hint" not in err.value.details


def test_a_parent_gerrit_already_has_is_not_checked(gerrit):
    """A series parent already uploaded is not validated again."""
    fake, bare, work = gerrit
    parent = commit(work, "LU-2 osc: parent", cid=CID_B, committer=OPERATOR)
    fake.add_change(60000, CID_B, revisions={parent: 4})
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=OPERATOR)

    data = upload(fake, repo=str(work), change="51164")

    assert data["pushed"] is True
    assert [a["new_sha"] for a in data["committer_amended"]] == [data["sha"]]
    assert [c["action"] for c in data["commits"]] == ["none", "update"]
    assert git(work, "rev-parse", "HEAD~1") == parent


def test_a_commit_below_one_gerrit_has_is_on_gerrit_too(gerrit):
    """An ancestor search cannot find (a private change) is still Gerrit's."""
    fake, bare, work = gerrit
    commit(work, "LU-3 lod: hidden", cid=change_id("c"), committer=OPERATOR)
    parent = commit(work, "LU-2 osc: parent", cid=CID_B, committer=OPERATOR)
    fake.add_change(60000, CID_B, revisions={parent: 4})
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=OPERATOR)

    data = upload(fake, repo=str(work), change="51164")

    assert data["pushed"] is True
    assert [c["action"] for c in data["commits"]] == ["none", "none", "update"]


# ---------------------------------------------------------------------------
# More than one commit, and --series
# ---------------------------------------------------------------------------

def test_more_than_one_new_commit_is_refused_and_names_series(gerrit):
    fake, bare, work = gerrit
    parent = commit(work, "LU-2 osc: parent", cid=CID_B, committer=BOT)
    head = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164")

    e = err.value
    assert e.code == ErrorCode.MULTIPLE_COMMITS
    assert "--series" in e.message
    assert "2 commits ahead" in e.message
    for sha, subject, cid in (
        (parent, "LU-2 osc: parent", CID_B),
        (head, "LU-1 llite: fix", CID_A),
    ):
        assert sha[:12] in e.message
        assert subject in e.message
        assert cid in e.message
    assert [c["sha"] for c in e.details["commits"]] == [parent, head]
    assert pushed_refs(bare) == {}


def _on_master_next(work, bare, count):
    """Push `count` commits to the server's master-next; HEAD on top."""
    for i in range(count):
        commit(work, f"LU-{100 + i} misc: landed on master-next",
               committer=("Upstream", "upstream@example.com"))
    git(work, "push", "-q", str(bare), "HEAD:refs/heads/master-next")


def test_head_on_master_next_is_refused_without_base(gerrit):
    fake, bare, work = gerrit
    _on_master_next(work, bare, MAX_COMMITS + 1)
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164")

    assert err.value.code == ErrorCode.TOO_MANY_COMMITS
    assert "--base" in err.value.message
    assert pushed_refs(bare) == {}


def test_max_commits_raises_the_limit(gerrit):
    fake, bare, work = gerrit
    _on_master_next(work, bare, MAX_COMMITS + 1)
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164",
               max_commits=MAX_COMMITS + 1)
    assert err.value.code == ErrorCode.TOO_MANY_COMMITS
    assert "--max-commits" in err.value.message

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164",
               max_commits=MAX_COMMITS + 2)
    assert err.value.code != ErrorCode.TOO_MANY_COMMITS


def test_base_counts_from_another_server_branch(gerrit):
    fake, bare, work = gerrit
    _on_master_next(work, bare, MAX_COMMITS + 1)
    head = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    data = upload(fake, repo=str(work), change="51164", base="master-next")

    assert data["pushed"] is True
    assert (data["branch"], data["base"]) == ("master", "master-next")
    assert [c["sha"] for c in data["commits"]] == [head]
    assert (data["change_number"], data["patchset"]) == (51164, 3)
    assert pushed_refs(bare) == {"refs/for/master": head}


def test_an_unknown_base_is_not_found(gerrit):
    fake, bare, work = gerrit
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164", base="no-such")

    assert err.value.code == ErrorCode.NOT_FOUND
    assert "no-such" in err.value.message
    assert pushed_refs(bare) == {}


def test_named_change_below_head_points_at_series(gerrit):
    fake, bare, work = gerrit
    fake.add_change(60000, CID_B, subject="LU-2 osc: parent")
    commit(work, "LU-2 osc: parent", cid=CID_B, committer=BOT)
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="60000")

    assert err.value.code == ErrorCode.CHANGE_ID_MISMATCH
    assert "HEAD~1" in err.value.message
    assert "--series" in err.value.message


def test_series_uploads_each_commit_to_its_own_change(gerrit):
    fake, bare, work = gerrit
    parent = commit(work, "LU-2 osc: parent", cid=CID_B, committer=BOT)
    head = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    data = upload(fake, repo=str(work), series=True)

    assert data["pushed"] is True and data["series"] is True
    assert data["committer_amended"] == []
    assert pushed_refs(bare) == {"refs/for/master": head}
    first, second = data["commits"]
    assert (first["sha"], first["action"], first["patchset"]) == (
        parent, "create", 1
    )
    assert first["change_number"] == fake.search_changes(
        f"change:{CID_B}")[0]["_number"]
    assert (second["sha"], second["action"], second["change_number"],
            second["patchset"]) == (head, "update", 51164, 3)
    assert (data["change_number"], data["patchset"]) == (51164, 3)


def test_series_named_change_may_be_below_head(gerrit):
    fake, bare, work = gerrit
    fake.add_change(60000, CID_B, subject="LU-2 osc: parent")
    parent = commit(work, "LU-2 osc: parent", cid=CID_B, committer=BOT)
    head = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    data = upload(fake, repo=str(work), change="60000", series=True)

    assert pushed_refs(bare) == {"refs/for/master": head}
    assert [(c["sha"], c["change_number"], c["patchset"])
            for c in data["commits"]] == [
        (parent, 60000, 2), (head, 51164, 3),
    ]


def test_series_refuses_a_named_change_that_is_not_in_it(gerrit):
    fake, bare, work = gerrit
    fake.add_change(60000, CID_B, subject="LU-2 osc: elsewhere")
    commit(work, "LU-3 mdt: parent", cid=CID_NEW, committer=BOT)
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="60000", series=True)

    assert err.value.code == ErrorCode.CHANGE_ID_MISMATCH
    assert CID_B in err.value.message
    assert CID_NEW in err.value.message and CID_A in err.value.message
    assert pushed_refs(bare) == {}


def test_series_refuses_a_commit_without_a_change_id(gerrit):
    fake, bare, work = gerrit
    parent = commit(work, "LU-2 osc: no trailer", committer=BOT)
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), series=True)

    assert err.value.code == ErrorCode.NO_CHANGE_ID
    assert parent[:12] in err.value.message
    assert "LU-2 osc: no trailer" in err.value.message
    assert pushed_refs(bare) == {}


def test_series_rewrites_the_chain_above_a_foreign_committer(gerrit):
    fake, bare, work = gerrit
    base = git(work, "rev-parse", "HEAD")
    parent = commit(work, "LU-2 osc: parent", cid=CID_B, committer=OPERATOR)
    head = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)
    before = {sha: commit_fields(work, sha) for sha in (parent, head)}

    data = upload(fake, repo=str(work), series=True)

    new_head = git(work, "rev-parse", "HEAD")
    new_parent = git(work, "rev-parse", "HEAD~1")
    assert [(a["old_sha"], a["new_sha"]) for a in data["committer_amended"]] == [
        (parent, new_parent), (head, new_head),
    ]
    assert commit_fields(work, new_parent)["parents"] == base
    assert commit_fields(work, new_head)["parents"] == new_parent
    for old, new in ((parent, new_parent), (head, new_head)):
        after = commit_fields(work, new)
        assert (after["cn"], after["ce"]) == BOT
        for key in ("an", "ae", "ad", "tree", "body"):
            assert after[key] == before[old][key], key
    assert [c["old_sha"] for c in data["commits"]] == [parent, head]
    assert pushed_refs(bare) == {"refs/for/master": new_head}


def test_series_dry_run_says_what_each_commit_would_do(gerrit):
    fake, bare, work = gerrit
    known = commit(work, "LU-4 lov: already up", cid=change_id("known"),
                   committer=OPERATOR)
    fake.add_change(70000, change_id("known"), revisions={known: 1})
    commit(work, "LU-3 mdt: new", cid=CID_NEW, committer=OPERATOR)
    head = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    data = upload(fake, repo=str(work), series=True, dry_run=True)

    assert [(c["action"], c.get("change_number")) for c in data["commits"]] == [
        ("none", None), ("create", None), ("update", 51164),
    ]
    assert [a["subject"] for a in data["committer_amended"]] == [
        "LU-3 mdt: new", "LU-1 llite: fix",
    ]
    assert git(work, "rev-parse", "HEAD") == head
    assert pushed_refs(bare) == {}


def test_series_refuses_a_commit_whose_change_is_merged(gerrit):
    fake, bare, work = gerrit
    fake.add_change(60000, CID_B, status="MERGED")
    commit(work, "LU-2 osc: parent", cid=CID_B, committer=BOT)
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), series=True)

    assert err.value.code == ErrorCode.CHANGE_CLOSED
    assert "LU-2 osc: parent" in err.value.message


# ---------------------------------------------------------------------------
# Dry run, push options, failures
# ---------------------------------------------------------------------------

def test_dry_run_checks_everything_and_changes_nothing(gerrit):
    fake, bare, work = gerrit
    head = commit(work, "LU-1 llite: fix", cid=CID_A, committer=OPERATOR)

    data = upload(fake, repo=str(work), change="51164", dry_run=True)

    assert data["dry_run"] is True and data["pushed"] is False
    assert data["current_patchset"] == 2
    assert data["committer_amended"][0]["new_sha"] is None
    assert data["push"]["command"].startswith(
        "git -c credential.helper= push --porcelain file://"
    )
    assert data["push"]["command"].endswith(
        "'<HEAD after committer amend>:refs/for/master'"
    )
    assert data["push"]["env"][ASKPASS_PASS_VAR] == REDACTED
    assert BOT_PASS not in json.dumps(data)
    assert git(work, "rev-parse", "HEAD") == head
    assert pushed_refs(bare) == {}


def test_dry_run_prints_the_sha_it_would_push(gerrit):
    fake, bare, work = gerrit
    head = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    data = upload(fake, repo=str(work), change="51164", dry_run=True,
                  topic="lu-1-fix")

    assert data["push"]["command"].endswith(
        f"{head}:refs/for/master%topic=lu-1-fix"
    )


def test_topic_is_sent_as_a_push_option(gerrit):
    fake, bare, work = gerrit
    head = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    data = upload(fake, repo=str(work), change="51164", topic="lu-1-fix")

    assert data["ref"] == "refs/for/master%topic=lu-1-fix"
    assert pushed_refs(bare) == {"refs/for/master%topic=lu-1-fix": head}


def test_a_topic_that_cannot_be_a_push_option_is_refused(gerrit):
    fake, bare, work = gerrit
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164", topic="a,b")

    assert err.value.exit_code == ExitCode.INVALID_INPUT


PRIVATE_OPTIONS = "private,r=devops@whamcloud.com,r=maloo@whamcloud.com"


def test_a_new_change_is_public_by_default(gerrit):
    fake, bare, work = gerrit
    head = commit(work, "LU-3 mdt: new work", cid=CID_NEW, committer=BOT)

    data = upload(fake, repo=str(work), project=PROJECT, branch="master")

    assert data["private"] is False and data["reviewers_added"] == []
    assert pushed_refs(bare) == {"refs/for/master": head}


def test_private_names_jenkins_and_maloo_in_the_push(gerrit):
    """70236: a private change Jenkins and Maloo were added to only
    after its first patchset was never built; they have to see the
    patchset created."""
    fake, bare, work = gerrit
    head = commit(work, "LU-3 mdt: new work", cid=CID_NEW, committer=BOT)

    data = upload(fake, repo=str(work), project=PROJECT, branch="master",
                  private=True, topic="t1")

    assert data["ref"] == f"refs/for/master%topic=t1,{PRIVATE_OPTIONS}"
    assert pushed_refs(bare) == {data["ref"]: head}
    assert data["private"] is True
    assert data["reviewers_added"] == ["devops@whamcloud.com",
                                       "maloo@whamcloud.com"]


def test_a_private_change_is_not_updated_without_a_choice(gerrit):
    fake, bare, work = gerrit
    fake.changes[51164]["is_private"] = True
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164")

    assert err.value.code == ErrorCode.PRIVATE_CHANGE
    assert err.value.exit_code == ExitCode.INVALID_INPUT
    assert "--private" in err.value.message and "--public" in err.value.message
    assert err.value.details["private_changes"] == [51164]
    assert pushed_refs(bare) == {}


def test_a_private_change_kept_private(gerrit):
    fake, bare, work = gerrit
    fake.changes[51164]["is_private"] = True
    head = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    data = upload(fake, repo=str(work), change="51164", private=True)

    assert pushed_refs(bare) == {f"refs/for/master%{PRIVATE_OPTIONS}": head}
    assert data["commits"][-1]["is_private"] is True


def test_public_makes_a_private_change_public(gerrit):
    fake, bare, work = gerrit
    fake.changes[51164]["is_private"] = True
    head = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    data = upload(fake, repo=str(work), change="51164", private=False)

    assert pushed_refs(bare) == {"refs/for/master%remove-private": head}
    assert data["private"] is False


def test_public_on_a_public_change_adds_nothing(gerrit):
    fake, bare, work = gerrit
    head = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    upload(fake, repo=str(work), change="51164", private=False)

    assert pushed_refs(bare) == {"refs/for/master": head}


def test_private_without_ci_reviewers(gerrit):
    fake, bare, work = gerrit
    head = commit(work, "LU-3 mdt: new work", cid=CID_NEW, committer=BOT)

    data = upload(fake, repo=str(work), project=PROJECT, branch="master",
                  private=True, ci_reviewers=False)

    assert pushed_refs(bare) == {"refs/for/master%private": head}
    assert data["private"] is True and data["reviewers_added"] == []


@pytest.mark.parametrize("private", [None, False])
def test_no_ci_reviewers_needs_private(gerrit, private):
    fake, bare, work = gerrit
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164", private=private,
               ci_reviewers=False)

    assert err.value.exit_code == ExitCode.INVALID_INPUT
    assert pushed_refs(bare) == {}


def test_dry_run_shows_the_private_push(gerrit):
    fake, bare, work = gerrit
    head = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    data = upload(fake, repo=str(work), change="51164", dry_run=True,
                  private=True)

    assert data["push"]["command"].endswith(
        f"{head}:refs/for/master%{PRIVATE_OPTIONS}")
    assert pushed_refs(bare) == {}


def test_private_and_public_are_exclusive_on_the_command_line():
    from gerrit_cli.cli import build_parser
    parser = build_parser()
    assert parser.parse_args(["upload", "--private"]).private is True
    assert parser.parse_args(["upload", "--public"]).private is False
    assert parser.parse_args(["upload"]).private is None
    with pytest.raises(SystemExit):
        parser.parse_args(["upload", "--private", "--public"])


def test_wip_marks_a_new_change_work_in_progress(gerrit):
    fake, bare, work = gerrit
    head = commit(work, "LU-3 mdt: new work", cid=CID_NEW, committer=BOT)

    data = upload(fake, repo=str(work), project=PROJECT, branch="master",
                  wip=True, topic="t1")

    assert data["ref"] == "refs/for/master%topic=t1,wip"
    assert pushed_refs(bare) == {data["ref"]: head}
    assert data["wip"] is True


def test_a_new_change_is_ready_by_default(gerrit):
    fake, bare, work = gerrit
    commit(work, "LU-3 mdt: new work", cid=CID_NEW, committer=BOT)

    data = upload(fake, repo=str(work), project=PROJECT, branch="master")

    assert data["wip"] is False


def test_a_wip_change_stays_wip_without_a_choice(gerrit):
    """Gerrit keeps a change's WIP state on a plain push."""
    fake, bare, work = gerrit
    fake.changes[51164]["work_in_progress"] = True
    head = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    data = upload(fake, repo=str(work), change="51164")

    assert pushed_refs(bare) == {"refs/for/master": head}
    assert data["wip"] is True
    assert data["commits"][-1]["is_wip"] is True


def test_ready_marks_a_wip_change_ready(gerrit):
    fake, bare, work = gerrit
    fake.changes[51164]["work_in_progress"] = True
    head = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    data = upload(fake, repo=str(work), change="51164", wip=False)

    assert pushed_refs(bare) == {"refs/for/master%ready": head}
    assert data["wip"] is False


def test_ready_on_a_ready_change_adds_nothing(gerrit):
    fake, bare, work = gerrit
    head = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    upload(fake, repo=str(work), change="51164", wip=False)

    assert pushed_refs(bare) == {"refs/for/master": head}


def test_wip_and_private_together(gerrit):
    fake, bare, work = gerrit
    head = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    data = upload(fake, repo=str(work), change="51164", dry_run=True,
                  private=True, wip=True)

    assert data["push"]["command"].endswith(
        f"{head}:refs/for/master%{PRIVATE_OPTIONS},wip")
    assert data["wip"] is True and data["private"] is True
    assert pushed_refs(bare) == {}


def test_wip_and_ready_are_exclusive_on_the_command_line():
    from gerrit_cli.cli import build_parser
    parser = build_parser()
    assert parser.parse_args(["upload", "--wip"]).wip is True
    assert parser.parse_args(["upload", "--ready"]).wip is False
    assert parser.parse_args(["upload"]).wip is None
    with pytest.raises(SystemExit):
        parser.parse_args(["upload", "--wip", "--ready"])


def test_a_rejected_push_carries_gerrits_message(gerrit):
    fake, bare, work = gerrit
    hook = Path(bare) / "hooks" / "pre-receive"
    hook.write_text(
        "#!/bin/sh\n"
        "echo 'ERROR: commit 1234567: missing subsystem in subject' >&2\n"
        "exit 1\n"
    )
    hook.chmod(0o755)
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164")

    e = err.value
    assert e.code == ErrorCode.PUSH_REJECTED
    assert "missing subsystem in subject" in e.message
    assert e.details["rejection"].startswith("[remote rejected]")
    assert any("missing subsystem" in m for m in e.details["remote_messages"])


def test_a_same_change_id_rejection_explains_the_usual_cause(gerrit):
    fake, bare, work = gerrit
    hook = Path(bare) / "hooks" / "pre-receive"
    hook.write_text(
        "#!/bin/sh\n"
        "echo 'error: same Change-Id in multiple changes.' >&2\n"
        "exit 1\n"
    )
    hook.chmod(0o755)
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164")

    e = err.value
    assert e.code == ErrorCode.PUSH_REJECTED
    assert "earlier patchset of the same change" in e.details["hint"]
    assert e.message.endswith(e.details["hint"])


def test_other_rejections_carry_no_change_id_hint(gerrit):
    fake, bare, work = gerrit
    hook = Path(bare) / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho 'error: no' >&2\nexit 1\n")
    hook.chmod(0o755)
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164")

    assert "hint" not in err.value.details


def test_a_url_rewrite_that_would_bypass_https_is_refused(
    gerrit, isolated_git
):
    fake, bare, work = gerrit
    isolated_git.write_text(
        '[url "ssh://pfarrell2@review.example.com:29418/"]\n'
        "\tpushInsteadOf = file://\n"
    )
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164", dry_run=True)

    assert err.value.code == ErrorCode.CONFIG_ERROR
    assert "pushinsteadof" in err.value.message.lower()


def test_needs_credentials(gerrit):
    fake, bare, work = gerrit
    fake.password = None
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164")

    assert err.value.exit_code == ExitCode.AUTH_ERROR


def test_push_url_names_the_account_and_never_a_password(monkeypatch):
    monkeypatch.delenv(PUSH_URL_VAR, raising=False)
    assert push_url("https://review.whamcloud.com", PROJECT, "Patrickbot") == (
        "https://Patrickbot@review.whamcloud.com/a/fs/lustre-release"
    )
    monkeypatch.setenv(PUSH_URL_VAR, "https://u:pw@example.com/a")
    with pytest.raises(UploadError):
        push_url("https://review.whamcloud.com", PROJECT, "u")


def test_git_auth_failures_are_reported_as_auth_errors():
    error = _transport_error(
        "fatal: Authentication failed for 'https://x/a/p/'", "https://x",
        "Patrickbot",
    )
    assert error.code == ErrorCode.AUTH_FAILED
    assert error.exit_code == ExitCode.AUTH_ERROR


# ---------------------------------------------------------------------------
# End to end: the CLI, over HTTP, with Basic auth
# ---------------------------------------------------------------------------

class _Handler(BaseHTTPRequestHandler):
    """Gerrit's /a/ REST endpoints plus git smart HTTP via http-backend."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def _send(self, status, body=b"", headers=()):
        self.send_response(status)
        for key, value in headers:
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self):
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        user, _, password = base64.b64decode(header[6:]).decode().partition(":")
        self.server.users_seen.append(user)
        return (user, password) == (BOT_USER, BOT_PASS)

    def _handle(self):
        path, _, query = self.path.partition("?")
        if not path.startswith("/a/"):
            return self._send(404)
        if not self._authorized():
            return self._send(
                401, headers=[("WWW-Authenticate", 'Basic realm="Gerrit"')]
            )
        path = path[len("/a"):]
        if re.search(r"/(info/refs|git-upload-pack|git-receive-pack)$", path):
            return self._git(path, query)
        self._rest(path, query)

    def _rest(self, path, query):
        fake = self.server.fake
        params = parse_qs(query)
        try:
            if path == "/accounts/self":
                body = fake.get_self_account()
            elif path == "/accounts/self/emails":
                body = fake.get_self_emails()
            elif path == "/changes/":
                body = fake.search_changes(
                    params["q"][0], options=params.get("o", [])
                )
            elif re.fullmatch(r"/changes/\d+", path):
                body = fake.get_change(int(path.rsplit("/", 1)[1]))
            elif m := re.fullmatch(r"/projects/([^/]+)/branches/([^/]+)", path):
                revision = fake.get_branch_revision(
                    unquote(m.group(1)), unquote(m.group(2)))
                if revision is None:
                    return self._send(404)
                body = {"ref": f"refs/heads/{unquote(m.group(2))}",
                        "revision": revision}
            else:
                return self._send(404)
        except RuntimeError:
            return self._send(404)
        payload = b")]}'\n" + json.dumps(body).encode()
        self._send(200, payload, [("Content-Type", "application/json")])

    def _git(self, path, query):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        env = {
            "PATH": os.environ["PATH"],
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_PROJECT_ROOT": str(self.server.root),
            "GIT_HTTP_EXPORT_ALL": "1",
            "PATH_INFO": path,
            "QUERY_STRING": query,
            "REQUEST_METHOD": self.command,
            "CONTENT_TYPE": self.headers.get("Content-Type", ""),
            "CONTENT_LENGTH": str(len(body)),
            "REMOTE_USER": BOT_USER,
            "REMOTE_ADDR": "127.0.0.1",
            "GIT_PROTOCOL": self.headers.get("Git-Protocol", ""),
            "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding", ""),
        }
        out = subprocess.run(
            ["git", "http-backend"], input=body, env=env, capture_output=True,
        ).stdout
        head, _, payload = out.partition(b"\r\n\r\n")
        status, headers = 200, []
        for line in head.decode().split("\r\n"):
            key, _, value = line.partition(":")
            if key.lower() == "status":
                status = int(value.split()[0])
            elif key:
                headers.append((key, value.strip()))
        self._send(status, payload, headers)


@pytest.fixture
def http_gerrit(tmp_path):
    bare, work = make_remote(tmp_path)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    fake = FakeGerrit(url, bare)
    fake.add_change(51164, CID_A, revisions={"a" * 40: 1})
    server.fake = fake
    server.root = tmp_path / "remotes"
    server.users_seen = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, url, bare, work
    server.shutdown()
    server.server_close()


_RUN_CLI = (
    "import sys\n"
    "sys.argv = ['gerrit'] + sys.argv[1:]\n"
    "from gerrit_cli.cli import main\n"
    "main()\n"
)


def run_cli(tmp_path, url, argv, isolated_git):
    """Run the gerrit CLI as a run would, with a logging git on PATH."""
    env_file = tmp_path / "gerrit.env"
    env_file.write_text(
        f"GERRIT_URL={url}\n"
        "GERRIT_USER=pfarrell2\n"
        "GERRIT_PASS=operator-pass\n"
        "\n[patrickbot]\n"
        f"GERRIT_USER={BOT_USER}\n"
        f"GERRIT_PASS={BOT_PASS}\n"
    )
    # The operator's stored login, which must not be what the push uses.
    isolated_git.write_text(
        "[credential]\n"
        "\thelper = \"!f() { echo username=pfarrell2; "
        "echo password=operator-pass; }; f\"\n"
    )
    bindir = tmp_path / "bin"
    bindir.mkdir()
    argv_log = tmp_path / "git-argv.log"
    (bindir / "git").write_text(
        "#!/bin/sh\n"
        f"printf '%s ' \"$@\" >> '{argv_log}'\n"
        f"printf '\\n' >> '{argv_log}'\n"
        f"exec '{shutil.which('git')}' \"$@\"\n"
    )
    (bindir / "git").chmod(0o755)

    import gerrit_cli

    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith("GERRIT_")
    }
    env.update({
        "GERRIT_CLI_ENV_FILE": str(env_file),
        "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
        "PYTHONPATH": str(Path(gerrit_cli.__file__).parent.parent),
    })
    result = subprocess.run(
        [sys.executable, "-c", _RUN_CLI, *argv],
        capture_output=True, text=True, env=env, timeout=120,
    )
    return result, argv_log.read_text() if argv_log.exists() else ""


def test_cli_uploads_as_the_selected_account_over_http(
    http_gerrit, tmp_path, isolated_git
):
    server, url, bare, work = http_gerrit
    hook = Path(bare) / "hooks" / "pre-receive"
    hook.write_text(
        "#!/bin/sh\n"
        "echo 'SUCCESS' >&2\n"
        f"echo '  {url}/c/{PROJECT}/+/51164 LU-1 llite: fix' >&2\n"
    )
    hook.chmod(0o755)
    old = commit(work, "LU-1 llite: fix", cid=CID_A, committer=OPERATOR)

    result, argv_log = run_cli(
        tmp_path, url,
        ["upload", "51164", "--repo", str(work), "--user", "patrickbot"],
        isolated_git,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    data = json.loads(result.stdout)
    new = git(work, "rev-parse", "HEAD")
    assert data["pushed"] is True
    assert data["sha"] == new != old
    assert data["patchset"] == 2
    assert data["committer_amended"][0]["to"] == f"{BOT[0]} <{BOT[1]}>"
    assert "SUCCESS" in data["remote_messages"]
    assert pushed_refs(bare) == {"refs/for/master": new}
    # Every request the server saw was the bot's; the operator's stored
    # login was never offered.
    assert set(server.users_seen) == {BOT_USER}
    # The password never reached a command line or the output.
    assert "push" in argv_log
    assert BOT_PASS not in argv_log
    assert BOT_PASS not in result.stdout + result.stderr


def test_cli_refuses_a_mismatched_change_with_a_json_error(
    http_gerrit, tmp_path, isolated_git
):
    server, url, bare, work = http_gerrit
    commit(work, "LU-2 osc: other", cid=CID_B, committer=BOT)

    result, _ = run_cli(
        tmp_path, url,
        ["--user", "patrickbot", "upload", "51164", "--repo", str(work)],
        isolated_git,
    )

    assert result.returncode == ExitCode.GENERAL_ERROR
    error = json.loads(result.stdout)
    assert error["code"] == ErrorCode.CHANGE_ID_MISMATCH
    assert pushed_refs(bare) == {}


def test_cli_reports_a_wrong_password_as_an_auth_error(
    http_gerrit, tmp_path, isolated_git
):
    server, url, bare, work = http_gerrit
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    result, _ = run_cli(
        tmp_path, url,
        ["upload", "51164", "--repo", str(work), "--dry-run"],
        isolated_git,
    )

    # The default set is the operator's, which this server refuses.
    assert result.returncode == ExitCode.AUTH_ERROR, result.stdout
    assert json.loads(result.stdout)["code"] == ErrorCode.AUTH_FAILED

# ---------------------------------------------------------------------------
# --expect-patchset: the change moved on while HEAD was being written
# ---------------------------------------------------------------------------

def test_expect_patchset_uploads_when_the_change_has_not_moved(gerrit):
    fake, bare, work = gerrit
    head = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    data = upload(fake, repo=str(work), change="51164", expect_patchset=2)

    assert data["pushed"] is True
    assert data["patchset"] == 3
    assert pushed_refs(bare) == {"refs/for/master": head}


def test_expect_patchset_refuses_when_someone_else_uploaded(gerrit):
    """The guard for two uploaders racing on one change."""
    fake, bare, work = gerrit
    head = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164", expect_patchset=1)

    e = err.value
    assert e.code == ErrorCode.STALE_PATCHSET
    assert e.details["expected_patchset"] == 1
    assert e.details["current_patchset"] == 2
    assert e.details["change_number"] == 51164
    assert pushed_refs(bare) == {}
    assert git(work, "rev-parse", "HEAD") == head


def test_expect_patchset_refuses_a_dry_run_too(gerrit):
    """A dry run reports what would happen, and a refusal is what would."""
    fake, bare, work = gerrit
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164", expect_patchset=1,
               dry_run=True)

    assert err.value.code == ErrorCode.STALE_PATCHSET


def test_expect_patchset_is_refused_with_series(gerrit):
    fake, bare, work = gerrit
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), series=True, expect_patchset=2)

    assert err.value.code == ErrorCode.INVALID_INPUT
    assert "--series" in err.value.message
    assert pushed_refs(bare) == {}


def test_expect_patchset_is_refused_for_a_new_change(gerrit):
    fake, bare, work = gerrit
    commit(work, "LU-9 lnet: brand new", cid=CID_B, committer=BOT)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), project=PROJECT, branch="master",
               expect_patchset=1)

    assert err.value.code == ErrorCode.INVALID_INPUT
    assert "new change" in err.value.message
    assert pushed_refs(bare) == {}



def test_upload_parser_defines_what_the_handler_reads():
    import argparse

    from gerrit_cli import cli
    from gerrit_cli.parsers import setup_parsers

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    setup_parsers(subparsers, cli.build_handlers())

    bare = parser.parse_args(["upload"])
    assert bare.func is cli.cmd_upload
    assert (bare.change, bare.series, bare.dry_run, bare.no_amend,
            bare.repo, bare.expect_patchset, bare.base) == (
        None, False, False, False, ".", None, None,
    )

    full = parser.parse_args([
        "upload", "51164", "--series", "--dry-run", "--no-amend",
        "--topic", "t", "--repo", "/r", "--branch", "b", "--project", "p",
        "--expect-patchset", "3", "--base", "master-next",
    ])
    assert (full.change, full.series, full.dry_run, full.no_amend,
            full.topic, full.repo, full.branch, full.project,
            full.expect_patchset, full.base) == (
        "51164", True, True, True, "t", "/r", "b", "p", 3, "master-next",
    )


# ---------------------------------------------------------------------------
# finish-patch's push under --user
# ---------------------------------------------------------------------------

@pytest.fixture
def finishing(gerrit, tmp_path, monkeypatch):
    """A session on change 51164 whose commit the user just amended.

    origin is a separate bare repository, standing for the developer's
    own remote: whatever reaches it went up as the developer.
    """
    from gerrit_cli import client as client_module
    from gerrit_cli.rebase_manager import RebaseManager
    from gerrit_cli.session import RebaseSession, SessionManager

    fake, bare, work = gerrit
    operator_remote = tmp_path / "operator.git"
    git(tmp_path, "clone", "-q", "--bare", str(bare), str(operator_remote))
    git(work, "remote", "set-url", "origin", str(operator_remote))
    fetched = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)
    git(work, "reset", "-q", "--hard", "HEAD~1")
    monkeypatch.chdir(work)
    monkeypatch.setattr(client_module, "CREDENTIAL_SET", "bot")

    fake.get_change_detail = lambda number: {"branch": "master"}
    manager = RebaseManager(SessionManager(tmp_path / "state"))
    manager.client = fake
    manager.save_session(RebaseSession(
        series_url="https://review.example.com/51164",
        target_change=51164, target_commit=fetched,
        original_head=fetched, original_branch="master",
        series_patches=[{"change_number": 51164, "subject": "fix",
                         "commit": fetched}],
        started_at="2026-01-01T00:00:00",
    ))
    return fake, bare, work, operator_remote, manager


def test_finish_under_user_uploads_as_the_account(finishing):
    fake, bare, work, operator_remote, manager = finishing
    head = commit(work, "LU-1 llite: fix v2", cid=CID_A, committer=BOT)

    ok, message = manager.finish_rebase()

    assert ok, message
    assert pushed_refs(operator_remote) == {}
    assert pushed_refs(bare) == {"refs/for/master": head}
    assert f"as {BOT_USER}" in message


def test_finish_under_user_refuses_a_lost_change_id(finishing):
    fake, bare, work, operator_remote, manager = finishing
    commit(work, "LU-1 llite: fix, reworded", committer=BOT)

    ok, message = manager.finish_rebase()

    assert pushed_refs(operator_remote) == {}
    assert pushed_refs(bare) == {}
    assert "gc --user bot upload 51164 --series" in message


def test_finish_under_user_sets_the_committer_and_tracks_it(finishing):
    """The cherry-picked descendant is committed as the operator too; both
    are recommitted as the account, and the session follows them."""
    fake, bare, work, operator_remote, manager = finishing
    session = manager.load_session()
    target = session.target_commit
    git(work, "checkout", "-q", target)
    descendant = commit(work, "LU-2 osc: on top", cid=CID_B, committer=BOT)
    fake.add_change(51165, CID_B, revisions={descendant: 1})
    session.series_patches.append(
        {"change_number": 51165, "subject": "on top", "commit": descendant})
    manager.save_session(session)
    git(work, "checkout", "-q", "master")
    git(work, "config", "user.name", OPERATOR[0])
    git(work, "config", "user.email", OPERATOR[1])
    commit(work, "LU-1 llite: fix v2", cid=CID_A, committer=OPERATOR)

    ok, message = manager.finish_rebase()

    assert ok, message
    head = git(work, "rev-parse", "HEAD")
    for sha in (head, git(work, "rev-parse", "HEAD~1")):
        assert commit_fields(work, sha)["ce"] == BOT[1]
    assert pushed_refs(operator_remote) == {}
    assert pushed_refs(bare) == {"refs/for/master": head}
    assert [p["commit"] for p in manager.load_session().series_patches] == [
        git(work, "rev-parse", "HEAD~1"), head,
    ]


def test_finish_without_user_still_pushes_to_the_remote(finishing,
                                                        monkeypatch):
    from gerrit_cli import client as client_module

    fake, bare, work, operator_remote, manager = finishing
    monkeypatch.setattr(client_module, "CREDENTIAL_SET", None)
    head = commit(work, "LU-1 llite: fix v2", cid=CID_A, committer=BOT)

    ok, message = manager.finish_rebase()

    assert ok, message
    assert pushed_refs(operator_remote) == {"refs/for/master": head}
    assert pushed_refs(bare) == {}


# GERRIT_UPLOAD_AUTHOR: a bot account's commits are authored and signed
# off by the person it names, never by the bot.

PERSON = f"{OPERATOR[0]} <{OPERATOR[1]}>"


@pytest.mark.parametrize("author,signoff", [
    (BOT, BOT),
    (OPERATOR, BOT),
    (BOT, OPERATOR),
])
def test_a_bot_commit_not_the_persons_is_refused(gerrit, monkeypatch, author, signoff):
    fake, bare, work = gerrit
    monkeypatch.setenv("GERRIT_UPLOAD_AUTHOR", PERSON)
    old = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT,
                 author=author, signoff=signoff)

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164")

    assert err.value.code == ErrorCode.WRONG_AUTHOR
    assert f'--author="{PERSON}"' in err.value.message
    assert git(work, "rev-parse", "HEAD") == old
    assert pushed_refs(bare) == {}


def test_the_bots_signoff_beside_the_persons_is_refused(gerrit, monkeypatch):
    fake, bare, work = gerrit
    monkeypatch.setenv("GERRIT_UPLOAD_AUTHOR", PERSON)
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT, author=OPERATOR,
           extra_trailer=f"Signed-off-by: {BOT[0]} <{BOT[1]}>")

    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164", dry_run=True)

    assert err.value.code == ErrorCode.WRONG_AUTHOR


def test_the_persons_commit_is_uploaded(gerrit, monkeypatch):
    fake, bare, work = gerrit
    monkeypatch.setenv("GERRIT_UPLOAD_AUTHOR", PERSON)
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT, author=OPERATOR)
    upload(fake, repo=str(work), change="51164")
    assert pushed_refs(bare)


def test_another_authors_commit_keeps_its_author(gerrit, monkeypatch):
    fake, bare, work = gerrit
    monkeypatch.setenv("GERRIT_UPLOAD_AUTHOR", PERSON)
    commit(work, "LU-1 llite: theirs", cid=CID_A, committer=BOT, author=OWNER,
           signoff=OWNER)
    upload(fake, repo=str(work), change="51164")
    assert pushed_refs(bare)


def test_the_bots_signoff_on_another_authors_commit_is_refused(gerrit, monkeypatch):
    """66826: the owner's sign-off named another address, so the bot signed
    off itself.  A bot cannot sign the DCO: refuse it."""
    fake, bare, work = gerrit
    monkeypatch.setenv("GERRIT_UPLOAD_AUTHOR", PERSON)
    commit(work, "LU-1 llite: theirs", cid=CID_A, committer=BOT, author=OWNER,
           signoff=BOT)
    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164", dry_run=True)
    assert err.value.code == ErrorCode.WRONG_AUTHOR
    assert pushed_refs(bare) == {}


def test_without_the_setting_nothing_is_asked(gerrit, monkeypatch):
    fake, bare, work = gerrit
    monkeypatch.delenv("GERRIT_UPLOAD_AUTHOR", raising=False)
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT, author=BOT)
    upload(fake, repo=str(work), change="51164", dry_run=True)


def test_a_malformed_setting_is_a_config_error(gerrit, monkeypatch):
    fake, bare, work = gerrit
    monkeypatch.setenv("GERRIT_UPLOAD_AUTHOR", "Patrick Farrell")
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT, author=OPERATOR,
           signoff=OPERATOR)
    with pytest.raises(UploadError) as err:
        upload(fake, repo=str(work), change="51164", dry_run=True)
    assert err.value.code == ErrorCode.CONFIG_ERROR


# The person's commits go up as the bot and are edited back, so Gerrit
# does not add the person as a reviewer of their own change.

def _author_and_message(repo, rev):
    return git(repo, "log", "-1", "--format=%an <%ae>%x00%B", rev).split("\x00")


def test_the_persons_commit_is_pushed_as_the_bot_and_edited_back(gerrit, monkeypatch):
    fake, bare, work = gerrit
    monkeypatch.setenv("GERRIT_UPLOAD_AUTHOR", PERSON)
    old = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT, author=OPERATOR)
    _, old_message = _author_and_message(work, old)

    data = upload(fake, repo=str(work), change="51164")

    pushed = pushed_refs(bare)["refs/for/master"]
    author, message = _author_and_message(bare, pushed)
    assert author == f"{BOT[0]} <{BOT[1]}>"
    assert f"Signed-off-by: {BOT[0]} <{BOT[1]}>" in message
    assert OPERATOR[1] not in message
    assert fake.calls == [
        ("identity", 51164, OPERATOR[0], OPERATOR[1]),
        ("message", 51164),
        ("publish", 51164, "NONE"),
    ]
    final = fake.changes[51164]["current_revision"]
    assert _author_and_message(bare, final) == [PERSON, old_message]
    assert data["pushed"] is True
    assert data["patchset"] == 4
    assert data["sha"] == final
    assert data["author_edit"] == [{
        "change_number": 51164, "patchset": 4, "sha": final,
        "pushed_sha": pushed, "rebased": False, "author": PERSON,
    }]
    # Agents took the second patchset for a bug (fb-314f4c6b98b2).
    assert "two patchsets" in data["author_edit_note"]
    assert git(work, "rev-parse", "HEAD") == final
    assert data["warnings"] == []


def test_a_series_child_is_rebased_onto_its_edited_parent_first(gerrit, monkeypatch):
    fake, bare, work = gerrit
    monkeypatch.setenv("GERRIT_UPLOAD_AUTHOR", PERSON)
    commit(work, "LU-2 osc: parent", cid=CID_B, committer=BOT, author=OPERATOR)
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT, author=OPERATOR)

    data = upload(fake, repo=str(work), series=True)

    child = 51164
    parent_final = fake.changes[max(fake.changes)]["current_revision"]
    assert [c[0] for c in fake.calls] == [
        "identity", "message", "publish",
        "rebase", "identity", "message", "publish",
    ]
    assert fake.calls[3] == ("rebase", child, parent_final)
    final = fake.changes[child]["current_revision"]
    assert git(bare, "rev-parse", f"{final}^") == parent_final
    assert _author_and_message(bare, final)[0] == PERSON
    assert [e["rebased"] for e in data["author_edit"]] == [False, True]
    assert git(work, "rev-parse", "HEAD") == final


def test_a_refused_rebase_pushes_the_child_onto_its_edited_parent(gerrit, monkeypatch):
    """Gerrit refuses the account a rebase of a change another account
    owns (fb-203dede35c39: 403 on 68619), but takes a pushed patchset."""
    fake, bare, work = gerrit
    monkeypatch.setenv("GERRIT_UPLOAD_AUTHOR", PERSON)
    commit(work, "LU-2 osc: parent", cid=CID_B, committer=BOT, author=OPERATOR)
    old = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT,
                 author=OPERATOR)
    _, old_message = _author_and_message(work, old)
    fake.fail_rebase = True

    data = upload(fake, repo=str(work), series=True)

    child = 51164
    parent_final = fake.changes[max(fake.changes)]["current_revision"]
    final = fake.changes[child]["current_revision"]
    assert git(bare, "rev-parse", f"{final}^") == parent_final
    assert _author_and_message(bare, final) == [PERSON, old_message]
    assert git(bare, "rev-parse", f"{final}^{{tree}}") == git(
        work, "rev-parse", f"{old}^{{tree}}")
    assert [e["author"] for e in data["author_edit"]] == [PERSON, PERSON]
    assert [e["rebased"] for e in data["author_edit"]] == [False, True]
    assert data["warnings"] == []
    assert git(work, "rev-parse", "HEAD") == final


def test_no_author_edit_pushes_the_commit_as_it_is(gerrit, monkeypatch):
    fake, bare, work = gerrit
    monkeypatch.setenv("GERRIT_UPLOAD_AUTHOR", PERSON)
    head = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT, author=OPERATOR)

    data = upload(fake, repo=str(work), change="51164", author_edit=False)

    assert pushed_refs(bare) == {"refs/for/master": head}
    assert fake.calls == []
    assert data["author_edit"] == []
    assert "author_edit_note" not in data


def test_an_edit_failing_after_the_push_still_reports_pushed(gerrit, monkeypatch):
    fake, bare, work = gerrit
    monkeypatch.setenv("GERRIT_UPLOAD_AUTHOR", PERSON)
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT, author=OPERATOR)
    fake.fail_publish = True

    data = upload(fake, repo=str(work), change="51164")

    pushed = pushed_refs(bare)["refs/for/master"]
    assert data["pushed"] is True
    assert data["sha"] == pushed
    assert data["patchset"] == 3
    assert data["author_edit"] == []
    [warning] = data["warnings"]
    assert "publish of change 51164 failed" in warning
    assert "edit:identity" in warning
    assert git(work, "rev-parse", "HEAD") == pushed


def test_a_dry_run_lists_the_author_edits_and_does_nothing(gerrit, monkeypatch):
    fake, bare, work = gerrit
    monkeypatch.setenv("GERRIT_UPLOAD_AUTHOR", PERSON)
    head = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT, author=OPERATOR)

    data = upload(fake, repo=str(work), change="51164", dry_run=True)

    assert [(e["sha"], e["author"], e["change_number"])
            for e in data["author_edit"]] == [(head, PERSON, 51164)]
    assert "<HEAD after author and committer rewrite>" in data["push"]["command"]
    assert git(work, "rev-parse", "HEAD") == head
    assert pushed_refs(bare) == {} and fake.calls == []
