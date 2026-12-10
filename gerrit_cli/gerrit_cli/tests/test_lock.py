"""gc lock / unlock / lock-status: a patch lock as one on/off switch."""

import argparse
import json
from unittest.mock import MagicMock, patch

import pytest

from gerrit_cli.commands.lock import DEFAULT_LOCK_LABEL, lock_state
from gerrit_cli.errors import ErrorCode, ExitCode
from gerrit_cli.mode import DraftModeError

ME = 1001
ALICE = 1002
BOB = 1003
NAMES = {ME: "Me", ALICE: "Alice", BOB: "Bob"}


def _change(locks=(), status="NEW", label="Patch-Lock", configured=True,
            permitted=True, removable=None):
    """A ChangeInfo with DETAILED_LABELS for a lock label.

    locks: account ids holding +1. removable: ids the caller may remove
    (default: all of them).
    """
    labels = {"Code-Review": {"values": {"-1": "", " 0": "", "+1": ""},
                              "all": [{"_account_id": BOB, "value": 1}]}}
    change = {"_number": 12345, "status": status, "labels": labels,
              "permitted_labels": {"Code-Review": ["-1", " 0", "+1"]},
              "removable_labels": {}}
    if configured:
        votes = [{"_account_id": a, "name": NAMES[a], "value": 1}
                 for a in locks]
        votes.append({"_account_id": 4040, "name": "Zero", "value": 0})
        labels[label] = {"values": {" 0": "No lock", "+1": "Locked"},
                         "all": votes}
        if permitted:
            change["permitted_labels"][label] = [" 0", "+1"]
        ids = locks if removable is None else removable
        if ids:
            change["removable_labels"][label] = {
                "+1": [{"_account_id": a} for a in ids]}
    return change


def _run(cmd_name, capsys, change, *, mine=ME, post_error=None,
         delete_error=None, **arg_fields):
    """Run a lock command against a mocked client.

    Return: (exit code, JSON output, the mocked client instance).
    """
    from gerrit_cli import cli
    cmd = getattr(cli, cmd_name)
    fields = {"url": "12345", "label": None, "message": None,
              "pretty": False}
    fields.update(arg_fields)
    with patch("gerrit_cli.cli.GerritCommentsClient") as MockClient, \
            pytest.raises(SystemExit) as exc:
        MockClient.parse_gerrit_url.return_value = (
            "https://gerrit.example.com", 12345)
        client = MockClient.return_value
        client.get_change.return_value = change
        client.get_self_account.return_value = {
            "_account_id": mine, "name": NAMES.get(mine, "?")}
        if post_error:
            client.post_review.side_effect = post_error
        if delete_error:
            client.delete_vote.side_effect = delete_error
        cmd(argparse.Namespace(**fields))
    return exc.value.code, json.loads(capsys.readouterr().out), client


class TestLockState:

    def test_locks_are_votes_of_the_highest_value(self):
        state = lock_state(_change(locks=[ALICE, BOB]), "Patch-Lock")
        assert state["configured"] is True
        assert state["lock_value"] == 1
        assert [a["_account_id"] for a in state["locks"]] == [ALICE, BOB]
        assert state["permitted"] is True
        assert state["removable_ids"] == {ALICE, BOB}

    def test_zero_votes_are_not_locks(self):
        assert lock_state(_change(), "Patch-Lock")["locks"] == []

    def test_project_without_the_label(self):
        state = lock_state(_change(configured=False), "Patch-Lock")
        assert state["configured"] is False
        assert state["locks"] == []

    def test_not_permitted(self):
        state = lock_state(_change(permitted=False), "Patch-Lock")
        assert state["permitted"] is False


