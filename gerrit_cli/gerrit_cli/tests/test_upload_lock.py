"""gerrit upload and patch locks: merge commits are locked after the push,
a locked merge is unlocked only when the owner updates it on purpose, and
a rebase-driven upload never moves a locked change."""

import os
import subprocess

import pytest

from gerrit_cli.errors import ErrorCode
from gerrit_cli.upload import UploadError, upload

from .test_upload import (BOT, CID_A, OWNER, FakeGerrit, PROJECT,
                          PUSH_URL_VAR, change_id, commit, git, make_remote,
                          pushed_refs)

CID_S1 = change_id("side-1")
CID_M1 = change_id("merge-1")
CID_S2 = change_id("side-2")
CID_M2 = change_id("merge-2")
OTHER = 2000  # another account holding a lock


class LockingGerrit(FakeGerrit):
    """FakeGerrit with a Patch-Lock label, as a project configured for it.

    A patch set landing on a locked change fails the test: Gerrit would
    have refused it.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.lock_on = True
        self.locks: dict[int, set[int]] = {}
        self.unremovable: set[int] = set()

    def _me(self):
        return self.account["_account_id"]

    def _absorb_one(self, sha, branch):
        cid = git(self.bare, "log", "-1",
                  "--format=%(trailers:key=Change-Id,valueonly)", sha)
        for number, change in self.changes.items():
            if (change["change_id"] == cid and change["branch"] == branch
                    and self.locks.get(number)):
                raise AssertionError(
                    f"a patch set was pushed to locked change {number}")
        super()._absorb_one(sha, branch)

    def get_change(self, number, options=None):
        out = super().get_change(number, options)
        current = out["current_revision"]
        found = subprocess.run(
            ["git", "-C", str(self.bare), "rev-list", "--parents", "-n1",
             current], capture_output=True, text=True)
        parents = found.stdout.split()[1:] if found.returncode == 0 else []
        out["revisions"][current]["commit"] = {
            "parents": [{"commit": p} for p in parents]}
        if self.lock_on:
            holders = sorted(self.locks.get(number, set()))
            out["labels"] = {"Patch-Lock": {
                "values": {" 0": "No lock", "+1": "Locked"},
                "all": [{"_account_id": h, "name": f"user {h}", "value": 1}
                        for h in holders]}}
            out["permitted_labels"] = {"Patch-Lock": [" 0", "+1"]}
            out["removable_labels"] = {"Patch-Lock": {"+1": [
                {"_account_id": h} for h in holders
                if h not in self.unremovable]}}
        return out

    def post_review(self, change_number, revision_id, message=None,
                    labels=None, **kwargs):
        self.calls.append(("review", change_number, labels))
        if labels and labels.get("Patch-Lock"):
            self.locks.setdefault(change_number, set()).add(self._me())

    def delete_vote(self, change_number, account, label):
        self.calls.append(("delete_vote", change_number, account))
        who = self._me() if account == "self" else account
        self.locks.get(change_number, set()).discard(who)

    def number_of(self, cid):
        return next(n for n, c in self.changes.items()
                    if c["change_id"] == cid)


@pytest.fixture
def gerrit(tmp_path, monkeypatch):
    bare, work = make_remote(tmp_path)
    monkeypatch.setenv(PUSH_URL_VAR, f"file://{tmp_path / 'remotes'}")
    monkeypatch.delenv("GERRIT_LOCK_LABEL", raising=False)
    fake = LockingGerrit("https://review.example.com", bare)
    return fake, bare, work


def merge(work, side_subject, side_cid, merge_subject, merge_cid):
    """A side commit and a --no-ff merge of it into HEAD; return the merge."""
    git(work, "checkout", "-q", "-b", side_subject.replace(" ", "-"))
    commit(work, side_subject, cid=side_cid, committer=BOT)
    side = git(work, "rev-parse", "HEAD")
    git(work, "checkout", "-q", "-")
    # git merge wants a committer even with --no-commit; a CI runner's
    # account has no name to fall back on.
    env = dict(os.environ, GIT_COMMITTER_NAME=BOT[0],
               GIT_COMMITTER_EMAIL=BOT[1])
    git(work, "merge", "-q", "--no-ff", "--no-commit", side, env=env)
    return commit(work, merge_subject, cid=merge_cid, committer=BOT)


def recommit(work, sha, parents, note):
    """sha's tree on new parents, its message with a note; HEAD moves there."""
    message = git(work, "log", "-1", "--format=%B", sha)
    subject, rest = message.split("\n", 1)
    env = dict(os.environ, GIT_AUTHOR_NAME=OWNER[0], GIT_AUTHOR_EMAIL=OWNER[1],
               GIT_COMMITTER_NAME=BOT[0], GIT_COMMITTER_EMAIL=BOT[1])
    args = ["commit-tree", f"{sha}^{{tree}}"]
    for p in parents:
        args += ["-p", p]
    new = git(work, *args, env=env, input=f"{subject} {note}\n{rest}\n")
    git(work, "reset", "-q", "--hard", new)
    return new


def upload_series(fake, work, **kwargs):
    data = upload(fake, repo=str(work), project=PROJECT, branch="master",
                  series=True, **kwargs)
    # Gerrit's refs/for/ is a magic ref; the bare repo keeps a real one,
    # which a later push of a rewritten commit could not fast-forward.
    fake._absorb()
    git(fake.bare, "update-ref", "-d", "refs/for/master")
    return data


def test_a_pushed_merge_commit_is_locked(gerrit):
    fake, bare, work = gerrit
    head = merge(work, "LU-1 side one", CID_S1, "LU-1 merge one", CID_M1)

    data = upload_series(fake, work)

    m1 = fake.number_of(CID_M1)
    assert data["sha"] == head
    assert data["lock"]["locked"] == [m1]
    assert fake.locks[m1] == {fake._me()}
    # The side commit is no merge: not locked.
    assert not fake.locks.get(fake.number_of(CID_S1))


def test_the_owner_updating_a_locked_merge_unlocks_and_locks_again(gerrit):
    fake, bare, work = gerrit
    first = merge(work, "LU-1 side one", CID_S1, "LU-1 merge one", CID_M1)
    upload_series(fake, work)
    m1 = fake.number_of(CID_M1)
    fake.locks[m1].add(OTHER)  # somebody else locked it too
    parents = git(work, "log", "-1", "--format=%P", first).split()

    head = recommit(work, first, parents, "(v2)")
    data = upload(fake, repo=str(work), change=str(m1), unlock_merges=True)

    assert data["pushed"] is True and data["sha"] == head
    assert ("delete_vote", m1, "self") in fake.calls
    assert ("delete_vote", m1, OTHER) in fake.calls
    assert data["lock"]["overridden"] == [m1]
    assert data["lock"]["locked"] == [m1]
    assert fake.locks[m1] == {fake._me()}  # on again, one lock
    assert any("Overrode the Patch-Lock lock" in w for w in data["warnings"])


def test_a_rebase_driven_upload_does_not_move_a_locked_merge(gerrit):
    fake, bare, work = gerrit
    first = merge(work, "LU-1 side one", CID_S1, "LU-1 merge one", CID_M1)
    upload_series(fake, work)
    m1 = fake.number_of(CID_M1)
    before = pushed_refs(bare)
    parents = git(work, "log", "-1", "--format=%P", first).split()
    recommit(work, first, parents, "(rebased)")

    with pytest.raises(UploadError) as exc:
        upload(fake, repo=str(work), change=str(m1))  # unlock_merges False

    assert exc.value.code == ErrorCode.CHANGE_LOCKED
    assert "comes from a rebase" in exc.value.message
    assert "--override-locks" in exc.value.message
    assert exc.value.details["locked"][0]["change_number"] == m1
    assert exc.value.details["locked"][0]["merge_commit"] is True
    assert pushed_refs(bare) == before
    assert not [c for c in fake.calls if c[0] == "delete_vote"]
    assert fake.locks[m1] == {fake._me()}