class TestLockStatus:

    def test_locked(self, capsys):
        code, out, client = _run("cmd_lock_status", capsys,
                                 _change(locks=[ALICE]))
        assert code == ExitCode.SUCCESS
        assert out["locked"] is True
        assert out["configured"] is True
        assert out["label"] == DEFAULT_LOCK_LABEL
        assert out["locked_by"] == [{"account_id": ALICE, "name": "Alice"}]
        client.get_change.assert_called_once_with(
            12345, ["DETAILED_LABELS", "DETAILED_ACCOUNTS"])

    def test_unlocked(self, capsys):
        code, out, _ = _run("cmd_lock_status", capsys, _change())
        assert code == ExitCode.SUCCESS
        assert out["locked"] is False
        assert out["locked_by"] == []

    def test_project_without_the_label(self, capsys):
        code, out, _ = _run("cmd_lock_status", capsys,
                            _change(configured=False))
        assert code == ExitCode.SUCCESS
        assert out["configured"] is False
        assert out["locked"] is False


class TestLock:

    def test_locks_an_unlocked_change(self, capsys):
        code, out, client = _run("cmd_lock", capsys, _change(),
                                 message="testing for landing")
        assert code == ExitCode.SUCCESS
        client.post_review.assert_called_once_with(
            change_number=12345, revision_id="current",
            message="testing for landing", labels={"Patch-Lock": 1})
        assert out["locked"] is True
        assert out["already_locked"] is False
        assert out["locked_by"] == [{"account_id": ME, "name": "Me"}]

    def test_already_locked_by_someone_else_adds_no_vote(self, capsys):
        code, out, client = _run("cmd_lock", capsys, _change(locks=[ALICE]))
        assert code == ExitCode.SUCCESS
        client.post_review.assert_not_called()
        assert out["already_locked"] is True
        assert out["locked_by"] == [{"account_id": ALICE, "name": "Alice"}]

    def test_already_locked_by_me_adds_no_vote(self, capsys):
        code, out, client = _run("cmd_lock", capsys, _change(locks=[ME]))
        assert code == ExitCode.SUCCESS
        client.post_review.assert_not_called()
        assert out["already_locked"] is True

    def test_project_without_the_label_is_invalid_input(self, capsys):
        code, out, client = _run("cmd_lock", capsys,
                                 _change(configured=False))
        assert code == ExitCode.INVALID_INPUT
        assert "no 'Patch-Lock' label" in out["message"]
        client.post_review.assert_not_called()

    def test_closed_change_is_refused(self, capsys):
        code, out, client = _run("cmd_lock", capsys,
                                 _change(status="MERGED"))
        assert code != ExitCode.SUCCESS
        assert out["code"] == ErrorCode.CHANGE_CLOSED
        client.post_review.assert_not_called()

    def test_not_permitted_is_refused_before_posting(self, capsys):
        code, out, client = _run("cmd_lock", capsys,
                                 _change(permitted=False))
        assert code != ExitCode.SUCCESS
        assert "may not set Patch-Lock" in out["message"]
        client.post_review.assert_not_called()

    def test_label_option(self, capsys):
        code, _, client = _run("cmd_lock", capsys,
                               _change(label="Freeze"), label="Freeze")
        assert code == ExitCode.SUCCESS
        assert client.post_review.call_args.kwargs["labels"] == {"Freeze": 1}

    def test_label_from_environment(self, capsys, monkeypatch):
        monkeypatch.setenv("GERRIT_LOCK_LABEL", "Freeze")
        code, out, client = _run("cmd_lock", capsys, _change(label="Freeze"))
        assert code == ExitCode.SUCCESS
        assert out["label"] == "Freeze"
        assert client.post_review.call_args.kwargs["labels"] == {"Freeze": 1}

    def test_drafts_mode_is_a_config_error(self, capsys):
        code, out, _ = _run("cmd_lock", capsys, _change(),
                            post_error=DraftModeError("no draft votes"))
        assert code == ExitCode.AUTH_ERROR
        assert out["code"] == ErrorCode.CONFIG_ERROR