def test_a_locked_change_that_is_no_merge_is_never_updated(gerrit):
    fake, bare, work = gerrit
    fake.add_change(51164, CID_A, revisions={"a" * 40: 1},
                    subject="LU-1 llite: the change")
    fake.locks[51164] = {OTHER}
    commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    with pytest.raises(UploadError) as exc:
        upload(fake, repo=str(work), change="51164", unlock_merges=True)

    assert exc.value.code == ErrorCode.CHANGE_LOCKED
    assert "51164 'LU-1 llite: fix' (locked by user 2000)" in exc.value.message
    assert "--override-locks" in exc.value.message
    assert pushed_refs(bare) == {}
    assert not [c for c in fake.calls if c[0] == "delete_vote"]


def test_override_locks_updates_a_locked_change_and_locks_it_again(gerrit):
    fake, bare, work = gerrit
    fake.add_change(51164, CID_A, revisions={"a" * 40: 1},
                    subject="LU-1 llite: the change")
    fake.locks[51164] = {OTHER}
    head = commit(work, "LU-1 llite: fix", cid=CID_A, committer=BOT)

    data = upload(fake, repo=str(work), change="51164", override_locks=True)

    assert data["pushed"] is True and data["sha"] == head
    assert ("delete_vote", 51164, OTHER) in fake.calls
    assert data["lock"]["overridden"] == [51164]
    assert data["lock"]["locked"] == [51164]
    assert fake.locks[51164] == {fake._me()}  # still locked after the push
    assert any("Overrode the Patch-Lock lock of user 2000 on change 51164"
               in w for w in data["warnings"])


def _two_locked_merges(fake, work):
    """M1 on master, M2 on M1, both pushed and locked; then both rewritten."""
    m1_sha = merge(work, "LU-1 side one", CID_S1, "LU-1 merge one", CID_M1)
    m2_sha = merge(work, "LU-2 side two", CID_S2, "LU-2 merge two", CID_M2)
    upload_series(fake, work)
    m1, m2 = fake.number_of(CID_M1), fake.number_of(CID_M2)
    assert fake.locks[m1] and fake.locks[m2]
    m1_parents = git(work, "log", "-1", "--format=%P", m1_sha).split()
    s2 = git(work, "log", "-1", "--format=%P", m2_sha).split()[1]
    new_m1 = recommit(work, m1_sha, m1_parents, "(v2)")
    # What sits on M1 has to follow: the side commit S2 and the merge M2.
    new_s2 = recommit(work, s2, [new_m1], "(follows v2)")
    recommit(work, m2_sha, [new_m1, new_s2], "(follows v2)")
    return m1, m2


def test_two_locked_merges_moving_together_need_the_users_word(gerrit):
    fake, bare, work = gerrit
    m1, m2 = _two_locked_merges(fake, work)
    before = pushed_refs(bare)

    with pytest.raises(UploadError) as exc:
        upload(fake, repo=str(work), change=str(m2), series=True,
               unlock_merges=True)

    assert exc.value.code == ErrorCode.CHANGE_LOCKED
    assert "would update 2 locked changes" in exc.value.message
    assert "--override-locks" in exc.value.message
    assert sorted(x["change_number"] for x in exc.value.details["locked"]) \
        == sorted([m1, m2])
    assert pushed_refs(bare) == before
    assert not [c for c in fake.calls if c[0] == "delete_vote"]


def test_two_locked_merges_with_the_flag_are_updated_and_locked(gerrit):
    fake, bare, work = gerrit
    m1, m2 = _two_locked_merges(fake, work)

    data = upload(fake, repo=str(work), change=str(m2), series=True,
                  unlock_merges=True, override_locks=True)

    assert data["pushed"] is True
    assert sorted(data["lock"]["overridden"]) == sorted([m1, m2])
    assert sorted(data["lock"]["locked"]) == sorted([m1, m2])
    assert fake.locks[m1] == {fake._me()} and fake.locks[m2] == {fake._me()}