class TestUnlock:

    def test_removes_every_lock_whoever_set_it(self, capsys):
        code, out, client = _run("cmd_unlock", capsys,
                                 _change(locks=[ME, ALICE, BOB]))
        assert code == ExitCode.SUCCESS
        assert [c.args for c in client.delete_vote.call_args_list] == [
            (12345, "self", "Patch-Lock"),
            (12345, ALICE, "Patch-Lock"),
            (12345, BOB, "Patch-Lock"),
        ]
        assert out["locked"] is False
        assert [a["account_id"] for a in out["removed"]] == [ME, ALICE, BOB]

    def test_unlocked_change_is_a_no_op(self, capsys):
        code, out, client = _run("cmd_unlock", capsys, _change())
        assert code == ExitCode.SUCCESS
        client.delete_vote.assert_not_called()
        assert out["removed"] == []
        assert out["locked"] is False

    def test_a_lock_that_may_not_be_removed_fails_and_is_named(self, capsys):
        code, out, client = _run("cmd_unlock", capsys,
                                 _change(locks=[ALICE, BOB],
                                         removable=[ALICE]))
        assert code != ExitCode.SUCCESS
        assert "still locked" in out["message"]
        assert "Bob" in out["message"]
        assert "Removed: Alice" in out["message"]
        client.delete_vote.assert_called_once_with(12345, ALICE, "Patch-Lock")

    def test_project_without_the_label_is_invalid_input(self, capsys):
        code, _, client = _run("cmd_unlock", capsys,
                               _change(configured=False))
        assert code == ExitCode.INVALID_INPUT
        client.delete_vote.assert_not_called()

    def test_drafts_mode_refuses_before_any_request(self, capsys,
                                                    monkeypatch):
        monkeypatch.setenv("GERRIT_CLI_MODE", "drafts")
        code, out, client = _run("cmd_unlock", capsys, _change(locks=[ME]))
        assert code == ExitCode.AUTH_ERROR
        assert out["code"] == ErrorCode.CONFIG_ERROR
        client.delete_vote.assert_not_called()
        client.get_change.assert_not_called()


class TestDeleteVote:

    def test_endpoint(self):
        from gerrit_cli.client import GerritCommentsClient
        client = GerritCommentsClient.__new__(GerritCommentsClient)
        client.rest = MagicMock()
        client.delete_vote(12345, ALICE, "Patch-Lock")
        client.rest.post.assert_called_once_with(
            f"/changes/12345/reviewers/{ALICE}/votes/Patch-Lock/delete",
            json={})


class TestParsers:

    @pytest.mark.parametrize("argv, func", [
        (["lock", "12345", "-m", "why"], "lock"),
        (["unlock", "12345", "--label", "Freeze"], "unlock"),
        (["lock-status", "12345"], "lock_status"),
    ])
    def test_commands_parse(self, argv, func):
        from gerrit_cli.cli import build_handlers
        from gerrit_cli.parsers import setup_parsers
        handlers = {name: MagicMock(name=name) for name in build_handlers()}
        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers(dest="command")
        setup_parsers(subparsers, handlers)
        args = parser.parse_args(argv)
        assert args.func is handlers[func]
        assert args.url == "12345"


class TestLockedConflicts:
    """A 409 from a lock says so, instead of guessing at conflicts."""

    @staticmethod
    def _run(capsys, cmd_name, method, body):
        import requests
        from gerrit_cli import cli
        response = requests.Response()
        response.status_code = 409
        response._content = body.encode()
        error = requests.HTTPError("409 Client Error: Conflict",
                                   response=response)
        with patch("gerrit_cli.cli.GerritCommentsClient") as MockClient, \
                pytest.raises(SystemExit) as exc:
            MockClient.parse_gerrit_url.return_value = (
                "https://gerrit.example.com", 12345)
            getattr(MockClient.return_value, method).side_effect = error
            getattr(cli, cmd_name)(argparse.Namespace(
                url="12345", message="", message_flag=None, dry_run=False,
                pretty=False))
        return exc.value.code, json.loads(capsys.readouterr().out)

    @pytest.mark.parametrize("cmd_name, method", [
        ("cmd_rebase", "rebase_change"),
        ("cmd_abandon", "abandon_change"),
    ])
    def test_a_lock_is_named(self, capsys, cmd_name, method):
        code, out = self._run(
            capsys, cmd_name, method,
            "The current patch set of change 12345 is locked")
        assert code != ExitCode.SUCCESS
        assert out["code"] == ErrorCode.CHANGE_LOCKED
        assert "is locked" in out["message"]
        assert "gerrit lock-status 12345" in out["message"]
        assert "--override-locks" in out["message"]

    def test_another_conflict_keeps_gerrits_reason(self, capsys):
        code, out = self._run(capsys, "cmd_rebase", "rebase_change",
                              "Change is already up to date.")
        assert out["code"] == ErrorCode.API_ERROR
        assert "already up to date" in out["message"]


class TestOverrideLocks:
    """gc rebase / abandon --override-locks lift the locks for the action."""

    @staticmethod
    def _run(capsys, cmd_name, method, change, *, fail=None):
        from gerrit_cli import cli
        with patch("gerrit_cli.cli.GerritCommentsClient") as MockClient, \
                pytest.raises(SystemExit) as exc:
            MockClient.parse_gerrit_url.return_value = (
                "https://gerrit.example.com", 12345)
            client = MockClient.return_value
            client.get_change.return_value = change
            client.get_self_account.return_value = {"_account_id": ME}
            getattr(client, method).return_value = {"status": "NEW"}
            if fail:
                getattr(client, method).side_effect = fail
            getattr(cli, cmd_name)(argparse.Namespace(
                url="12345", message="", message_flag=None, dry_run=False,
                pretty=False, override_locks=True))
        return exc.value.code, json.loads(capsys.readouterr().out), client

    def test_rebase_lifts_and_sets_the_lock_again(self, capsys):
        code, out, client = self._run(capsys, "cmd_rebase", "rebase_change",
                                      _change(locks=[ALICE, BOB]))
        assert code == ExitCode.SUCCESS
        assert [c.args[1] for c in client.delete_vote.call_args_list] == [
            ALICE, BOB]
        client.rebase_change.assert_called_once_with(12345)
        assert client.post_review.call_args.kwargs["labels"] == {
            "Patch-Lock": 1}
        assert out["relocked"] is True
        assert [a["account_id"] for a in out["overrode_locks"]] == [ALICE, BOB]

    def test_abandon_lifts_and_leaves_them_lifted(self, capsys):
        code, out, client = self._run(capsys, "cmd_abandon",
                                      "abandon_change", _change(locks=[ALICE]))
        assert code == ExitCode.SUCCESS
        client.abandon_change.assert_called_once()
        client.post_review.assert_not_called()
        assert [a["account_id"] for a in out["overrode_locks"]] == [ALICE]

    def test_a_failed_rebase_puts_the_lock_back(self, capsys):
        code, _, client = self._run(capsys, "cmd_rebase", "rebase_change",
                                    _change(locks=[ALICE]),
                                    fail=RuntimeError("500 boom"))
        assert code != ExitCode.SUCCESS
        assert client.post_review.call_args.kwargs["labels"] == {
            "Patch-Lock": 1}

    def test_an_unremovable_lock_stops_before_the_rebase(self, capsys):
        code, out, client = self._run(
            capsys, "cmd_rebase", "rebase_change",
            _change(locks=[ALICE, BOB], removable=[ALICE]))
        assert out["code"] == ErrorCode.CHANGE_LOCKED
        assert "may not remove the lock of Bob" in out["message"]
        client.rebase_change.assert_not_called()
        # Alice's lock, removed on the way, is set again.
        assert client.post_review.called

    def test_not_locked_is_a_plain_rebase(self, capsys):
        code, out, client = self._run(capsys, "cmd_rebase", "rebase_change",
                                      _change())
        assert code == ExitCode.SUCCESS
        client.delete_vote.assert_not_called()
        client.post_review.assert_not_called()
        assert "overrode_locks" not in out