def test_a_child_on_an_unchanged_locked_merge_goes_through(gerrit):
    fake, bare, work = gerrit
    merge(work, "LU-1 side one", CID_S1, "LU-1 merge one", CID_M1)
    upload_series(fake, work)
    m1 = fake.number_of(CID_M1)
    head = commit(work, "LU-3 child on the merge", cid=change_id("child"),
                  committer=BOT)

    data = upload(fake, repo=str(work), project=PROJECT, branch="master")

    assert data["pushed"] is True and data["sha"] == head
    assert data["lock"]["overridden"] == []
    assert data["lock"]["locked"] == []  # the child is no merge
    assert fake.locks[m1] == {fake._me()}
    assert not [c for c in fake.calls if c[0] == "delete_vote"]


def test_a_lock_that_cannot_be_removed_stops_before_the_push(gerrit):
    fake, bare, work = gerrit
    first = merge(work, "LU-1 side one", CID_S1, "LU-1 merge one", CID_M1)
    upload_series(fake, work)
    m1 = fake.number_of(CID_M1)
    fake.locks[m1].add(OTHER)
    fake.unremovable.add(OTHER)
    before = pushed_refs(bare)
    parents = git(work, "log", "-1", "--format=%P", first).split()
    recommit(work, first, parents, "(v2)")

    with pytest.raises(UploadError) as exc:
        upload(fake, repo=str(work), change=str(m1), unlock_merges=True)

    assert exc.value.code == ErrorCode.CHANGE_LOCKED
    assert "may not remove the lock of user 2000" in exc.value.message
    assert "nothing was pushed" in exc.value.message
    assert pushed_refs(bare) == before
    # Our own lock, removed on the way, is back.
    assert fake._me() in fake.locks[m1]


def test_dry_run_reports_the_lock_plan_and_changes_nothing(gerrit):
    fake, bare, work = gerrit
    first = merge(work, "LU-1 side one", CID_S1, "LU-1 merge one", CID_M1)
    upload_series(fake, work)
    m1 = fake.number_of(CID_M1)
    parents = git(work, "log", "-1", "--format=%P", first).split()
    recommit(work, first, parents, "(v2)")
    calls = len(fake.calls)

    data = upload(fake, repo=str(work), change=str(m1), unlock_merges=True,
                  dry_run=True)

    assert data["lock"]["overridden"] == [m1]
    assert data["lock"]["needs_override"] == []
    assert data["lock"]["merges_to_lock"] == [m1]
    assert fake.calls[calls:] == []
    assert fake.locks[m1] == {fake._me()}


def test_a_project_without_the_label_is_left_alone(gerrit):
    fake, bare, work = gerrit
    fake.lock_on = False
    merge(work, "LU-1 side one", CID_S1, "LU-1 merge one", CID_M1)

    data = upload_series(fake, work)

    assert data["pushed"] is True
    assert data["lock"]["locked"] == []
    assert [c for c in fake.calls if c[0] in ("review", "delete_vote")] == []


def test_rebase_driven_upload_with_override_goes_through(gerrit):
    fake, bare, work = gerrit
    first = merge(work, "LU-1 side one", CID_S1, "LU-1 merge one", CID_M1)
    upload_series(fake, work)
    m1 = fake.number_of(CID_M1)
    parents = git(work, "log", "-1", "--format=%P", first).split()
    head = recommit(work, first, parents, "(rebased)")

    data = upload(fake, repo=str(work), change=str(m1), override_locks=True)

    assert data["pushed"] is True and data["sha"] == head
    assert data["lock"]["overridden"] == [m1]
    assert fake.locks[m1] == {fake._me()}


def test_dry_run_lists_what_would_need_the_override(gerrit):
    fake, bare, work = gerrit
    m1, m2 = _two_locked_merges(fake, work)
    calls = len(fake.calls)

    data = upload(fake, repo=str(work), change=str(m2), series=True,
                  unlock_merges=True, dry_run=True)

    assert data["dry_run"] is True
    assert sorted(x["change_number"]
                  for x in data["lock"]["needs_override"]) == sorted([m1, m2])
    assert any("--override-locks" in w for w in data["warnings"])
    assert fake.calls[calls:] == []
