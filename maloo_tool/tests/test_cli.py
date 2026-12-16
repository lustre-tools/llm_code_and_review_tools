"""Tests for Maloo CLI commands.

All tests mock the MalooClient to avoid hitting the real API.
"""

import io
import json
import os
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests
from click.testing import CliRunner

from maloo_tool.cli import (
    main,
    _extract_session_id,
    _parse_cleanup_error,
    _parse_review_arg,
    _resolve_branch_to_job,
)
from maloo_tool.client import GerritLookupError

# Valid UUIDs for test data (required by _extract_session_id regex)
SID_1 = "11111111-1111-1111-1111-111111111111"
SID_2 = "22222222-2222-2222-2222-222222222222"
SID_3 = "33333333-3333-3333-3333-333333333333"
TSID_1 = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
TSID_2 = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"

FIXTURES = Path(__file__).parent / "fixtures"
CLEANUP_SUITE_LOG = FIXTURES / "sanityn.suite_log.cleanup.log"


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def mock_client():
    """Create a mock MalooClient and patch _make_client to return it."""
    client = MagicMock()
    client.get_session_review.return_value = None
    # No id is a test session unless a test says so; the commands that
    # take a test set id refuse a session id.
    client.get_session.return_value = None
    # SUBTEST_1 is a subtest; any other id is a test set.
    client.get_subtest.side_effect = (
        lambda i: {"id": i} if i == SUBTEST_1 else None)
    with patch("maloo_tool.cli._make_client", return_value=client):
        yield client


def _parse_output(result):
    """Parse CLI JSON output, return the envelope dict."""
    assert result.exit_code == 0, f"CLI failed: {result.output}"
    return json.loads(result.output)


# -- session command --


class TestSession:
    def test_session_basic(self, runner, mock_client):
        mock_client.get_session.return_value = {
            "id": SID_1,
            "test_group": "full",
            "test_name": "lustre-master-el8--full--1.10",
            "test_host": "host1",
            "submission": "2026-01-15T10:00:00.000Z",
            "duration": 3600,
            "enforcing": True,
            "test_sets_passed_count": 5,
            "test_sets_failed_count": 1,
            "test_sets_aborted_count": 0,
            "test_sets_count": 6,
        }
        mock_client.get_test_sets.return_value = [
            {
                "id": TSID_1,
                "test_set_script_id": "script-1",
                "status": "PASS",
                "duration": 600,
                "sub_tests_passed_count": 10,
                "sub_tests_failed_count": 0,
                "sub_tests_skipped_count": 2,
                "sub_tests_count": 12,
            },
        ]
        mock_client.resolve_test_set_names.return_value = {
            "script-1": "sanity",
        }

        result = runner.invoke(main, ["--envelope", "session", SID_1])
        env = _parse_output(result)
        assert env["ok"] is True
        assert env["data"]["session_id"] == SID_1
        assert env["data"]["suites"][0]["name"] == "sanity"

    def test_session_not_found(self, runner, mock_client):
        mock_client.get_session.return_value = None
        result = runner.invoke(main, ["--envelope", "session", SID_1])
        env = json.loads(result.output)
        assert env["ok"] is False
        assert result.exit_code != 0


# -- failures command --


class TestFailures:
    def test_failures_with_data(self, runner, mock_client):
        mock_client.get_session.return_value = {
            "id": SID_1,
            "test_group": "full",
            "test_name": "lustre-master--full--1.10",
        }
        mock_client.get_test_sets.return_value = [
            {
                "id": TSID_1,
                "test_set_script_id": "script-san",
                "status": "FAIL",
                "sub_tests_failed_count": 1,
                "sub_tests_count": 50,
            },
        ]
        mock_client.resolve_test_set_names.return_value = {
            "script-san": "sanity",
        }
        failed = {
            "id": "st-39b",
            "sub_test_script_id": "sub-39b",
            "status": "FAIL",
            "error": "assertion failed",
            "duration": 30,
            "return_code": 1,
            "order": 5,
        }
        passed = {"sub_test_script_id": "sub-0a", "status": "PASS", "order": 1}
        mock_client.get_subtests.return_value = [passed, failed]
        mock_client.resolve_subtest_names.return_value = {
            "sub-39b": "test_39b",
        }

        result = runner.invoke(main, ["--envelope", "failures", SID_1])
        env = _parse_output(result)
        assert env["ok"] is True
        assert len(env["data"]["failed_suites"]) == 1
        assert env["data"]["failed_suites"][0]["failed_subtests"][0]["name"] == "test_39b"
        # The id is what "maloo link-bug --type SubTest" takes.
        assert env["data"]["failed_suites"][0]["failed_subtests"][0]["id"] == "st-39b"
        assert len(env["data"]["failed_suites"][0]["failed_subtests"]) == 1
        # Names are one request each; only the failed ones are wanted.
        mock_client.resolve_subtest_names.assert_called_once_with([failed])

    def test_failures_keep_the_script_ids(self, runner, mock_client):
        """The script IDs build a link to the Maloo search page."""
        mock_client.get_session.return_value = {"id": SID_1}
        mock_client.get_test_sets.return_value = [{
            "id": TSID_1, "test_set_script_id": "script-san",
            "status": "FAIL",
        }]
        mock_client.resolve_test_set_names.return_value = {
            "script-san": "sanity"}
        mock_client.get_subtests.return_value = [
            {"id": "st-39b", "sub_test_script_id": "sub-39b",
             "status": "FAIL"},
            {"id": "st-40", "status": "FAIL", "order": 6},
        ]
        mock_client.resolve_subtest_names.return_value = {
            "sub-39b": "test_39b"}

        result = runner.invoke(main, ["failures", SID_1])
        suite = _parse_output(result)["failed_suites"][0]
        assert suite["suite"] == "sanity"
        assert suite["suite_id"] == TSID_1
        assert suite["test_set_script_id"] == "script-san"
        rows = suite["failed_subtests"]
        assert [(r["id"], r["name"], r["sub_test_script_id"])
                for r in rows] == [("st-39b", "test_39b", "sub-39b"),
                                   ("st-40", "order_6", None)]

    def test_failures_no_failures(self, runner, mock_client):
        mock_client.get_session.return_value = {
            "id": SID_1,
            "test_group": "full",
            "test_name": "lustre-master--full--1.10",
        }
        mock_client.get_test_sets.return_value = [
            {"id": TSID_1, "test_set_script_id": "sc-1", "status": "PASS"},
        ]
        mock_client.resolve_test_set_names.return_value = {"sc-1": "sanity"}

        result = runner.invoke(main, ["--envelope", "failures", SID_1])
        env = _parse_output(result)
        assert env["ok"] is True
        assert env["data"]["failed_suites"] == []


class TestCleanupError:
    """A failed test_cleanup's real error is only in the suite log."""

    def _session(self, mock_client, st_name="test_cleanup"):
        mock_client.get_session.return_value = {"id": SID_1}
        mock_client.get_test_sets.return_value = [{
            "id": TSID_1, "test_set_script_id": "sc", "status": "FAIL",
        }]
        mock_client.resolve_test_set_names.return_value = {"sc": "sanityn"}
        mock_client.get_subtests.return_value = [{
            "sub_test_script_id": "st", "status": "TIMEOUT",
            "error": "Autotest time out", "duration": 5400, "return_code": -1,
        }]
        mock_client.resolve_subtest_names.return_value = {"st": st_name}

    @staticmethod
    def _archive(files):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name, text in files.items():
                zf.writestr(name, text)
        return buf.getvalue()

    def test_parser_takes_the_fail_after_start_cleanup(self):
        with open(CLEANUP_SUITE_LOG) as f:
            found = _parse_cleanup_error(f)
        assert found["error"] == "sanityn : @@@@@@ FAIL: remove sub-test dirs failed"
        assert found["preceding"] == [
            "rm: cannot remove '/mnt/lustre/d80b.sanityn/migrate_dir': "
            "Directory not empty",
        ]
        lines = CLEANUP_SUITE_LOG.read_text().splitlines()
        assert lines[found["line"] - 1].strip() == found["error"]

    def test_parser_without_start_cleanup_finds_nothing(self):
        """The earlier subtest FAIL in the fixture is not cleanup's."""
        lines = CLEANUP_SUITE_LOG.read_text().splitlines(keepends=True)
        before = [ln for ln in lines if "start cleanup" not in ln]
        assert _parse_cleanup_error(before) is None

    def test_parser_without_a_fail_line_takes_error_lines(self):
        found = _parse_cleanup_error([
            "=== sanity: start cleanup 10:00:00 (1) ===\n",
            "CMD: host1 rm -rf /mnt/lustre/d1\n",
            "umount: /mnt/lustre: target is busy.\n",
            "some other line\n",
        ])
        assert found["error"] == "umount: /mnt/lustre: target is busy."

    def test_parser_skips_shell_source_the_log_echoes(self):
        found = _parse_cleanup_error([
            "=== sanity-dom: start cleanup 10:00:00 (1) ===\n",
            "while umount  /mnt/lustre2 2>&1 | grep -q busy; do\n",
            "if [ $rc -ne 0 ]; then\n",
            "sanity-dom failed sanity\n",
        ])
        assert found["error"] == "sanity-dom failed sanity"

    def test_failures_notes_but_does_not_download_by_default(self, runner, mock_client):
        self._session(mock_client)
        env = _parse_output(runner.invoke(main, ["--envelope", "failures", SID_1]))
        [row] = env["data"]["failed_suites"][0]["failed_subtests"]
        assert "--cleanup-error" in row["note"]
        assert "cleanup_error" not in row
        mock_client.download_logs.assert_not_called()

    def test_failures_cleanup_error(self, runner, mock_client, tmp_path, monkeypatch):
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        import tempfile
        monkeypatch.setattr(tempfile, "tempdir", None)
        self._session(mock_client)
        mock_client.download_logs.return_value = self._archive({
            "console.host1.log": "console\n",
            "sanityn.suite_log.host1.log": CLEANUP_SUITE_LOG.read_text(),
        })
        env = _parse_output(runner.invoke(
            main, ["--envelope", "failures", SID_1, "--cleanup-error"]
        ))
        [row] = env["data"]["failed_suites"][0]["failed_subtests"]
        err = row["cleanup_error"]
        assert err["error"] == "sanityn : @@@@@@ FAIL: remove sub-test dirs failed"
        assert err["preceding"][0].startswith("rm: cannot remove")
        assert err["suite_log"] == "sanityn.suite_log.host1.log"
        mock_client.download_logs.assert_called_once_with(TSID_1)
        assert os.listdir(tmp_path) == []

    def test_failures_cleanup_error_only_for_test_cleanup(self, runner, mock_client):
        self._session(mock_client, st_name="test_80b")
        env = _parse_output(runner.invoke(
            main, ["--envelope", "failures", SID_1, "--cleanup-error"]
        ))
        [row] = env["data"]["failed_suites"][0]["failed_subtests"]
        assert "cleanup_error" not in row and "note" not in row
        mock_client.download_logs.assert_not_called()

    def test_failures_cleanup_error_download_fails(self, runner, mock_client):
        self._session(mock_client)
        mock_client.download_logs.side_effect = Exception("HTTP 502")
        env = _parse_output(runner.invoke(
            main, ["--envelope", "failures", SID_1, "--cleanup-error"]
        ))
        [row] = env["data"]["failed_suites"][0]["failed_subtests"]
        assert row["cleanup_error"] is None
        assert "HTTP 502" in row["cleanup_error_warning"]

    def test_failures_cleanup_error_no_suite_log(self, runner, mock_client):
        self._session(mock_client)
        mock_client.download_logs.return_value = self._archive(
            {"console.host1.log": "x\n"}
        )
        env = _parse_output(runner.invoke(
            main, ["--envelope", "failures", SID_1, "--cleanup-error"]
        ))
        [row] = env["data"]["failed_suites"][0]["failed_subtests"]
        assert row["cleanup_error"] is None
        assert "no suite_log" in row["cleanup_error_warning"]

    def test_subtests_notes_a_failed_test_cleanup(self, runner, mock_client):
        mock_client.get_test_set.return_value = {
            "id": TSID_1, "test_set_script_id": "sc", "status": "FAIL",
        }
        mock_client.get_test_set_script.return_value = {"name": "sanityn"}
        mock_client.get_subtests.return_value = [
            {"id": "a", "sub_test_script_id": "st", "status": "TIMEOUT"},
        ]
        mock_client.resolve_subtest_names.return_value = {"st": "test_cleanup"}
        env = _parse_output(runner.invoke(main, ["--envelope", "subtests", TSID_1, "--all"]))
        [item] = env["data"]["subtests"]
        assert f"maloo logs {TSID_1}" in item["note"]
        assert "sanityn.suite_log" in item["note"]

    def test_subtests_does_not_note_a_passed_test_cleanup(self, runner, mock_client):
        mock_client.get_test_set.return_value = {
            "id": TSID_1, "test_set_script_id": "sc", "status": "PASS",
        }
        mock_client.get_test_set_script.return_value = {"name": "sanityn"}
        mock_client.get_subtests.return_value = [
            {"id": "a", "sub_test_script_id": "st", "status": "PASS"},
        ]
        mock_client.resolve_subtest_names.return_value = {"st": "test_cleanup"}
        env = _parse_output(runner.invoke(main, ["--envelope", "subtests", TSID_1, "--all"]))
        assert "note" not in env["data"]["subtests"][0]


# -- subtests command --


class TestSubtests:
    def _setup_subtests(self, mock_client):
        """Common setup for subtests tests."""
        mock_client.get_test_set.return_value = {
            "id": TSID_1,
            "test_set_script_id": "sc-1",
            "status": "FAIL",
        }
        mock_client.get_test_set_script.return_value = {
            "id": "sc-1",
            "name": "sanity",
        }
        mock_client.get_subtests.return_value = [
            {
                "id": "sub-id-1",
                "sub_test_script_id": "sub-1",
                "status": "PASS",
                "error": "",
                "duration": 10,
                "return_code": 0,
                "order": 0,
            },
            {
                "id": "sub-id-2",
                "sub_test_script_id": "sub-2",
                "status": "FAIL",
                "error": "oops",
                "duration": 5,
                "return_code": 1,
                "order": 1,
            },
        ]
        mock_client.resolve_subtest_names.return_value = {
            "sub-1": "test_1a",
            "sub-2": "test_1b",
        }

    def test_subtests_defaults_to_fail(self, runner, mock_client):
        """Default (no flags) should show only FAIL subtests."""
        self._setup_subtests(mock_client)
        result = runner.invoke(main, ["--envelope", "subtests", TSID_1])
        env = _parse_output(result)
        assert env["ok"] is True
        assert env["data"]["suite"] == "sanity"
        assert env["data"]["total"] == 2
        assert env["data"]["shown"] == 1
        assert env["data"]["filter"] == "FAIL"
        assert env["data"]["subtests"][0]["name"] == "test_1b"

    def test_subtests_carry_their_ids(self, runner, mock_client):
        """link-bug --type SubTest needs one, and subtests is where it is."""
        self._setup_subtests(mock_client)
        result = runner.invoke(main, ["--envelope", "subtests", TSID_1, "--all"])
        env = _parse_output(result)
        assert [s["id"] for s in env["data"]["subtests"]] == ["sub-id-1", "sub-id-2"]

    def test_subtests_all_flag(self, runner, mock_client):
        """--all should show all subtests regardless of status."""
        self._setup_subtests(mock_client)
        result = runner.invoke(main, ["--envelope", "subtests", TSID_1, "--all"])
        env = _parse_output(result)
        assert env["data"]["shown"] == 2
        assert env["data"]["filter"] is None

    def test_subtests_status_filter(self, runner, mock_client):
        """Explicit --status filter should work."""
        self._setup_subtests(mock_client)
        result = runner.invoke(main, ["--envelope", "subtests", TSID_1, "--status", "PASS"])
        env = _parse_output(result)
        assert env["data"]["shown"] == 1
        assert env["data"]["subtests"][0]["name"] == "test_1a"
        assert env["data"]["filter"] == "PASS"

    def test_subtests_all_overrides_status(self, runner, mock_client):
        """--all should override --status."""
        self._setup_subtests(mock_client)
        result = runner.invoke(main, ["--envelope", "subtests", TSID_1, "--all", "--status", "PASS"])
        env = _parse_output(result)
        assert env["data"]["shown"] == 2
        assert env["data"]["filter"] is None


# -- session and test set ids given to the wrong command --


def _session_ids(client, sessions):
    """Make get_session know only the session ids in SESSIONS."""
    client.get_session.side_effect = lambda sid: (
        {"id": sid, "test_name": "t"} if sid in sessions else None
    )


class TestIdKinds:
    """Agents give a test set id to `maloo session`, and a session id to
    the commands that take a test set id."""

    def test_session_resolves_a_test_set_id(self, runner, mock_client):
        _session_ids(mock_client, {SID_1})
        mock_client.get_test_set.return_value = {
            "id": TSID_1, "test_session_id": SID_1, "status": "FAIL",
        }
        mock_client.get_test_sets.return_value = []
        env = _parse_output(runner.invoke(main, ["--envelope", "session", TSID_1]))
        assert env["data"]["session_id"] == SID_1
        assert env["data"]["resolved_from"] == {
            "id_kind": "test_set", "test_set_id": TSID_1, "session_id": SID_1,
        }
        mock_client.get_test_sets.assert_called_once_with(SID_1)

    def test_session_id_output_has_no_resolved_from(self, runner, mock_client):
        _session_ids(mock_client, {SID_1})
        mock_client.get_test_sets.return_value = []
        env = _parse_output(runner.invoke(main, ["--envelope", "session", SID_1]))
        assert "resolved_from" not in env["data"]
        mock_client.get_test_set.assert_not_called()

    def test_session_neither_kind_is_not_found(self, runner, mock_client):
        mock_client.get_test_set.return_value = None
        result = runner.invoke(main, ["session", SID_3])
        assert result.exit_code == 3
        err = json.loads(result.output)
        assert err["code"] == "NOT_FOUND"
        assert err["message"] == (
            f"{SID_3} is neither a test session nor a test set"
        )

    def test_failures_resolves_a_test_set_id(self, runner, mock_client):
        _session_ids(mock_client, {SID_1})
        mock_client.get_test_set.return_value = {"test_session_id": SID_1}
        mock_client.get_test_sets.return_value = []
        env = _parse_output(runner.invoke(main, ["--envelope", "failures", TSID_1]))
        assert env["data"]["session_id"] == SID_1
        assert env["data"]["resolved_from"]["test_set_id"] == TSID_1

    def test_subtests_refuses_a_session_id(self, runner, mock_client):
        _session_ids(mock_client, {SID_1})
        mock_client.get_test_set.return_value = None
        result = runner.invoke(main, ["subtests", SID_1])
        assert result.exit_code == 4
        err = json.loads(result.output)
        assert err["code"] == "INVALID_INPUT"
        assert f"{SID_1} is a test session id, not a test set id" in err["message"]
        assert f"maloo session {SID_1}" in err["message"]
        mock_client.get_subtests.assert_not_called()

    def test_subtests_unknown_id_keeps_not_found(self, runner, mock_client):
        mock_client.get_test_set.return_value = None
        result = runner.invoke(main, ["subtests", SID_3])
        assert result.exit_code == 3
        assert json.loads(result.output)["code"] == "NOT_FOUND"

    def test_logs_names_a_session_id(self, runner, mock_client):
        _session_ids(mock_client, {SID_1})
        mock_client.download_logs.side_effect = Exception("404 Not Found")
        result = runner.invoke(main, ["logs", SID_1])
        assert result.exit_code == 4
        message = json.loads(result.output)["message"]
        assert "is a test session id" in message
        assert f"maloo logs --session {SID_1}" in message

    def test_logs_other_failure_keeps_download_failed(self, runner, mock_client):
        mock_client.download_logs.side_effect = Exception("404 Not Found")
        result = runner.invoke(main, ["logs", TSID_1])
        assert json.loads(result.output)["code"] == "DOWNLOAD_FAILED"

    def test_link_bug_refuses_a_session_id_before_writing(self, runner, mock_client):
        _session_ids(mock_client, {SID_1})
        result = runner.invoke(main, ["link-bug", SID_1, "LU-1"])
        assert result.exit_code == 4
        assert "is a test session id" in json.loads(result.output)["message"]
        mock_client.create_bug_link.assert_not_called()

    def test_raise_bug_refuses_a_session_id_before_writing(self, runner, mock_client):
        _session_ids(mock_client, {SID_1})
        result = runner.invoke(main, ["raise-bug", SID_1])
        assert result.exit_code == 4
        mock_client.raise_bug.assert_not_called()

    def test_reject_bug_names_a_session_id(self, runner, mock_client):
        _session_ids(mock_client, {SID_1})
        mock_client.get_bug_links.return_value = []
        result = runner.invoke(main, ["reject-bug", SID_1, "LU-1"])
        assert result.exit_code == 4
        assert "is a test session id" in json.loads(result.output)["message"]
        mock_client.review_bug_link.assert_not_called()


# -- review command --


class TestReview:
    def test_review_found_with_explicit_commit(self, runner, mock_client):
        """--commit skips auto-resolution and queries that revision directly."""
        mock_client.find_sessions_by_commit.return_value = [
            {
                "id": SID_1,
                "test_group": "full",
                "test_name": "lustre-master--full--1.10",
                "test_host": "host1",
                "submission": "2026-01-15T10:00:00.000Z",
                "enforcing": True,
                "test_sets_passed_count": 5,
                "test_sets_failed_count": 0,
                "test_sets_count": 5,
                "duration": 3600,
            },
        ]

        result = runner.invoke(
            main, ["--envelope", "review", "54321", "--commit", "a" * 40]
        )
        env = _parse_output(result)
        assert env["ok"] is True
        assert env["data"]["review_id"] == 54321
        assert env["data"]["commit"] == "a" * 40
        assert env["data"]["session_count"] == 1
        mock_client.find_sessions_by_commit.assert_called_once_with("a" * 40)

    def test_review_found_auto_resolves_commit(self, runner, mock_client):
        """Without --commit, the current patchset's revision is resolved
        automatically via Gerrit's REST API."""
        mock_client.find_sessions_by_commit.return_value = [
            {
                "id": SID_1,
                "test_group": "full",
                "test_sets_passed_count": 1,
                "test_sets_failed_count": 0,
                "test_sets_count": 1,
            },
        ]
        with patch(
            "maloo_tool.cli.get_patchset_revisions", return_value=({6: "b" * 40, 7: "c" * 40}, 7)
        ) as resolve_mock:
            result = runner.invoke(main, ["--envelope", "review", "54321"])
        env = _parse_output(result)
        assert env["ok"] is True
        assert env["data"]["commit"] == "c" * 40
        assert env["data"]["patch"] == 7
        assert env["data"]["session_count"] == 1
        resolve_mock.assert_called_once_with(54321)
        mock_client.find_sessions_by_commit.assert_called_once_with("c" * 40)

    def test_review_not_found(self, runner, mock_client):
        mock_client.find_sessions_by_commit.return_value = []
        result = runner.invoke(
            main, ["--envelope", "review", "99999", "--commit", "b" * 40]
        )
        env = _parse_output(result)
        assert env["ok"] is True
        assert env["data"]["sessions"] == []

    def test_review_unresolvable_reports_resolve_failed(self, runner, mock_client):
        """When the patchset can't be resolved to a commit, say so instead
        of falling back to an unfiltered (and previously unbounded) scan."""
        with patch(
            "maloo_tool.cli.get_patchset_revisions",
            side_effect=GerritLookupError("Gerrit returned HTTP 404"),
        ):
            result = runner.invoke(main, ["--envelope", "review", "54321"])
        assert result.exit_code == 1
        env = json.loads(result.output)
        assert env["ok"] is False
        assert env["error"]["code"] == "RESOLVE_FAILED"
        mock_client.find_sessions_by_commit.assert_not_called()

    def test_review_api_error(self, runner, mock_client):
        mock_client.find_sessions_by_commit.side_effect = RuntimeError("boom")
        with patch("maloo_tool.cli.get_patchset_revisions", return_value=({1: "c" * 40}, 1)):
            result = runner.invoke(main, ["--envelope", "review", "54321"])
        env = json.loads(result.output)
        assert env["ok"] is False
        assert env["error"]["code"] == "API_ERROR"

    def test_review_specific_patch(self, runner, mock_client):
        mock_client.find_sessions_by_commit.return_value = []
        with patch("maloo_tool.cli.get_patchset_revisions", return_value=({1: "a" * 40, 2: "b" * 40}, 2)):
            result = runner.invoke(
                main, ["--envelope", "review", "54321", "--patch", "1"]
            )
        env = _parse_output(result)
        assert env["data"]["patch"] == 1
        mock_client.find_sessions_by_commit.assert_called_once_with("a" * 40)

    def test_review_missing_patch_reports_resolve_failed(
        self, runner, mock_client
    ):
        with patch("maloo_tool.cli.get_patchset_revisions", return_value=({1: "a" * 40}, 1)):
            result = runner.invoke(
                main, ["--envelope", "review", "54321", "--patch", "5"]
            )
        env = json.loads(result.output)
        assert env["error"]["code"] == "RESOLVE_FAILED"
        assert "no patchset 5" in env["error"]["message"]
        mock_client.find_sessions_by_commit.assert_not_called()

    def test_review_all_patchsets(self, runner, mock_client):
        session = {
            "id": SID_1,
            "test_group": "full",
            "test_sets_passed_count": 1,
            "test_sets_failed_count": 0,
            "test_sets_count": 1,
        }
        mock_client.find_sessions_by_commit.return_value = [session]
        with patch(
            "maloo_tool.cli.get_patchset_revisions", return_value=({1: "d" * 40, 2: "e" * 40}, 2)
        ):
            result = runner.invoke(
                main, ["--envelope", "review", "54321", "--all-patchsets"]
            )
        env = _parse_output(result)
        assert env["ok"] is True
        # Deduplicated across the (mocked) 2 patchsets queried.
        assert env["data"]["session_count"] == 1
        assert mock_client.find_sessions_by_commit.call_count == 2

# -- bugs command --


SUBTEST_1 = "ac9e298f-e265-48b9-9921-4246e6c1eddb"


def _maloo_link(attached_to, jira, valid):
    """A bug link as Maloo's API returns it: ``id`` is what it is attached to."""
    return {
        "id": attached_to, "jira": jira, "summary": f"{jira} summary",
        "status": "Open", "valid": valid,
    }


class TestBugs:
    def _links(self, mock_client, direct, with_children):
        """Answer the plain query with ``direct``, related=true with the rest."""
        def get_bug_links(buggable_id, related=False):
            return list(with_children if related else direct)

        mock_client.get_bug_links.side_effect = get_bug_links
        mock_client.get_subtest.side_effect = None
        mock_client.get_subtest.return_value = {
            "id": SUBTEST_1, "sub_test_script_id": "script-np",
        }
        mock_client.get_sub_test_script.return_value = {"name": "node-provisioning"}
        mock_client.get_session.return_value = None

    def test_links_on_the_set_itself(self, runner, mock_client):
        link = _maloo_link(TSID_1, "LU-16301", True)
        self._links(mock_client, [link], [link])
        env = _parse_output(runner.invoke(main, ["--envelope", "bugs", TSID_1]))
        assert env["data"]["count"] == 1
        [item] = env["data"]["bug_links"]
        assert (item["ticket"], item["state"], item["buggable_id"], item["subtest"]) == (
            "LU-16301", "accepted", TSID_1, None,
        )

    def test_links_on_a_child_subtest_are_found(self, runner, mock_client):
        """Maloo auto-links DCO tickets to the failed subtest, not the set:
        a bare query on the set answered count 0 for exactly those."""
        self._links(mock_client, [], [
            _maloo_link(SUBTEST_1, "DCO-11631", True),
            _maloo_link(SUBTEST_1, "DCO-11677", None),
        ])
        env = _parse_output(runner.invoke(main, ["--envelope", "bugs", TSID_1]))
        assert env["data"]["count"] == 2
        assert [
            (i["ticket"], i["state"], i["buggable_id"], i["subtest"])
            for i in env["data"]["bug_links"]
        ] == [
            ("DCO-11631", "accepted", SUBTEST_1, "node-provisioning"),
            ("DCO-11677", "pending", SUBTEST_1, "node-provisioning"),
        ]
        # One lookup per subtest, however many links it carries.
        mock_client.get_subtest.assert_called_once_with(SUBTEST_1)

    def test_a_link_seen_both_ways_is_listed_once(self, runner, mock_client):
        link = _maloo_link(TSID_1, "LU-16301", True)
        child = _maloo_link(SUBTEST_1, "DCO-11631", True)
        self._links(mock_client, [link], [link, child])
        env = _parse_output(runner.invoke(main, ["--envelope", "bugs", TSID_1]))
        assert [i["ticket"] for i in env["data"]["bug_links"]] == ["LU-16301", "DCO-11631"]

    def test_a_link_maloo_repeats_is_listed_once(self, runner, mock_client):
        child = _maloo_link(SUBTEST_1, "LU-18361", True)
        self._links(mock_client, [], [child, dict(child)])
        env = _parse_output(runner.invoke(main, ["--envelope", "bugs", TSID_1]))
        assert env["data"]["count"] == 1

    def test_one_ticket_in_two_states_is_two_links(self, runner, mock_client):
        self._links(mock_client, [], [
            _maloo_link(SUBTEST_1, "LU-18361", True),
            _maloo_link(SUBTEST_1, "LU-18361", None),
        ])
        env = _parse_output(runner.invoke(main, ["--envelope", "bugs", TSID_1]))
        assert [i["state"] for i in env["data"]["bug_links"]] == ["accepted", "pending"]

    def test_direct_only(self, runner, mock_client):
        self._links(mock_client, [], [_maloo_link(SUBTEST_1, "DCO-11631", True)])
        env = _parse_output(
            runner.invoke(main, ["--envelope", "bugs", TSID_1, "--direct-only"])
        )
        assert env["data"]["count"] == 0

    def test_related_is_still_accepted(self, runner, mock_client):
        self._links(mock_client, [], [_maloo_link(SUBTEST_1, "DCO-11631", True)])
        env = _parse_output(
            runner.invoke(main, ["--envelope", "bugs", TSID_1, "--related"])
        )
        assert env["data"]["count"] == 1

    def test_a_rejected_link_says_so(self, runner, mock_client):
        self._links(mock_client, [_maloo_link(TSID_1, "LU-1", False)], [])
        env = _parse_output(runner.invoke(main, ["--envelope", "bugs", TSID_1]))
        assert env["data"]["bug_links"][0]["state"] == "rejected"

    def test_bugs_empty(self, runner, mock_client):
        self._links(mock_client, [], [])
        env = _parse_output(runner.invoke(main, ["--envelope", "bugs", TSID_1]))
        assert env["data"]["count"] == 0

    def test_a_session_id_is_refused_rather_than_answered_empty(self, runner, mock_client):
        """A link made on a test set read back through its session's id came
        back count 0, which looked like the link had silently failed."""
        self._links(mock_client, [], [])
        mock_client.get_session.return_value = {"id": SID_1}
        result = runner.invoke(main, ["--envelope", "bugs", SID_1])
        assert result.exit_code != 0
        env = json.loads(result.output)
        assert env["ok"] is False
        assert "is a test session id" in env["error"]["message"]
        assert f"maloo failures {SID_1}" in env["error"]["message"]


# -- link-bug command --


class TestLinkBug:
    def test_link_bug_success(self, runner, mock_client):
        mock_client.create_bug_link.return_value = "OK"
        mock_client.get_bug_links.return_value = [
            _maloo_link(TSID_1, "LU-12345", True),
        ]
        result = runner.invoke(main, ["--envelope", "link-bug", TSID_1, "LU-12345"])
        env = _parse_output(result)
        assert env["ok"] is True
        assert env["data"]["bug"] == "LU-12345"
        assert env["data"]["state"] == "accepted"
        mock_client.get_bug_links.assert_called_once_with(TSID_1)

    def test_link_bug_error(self, runner, mock_client):
        mock_client.create_bug_link.return_value = "ERROR: bug not found"
        result = runner.invoke(main, ["--envelope", "link-bug", TSID_1, "LU-99999"])
        env = json.loads(result.output)
        assert env["ok"] is False
        assert result.exit_code != 0
        mock_client.get_bug_links.assert_not_called()

    def test_an_existing_pending_link_is_accepted(self, runner, mock_client):
        """Maloo answers OK to --state accepted and leaves its auto-link
        pending; only the web UI's Accept changes it."""
        mock_client.create_bug_link.return_value = "OK"
        mock_client.get_bug_links.side_effect = [
            [_maloo_link(SUBTEST_1, "LU-16932", None)],
            [_maloo_link(SUBTEST_1, "LU-16932", True)],
        ]
        mock_client.review_bug_link.return_value = "ref-1"
        env = _parse_output(runner.invoke(main, [
            "--envelope", "link-bug", SUBTEST_1, "LU-16932", "--type", "SubTest",
        ]))
        assert env["data"]["state"] == "accepted"
        assert env["data"]["previous_state"] == "pending"
        assert env["data"]["bug_reference_id"] == "ref-1"
        mock_client.review_bug_link.assert_called_once_with(
            "SubTest", SUBTEST_1, "LU-16932", "Accepted",
        )

    def test_a_link_already_accepted_is_left_alone(self, runner, mock_client):
        mock_client.create_bug_link.return_value = "OK"
        mock_client.get_bug_links.return_value = [
            _maloo_link(TSID_1, "LU-12345", True),
        ]
        env = _parse_output(
            runner.invoke(main, ["--envelope", "link-bug", TSID_1, "LU-12345"])
        )
        assert "previous_state" not in env["data"]
        mock_client.review_bug_link.assert_not_called()

    def test_a_failed_accept_is_an_error(self, runner, mock_client):
        mock_client.create_bug_link.return_value = "OK"
        mock_client.get_bug_links.return_value = [
            _maloo_link(SUBTEST_1, "LU-16932", None),
        ]
        mock_client.review_bug_link.side_effect = LookupError("no Accept here")
        result = runner.invoke(main, [
            "--envelope", "link-bug", SUBTEST_1, "LU-16932", "--type", "SubTest",
        ])
        assert result.exit_code != 0
        env = json.loads(result.output)
        assert env["error"]["code"] == "LINK_ACCEPT_FAILED"
        assert "no Accept here" in env["error"]["message"]
        assert env["error"]["details"]["stored_states"] == ["pending"]

    def test_an_accept_that_does_not_stick_is_an_error(self, runner, mock_client):
        mock_client.create_bug_link.return_value = "OK"
        mock_client.get_bug_links.return_value = [
            _maloo_link(SUBTEST_1, "LU-16932", None),
        ]
        mock_client.review_bug_link.return_value = "ref-1"
        result = runner.invoke(main, [
            "--envelope", "link-bug", SUBTEST_1, "LU-16932", "--type", "SubTest",
        ])
        assert result.exit_code != 0
        env = json.loads(result.output)
        assert env["error"]["code"] == "LINK_ACCEPT_FAILED"
        assert "reads back as pending" in env["error"]["message"]

    def test_a_read_back_failing_after_the_accept_is_unconfirmed(
        self, runner, mock_client
    ):
        mock_client.create_bug_link.return_value = "OK"
        mock_client.get_bug_links.side_effect = [
            [_maloo_link(SUBTEST_1, "LU-16932", None)],
            Exception("read timed out"),
        ]
        mock_client.review_bug_link.return_value = "ref-1"
        env = _parse_output(runner.invoke(main, [
            "--envelope", "link-bug", SUBTEST_1, "LU-16932", "--type", "SubTest",
        ]))
        assert env["data"]["state"] is None
        assert env["data"]["previous_state"] == "pending"
        assert "unconfirmed" in env["data"]["warning"]

    def test_a_rejected_link_is_not_overridden(self, runner, mock_client):
        mock_client.create_bug_link.return_value = "OK"
        mock_client.get_bug_links.return_value = [
            _maloo_link(SUBTEST_1, "LU-16932", False),
        ]
        result = runner.invoke(main, [
            "--envelope", "link-bug", SUBTEST_1, "LU-16932", "--type", "SubTest",
        ])
        assert result.exit_code != 0
        env = json.loads(result.output)
        assert env["error"]["code"] == "LINK_STATE_MISMATCH"
        assert "is rejected, not accepted" in env["error"]["message"]
        assert "maloo reject-bug" in env["error"]["message"]
        mock_client.review_bug_link.assert_not_called()

    def test_an_accepted_link_is_not_made_pending(self, runner, mock_client):
        mock_client.create_bug_link.return_value = "OK"
        mock_client.get_bug_links.return_value = [
            _maloo_link(TSID_1, "LU-12345", True),
        ]
        result = runner.invoke(main, [
            "--envelope", "link-bug", TSID_1, "LU-12345", "--state", "pending",
        ])
        env = json.loads(result.output)
        assert env["error"]["code"] == "LINK_STATE_MISMATCH"
        mock_client.review_bug_link.assert_not_called()

    def test_only_the_named_ticket_on_the_named_target_counts(
        self, runner, mock_client
    ):
        mock_client.create_bug_link.return_value = "OK"
        mock_client.get_bug_links.return_value = [
            _maloo_link(TSID_1, "LU-1", True),
            _maloo_link(SUBTEST_1, "LU-12345", True),
            _maloo_link(TSID_1, "LU-12345", False),
        ]
        result = runner.invoke(main, ["--envelope", "link-bug", TSID_1, "LU-12345"])
        env = json.loads(result.output)
        assert env["error"]["code"] == "LINK_STATE_MISMATCH"
        assert env["error"]["details"]["stored_states"] == ["rejected"]

    def test_the_requested_state_among_several_is_success(
        self, runner, mock_client
    ):
        mock_client.create_bug_link.return_value = "OK"
        mock_client.get_bug_links.return_value = [
            _maloo_link(TSID_1, "lu-12345", None),
            _maloo_link(TSID_1, "LU-12345", True),
        ]
        env = _parse_output(
            runner.invoke(main, ["--envelope", "link-bug", TSID_1, "LU-12345"])
        )
        assert env["data"]["state"] == "accepted"

    def test_ok_with_no_link_stored_is_an_error(self, runner, mock_client):
        mock_client.create_bug_link.return_value = "OK"
        mock_client.get_bug_links.return_value = []
        result = runner.invoke(main, ["--envelope", "link-bug", TSID_1, "LU-12345"])
        assert result.exit_code != 0
        env = json.loads(result.output)
        assert env["error"]["code"] == "LINK_NOT_STORED"

    def test_a_failed_read_back_does_not_claim_the_state(
        self, runner, mock_client
    ):
        mock_client.create_bug_link.return_value = "OK"
        mock_client.get_bug_links.side_effect = Exception("read timed out")
        env = _parse_output(
            runner.invoke(main, ["--envelope", "link-bug", TSID_1, "LU-12345"])
        )
        assert env["data"]["success"] is True
        assert env["data"]["state"] is None
        assert env["data"]["requested_state"] == "accepted"
        assert "read timed out" in env["data"]["warning"]
        assert "unconfirmed" in env["data"]["warning"]


# -- reject-bug command --


class TestRejectBug:
    def test_an_accepted_link_is_rejected(self, runner, mock_client):
        """A wrong link made by mistake is taken back the way the web UI
        does it: Maloo has no delete."""
        mock_client.get_bug_links.side_effect = [
            [_maloo_link(SUBTEST_1, "LU-9", True)],
            [_maloo_link(SUBTEST_1, "LU-9", False)],
        ]
        mock_client.review_bug_link.return_value = "ref-9"
        env = _parse_output(runner.invoke(main, [
            "--envelope", "reject-bug", SUBTEST_1, "LU-9", "--type", "SubTest",
        ]))
        assert env["data"]["state"] == "rejected"
        assert env["data"]["previous_state"] == "accepted"
        assert env["data"]["bug_reference_id"] == "ref-9"
        mock_client.review_bug_link.assert_called_once_with(
            "SubTest", SUBTEST_1, "LU-9", "Rejected",
        )

    def test_reset_makes_a_link_pending(self, runner, mock_client):
        mock_client.get_bug_links.side_effect = [
            [_maloo_link(TSID_1, "LU-12345", True)],
            [_maloo_link(TSID_1, "LU-12345", None)],
        ]
        mock_client.review_bug_link.return_value = "ref-1"
        env = _parse_output(runner.invoke(main, [
            "--envelope", "reject-bug", TSID_1, "LU-12345", "--reset",
        ]))
        assert env["data"]["state"] == "pending"
        mock_client.review_bug_link.assert_called_once_with(
            "TestSet", TSID_1, "LU-12345", "Pending",
        )

    def test_a_link_already_rejected_is_left_alone(self, runner, mock_client):
        mock_client.get_bug_links.return_value = [_maloo_link(TSID_1, "LU-9", False)]
        env = _parse_output(runner.invoke(main, ["--envelope", "reject-bug", TSID_1, "LU-9"]))
        assert env["data"]["state"] == "rejected"
        mock_client.review_bug_link.assert_not_called()

    def test_no_such_link_is_an_error(self, runner, mock_client):
        mock_client.get_bug_links.return_value = [_maloo_link(TSID_1, "LU-1", True)]
        result = runner.invoke(main, ["--envelope", "reject-bug", TSID_1, "LU-9"])
        assert result.exit_code != 0
        assert json.loads(result.output)["error"]["code"] == "LINK_NOT_STORED"
        mock_client.review_bug_link.assert_not_called()

    def test_a_change_that_does_not_stick_is_an_error(self, runner, mock_client):
        mock_client.get_bug_links.return_value = [_maloo_link(TSID_1, "LU-9", True)]
        mock_client.review_bug_link.return_value = "ref-9"
        result = runner.invoke(main, ["--envelope", "reject-bug", TSID_1, "LU-9"])
        assert result.exit_code != 0
        env = json.loads(result.output)
        assert env["error"]["code"] == "LINK_REVIEW_FAILED"
        assert "reads back as accepted" in env["error"]["message"]

    def test_a_failed_change_is_an_error(self, runner, mock_client):
        mock_client.get_bug_links.return_value = [_maloo_link(TSID_1, "LU-9", True)]
        mock_client.review_bug_link.side_effect = LookupError("no Reject here")
        result = runner.invoke(main, ["--envelope", "reject-bug", TSID_1, "LU-9"])
        assert result.exit_code != 0
        env = json.loads(result.output)
        assert env["error"]["code"] == "LINK_REVIEW_FAILED"
        assert "no Reject here" in env["error"]["message"]


# -- sessions command --


class TestSessions:
    def test_sessions_by_branch(self, runner, mock_client):
        mock_client.get_sessions.return_value = [
            {
                "id": SID_1,
                "test_group": "full",
                "test_name": "lustre-master--full--1.10",
                "test_host": "host1",
                "submission": "2026-02-15T10:00:00.000Z",
                "enforcing": True,
                "test_sets_passed_count": 5,
                "test_sets_failed_count": 1,
                "test_sets_aborted_count": 0,
                "test_sets_count": 6,
                "duration": 3600,
                "trigger_job": "lustre-master",
            },
            {
                "id": SID_2,
                "test_group": "full",
                "test_name": "lustre-master--full--1.11",
                "test_host": "host2",
                "submission": "2026-02-14T10:00:00.000Z",
                "enforcing": True,
                "test_sets_passed_count": 6,
                "test_sets_failed_count": 0,
                "test_sets_aborted_count": 0,
                "test_sets_count": 6,
                "duration": 3400,
                "trigger_job": "lustre-master",
            },
        ]

        result = runner.invoke(main, ["--envelope", "sessions", "--branch", "lustre-master"])
        env = _parse_output(result)
        assert env["ok"] is True
        assert env["data"]["count"] == 2
        assert env["data"]["filters"]["branch"] == "lustre-master"
        assert env["data"]["sessions"][0]["trigger_job"] == "lustre-master"

    def test_sessions_failed_filter(self, runner, mock_client):
        mock_client.get_sessions.return_value = []
        result = runner.invoke(main, ["--envelope", "sessions", "--branch", "lustre-master", "--failed"])
        env = _parse_output(result)
        assert env["ok"] is True
        assert env["data"]["filters"]["failed_only"] is True

    def test_sessions_passes_params(self, runner, mock_client):
        """Verify that filter params are passed correctly to the client."""
        mock_client.get_sessions.return_value = []
        runner.invoke(main, [
            "sessions", "--branch", "lustre-master",
            "--host", "onyx-1", "--failed", "--limit", "5",
        ])
        call_args = mock_client.get_sessions.call_args
        params = call_args[0][0]
        assert params["trigger_job"] == "lustre-master"
        assert params["test_host"] == "onyx-1"
        assert params["test_sets_failed"] == "true"
        # max_records passed as keyword arg
        assert call_args[1]["max_records"] == 5


# -- test-history command --

STATS_OK = {"sessions_scanned": 30, "sessions_with_suite": 30}
STATS_NONE = {"sessions_scanned": 40, "sessions_with_suite": 0}


class TestTestHistory:
    HISTORY_DATA = [
        {
            "session_id": SID_1,
            "submission": "2026-02-10T10:00:00.000Z",
            "test_host": "host1",
            "test_name": "lustre-master--full--1.10",
            "suite": "sanity",
            "status": "PASS",
            "error": "",
            "duration": 30,
            "test_set_id": TSID_1,
        },
        {
            "session_id": SID_2,
            "submission": "2026-02-12T10:00:00.000Z",
            "test_host": "host2",
            "test_name": "lustre-master--full--1.11",
            "suite": "sanity",
            "status": "FAIL",
            "error": "assertion failed",
            "duration": 25,
            "test_set_id": TSID_2,
        },
        {
            "session_id": SID_3,
            "submission": "2026-02-14T10:00:00.000Z",
            "test_host": "host1",
            "test_name": "lustre-master--full--1.12",
            "suite": "sanity",
            "status": "PASS",
            "error": "",
            "duration": 28,
            "test_set_id": TSID_1,
        },
    ]

    def test_history_defaults_to_failures_only(self, runner, mock_client):
        """Default should show summary for all, but history only for failures."""
        mock_client.get_test_history.return_value = (
            self.HISTORY_DATA, "sanity", STATS_OK)
        result = runner.invoke(main, ["--envelope", "test-history", "test_39b"])
        env = _parse_output(result)
        assert env["ok"] is True
        assert env["data"]["test_name"] == "test_39b"
        assert env["data"]["occurrences"] == 3
        assert env["data"]["summary"]["pass"] == 2
        assert env["data"]["summary"]["fail"] == 1
        assert env["data"]["summary"]["fail_rate_pct"] == pytest.approx(33.3, abs=0.1)
        # History should only contain the failure entry
        assert len(env["data"]["history"]) == 1
        assert env["data"]["history"][0]["status"] == "FAIL"

    def test_history_names_the_review(self, runner, mock_client):
        """Each entry says which Gerrit change its session tested."""
        mock_client.get_test_history.return_value = (
            self.HISTORY_DATA, "sanity", STATS_OK)
        review = {"change": 69111, "patchset": 3, "commit": "f4d6f2",
                  "project": "fs/lustre-release", "branch": "master"}
        mock_client.get_session_review.return_value = review
        result = runner.invoke(main, ["--envelope", "test-history", "test_39b"])
        env = _parse_output(result)
        assert env["data"]["history"][0]["review"] == review
        # Looked up only for the entries shown, not the whole history.
        assert mock_client.get_session_review.call_count == 1

    def test_history_all_flag(self, runner, mock_client):
        """--all should show all history entries."""
        mock_client.get_test_history.return_value = (
            self.HISTORY_DATA, "sanity", STATS_OK)
        result = runner.invoke(main, ["--envelope", "test-history", "test_39b", "--all"])
        env = _parse_output(result)
        assert len(env["data"]["history"]) == 3

    def test_history_limit(self, runner, mock_client):
        """--limit should cap history entries."""
        many = self.HISTORY_DATA * 5  # 15 entries (5 failures)
        mock_client.get_test_history.return_value = (many, "sanity", STATS_OK)
        result = runner.invoke(main, ["--envelope", "test-history", "test_39b", "--all", "--limit", "3"])
        env = _parse_output(result)
        assert len(env["data"]["history"]) == 3

    def test_history_with_suite_filter(self, runner, mock_client):
        mock_client.get_test_history.return_value = ([], None, STATS_NONE)
        runner.invoke(main, [
            "test-history", "test_1b",
            "--suite", "replay-vbr",
            "--branch", "lustre-reviews", "--all",
        ])
        call_args = mock_client.get_test_history.call_args
        assert call_args[1]["test_name"] == "test_1b"
        assert call_args[1]["suite"] == "replay-vbr"
        assert call_args[1]["trigger_job"] == "lustre-reviews"

    def test_history_empty(self, runner, mock_client):
        mock_client.get_test_history.return_value = ([], None, STATS_NONE)
        result = runner.invoke(main, ["--envelope", "test-history", "test_nonexistent"])
        env = _parse_output(result)
        assert env["ok"] is True
        assert env["data"]["occurrences"] == 0
        # no data is not a clean record: a 0.0% rate would read as
        # "this test never fails" when the suite never ran
        assert env["data"]["summary"]["fail_rate_pct"] is None
        assert "no data" in env["data"]["warning"]

    def test_history_suite_absent_warns(self, runner, mock_client):
        """Suite missing from every scanned session must say so."""
        mock_client.get_test_history.return_value = ([], None, STATS_NONE)
        result = runner.invoke(main, [
            "--envelope", "test-history", "test_18e",
            "--suite", "sanity-lfsck", "--all",
        ])
        env = _parse_output(result)
        assert env["data"]["sessions_with_suite"] == 0
        assert env["data"]["sessions_scanned"] == 40
        assert "sanity-lfsck" in env["data"]["warning"]
        assert any("lustre-reviews" in a for a in env["next_actions"])

    def test_history_test_absent_but_suite_ran(self, runner, mock_client):
        """Suite ran but test never appeared -- a different message."""
        mock_client.get_test_history.return_value = (
            [], None, {"sessions_scanned": 30, "sessions_with_suite": 12})
        result = runner.invoke(main, [
            "--envelope", "test-history", "test_zzz", "--suite", "sanity",
            "--all",
        ])
        env = _parse_output(result)
        assert env["data"]["sessions_with_suite"] == 12
        assert "did not appear" in env["data"]["warning"]


# -- queue command --


class TestQueue:
    def test_queue_by_review(self, runner, mock_client):
        mock_client.get_test_queues.return_value = [
            {
                "id": "q-1",
                "job": "lustre-reviews",
                "buildno": 12345,
                "test_group": "full",
                "status": "Running",
                "instance": "Onyx Autotest",
                "review_id": 54321,
                "review_patch": 3,
            },
        ]

        with patch("maloo_tool.cli.get_patchset_revisions", return_value=({3: "abc123def456"}, 3)):
            result = runner.invoke(main, ["--envelope", "queue", "--review", "54321"])
        env = _parse_output(result)
        assert env["ok"] is True
        assert env["data"]["count"] == 1
        assert env["data"]["queue_entries"][0]["status"] == "Running"
        assert env["data"]["filters"]["review_id"] == "54321"

    def test_queue_by_status(self, runner, mock_client):
        mock_client.get_test_queues.return_value = []
        result = runner.invoke(main, ["--envelope", "queue", "--status", "Queued"])
        env = _parse_output(result)
        assert env["ok"] is True
        assert env["data"]["count"] == 0

    def test_queue_requires_filter(self, runner, mock_client):
        result = runner.invoke(main, ["--envelope", "queue"])
        env = json.loads(result.output)
        assert env["ok"] is False
        assert "filter" in env["error"]["message"].lower()


# -- top-failures command --


class TestTopFailures:
    def test_top_failures_basic(self, runner, mock_client):
        mock_client.get_top_failures.return_value = (
            [
                {
                    "test_name": "test_39b",
                    "suite": "sanity",
                    "count": 5,
                    "session_count": 3,
                    "statuses": {"CRASH": 5},
                    "error_sample": "crash during test",
                    "example_session_id": SID_1,
                    "example_test_set_id": TSID_1,
                },
                {
                    "test_name": "test_1b",
                    "suite": "replay-vbr",
                    "count": 3,
                    "session_count": 3,
                    "statuses": {"FAIL": 3},
                    "error_sample": "not evicted",
                    "example_session_id": SID_2,
                    "example_test_set_id": TSID_2,
                },
            ],
            10,
            10,
        )

        result = runner.invoke(main, ["--envelope", "top-failures", "lustre-master"])
        env = _parse_output(result)
        assert env["ok"] is True
        assert env["data"]["branch"] == "lustre-master"
        assert env["data"]["sessions_examined"] == 10
        assert len(env["data"]["top_failures"]) == 2
        assert env["data"]["top_failures"][0]["rank"] == 1
        assert env["data"]["top_failures"][0]["test_name"] == "test_39b"

    def test_top_failures_empty(self, runner, mock_client):
        mock_client.get_top_failures.return_value = ([], 0, 0)
        result = runner.invoke(main, ["--envelope", "top-failures"])
        env = _parse_output(result)
        assert env["ok"] is True
        assert env["data"]["top_failures"] == []


# -- retest command --


class TestRetest:
    def test_retest_success(self, runner, mock_client):
        mock_client.retest.return_value = "HTTP 200"
        result = runner.invoke(main, ["--envelope", "retest", SID_1, "LU-19487"])
        env = _parse_output(result)
        assert env["ok"] is True
        assert env["data"]["session_id"] == SID_1
        assert env["data"]["bug_id"] == "LU-19487"


# -- prioritize command --


class TestPrioritize:
    def _result(self, **kw):
        result = {"job": "lustre-reviews", "buildno": 134303, "idx": None,
                  "scope": "build", "sent": True}
        result.update(kw)
        return result

    def test_whole_build(self, runner, mock_client):
        mock_client.prioritize.return_value = self._result()
        result = runner.invoke(main, ["--envelope", "prioritize", "134303"])
        env = _parse_output(result)
        assert env["ok"] is True
        mock_client.prioritize.assert_called_once_with(
            job="lustre-reviews", buildno=134303, idx=None, dry_run=False)

    def test_session_and_branch(self, runner, mock_client):
        mock_client.prioritize.return_value = self._result(idx=7)
        result = runner.invoke(main, ["prioritize", "27341", "--idx", "7",
                                      "--branch", "b_es6_0"])
        assert result.exit_code == 0, result.output
        mock_client.prioritize.assert_called_once_with(
            job="lustre-b_es-reviews", buildno=27341, idx=7, dry_run=False)

    def test_dry_run_suggests_the_send(self, runner, mock_client):
        mock_client.prioritize.return_value = self._result(idx=41, sent=False)
        result = runner.invoke(main, ["--envelope", "prioritize", "134303",
                                      "--idx", "41", "--dry-run"])
        env = _parse_output(result)
        assert mock_client.prioritize.call_args[1]["dry_run"] is True
        assert any(a.startswith("maloo prioritize 134303 --idx 41 ")
                   for a in env["next_actions"])

    def test_not_offered_is_an_error(self, runner, mock_client):
        from maloo_tool.errors import ToolError
        mock_client.prioritize.side_effect = ToolError(
            "PRIORITIZE_NOT_OFFERED", "not offered", details={"sessions": 3})
        result = runner.invoke(main, ["prioritize", "134303", "--idx", "25"])
        assert result.exit_code == 1
        out = json.loads(result.output)
        assert out["code"] == "PRIORITIZE_NOT_OFFERED"

    def test_not_found_exit_code(self, runner, mock_client):
        from maloo_tool.errors import NotFoundError
        mock_client.prioritize.side_effect = NotFoundError(
            "QUEUE_ENTRY_NOT_FOUND", "no such session")
        result = runner.invoke(main, ["prioritize", "134303", "--idx", "999"])
        assert result.exit_code == 3

    def test_runtime_error_is_prioritize_failed(self, runner, mock_client):
        mock_client.prioritize.side_effect = RuntimeError("no CSRF token")
        result = runner.invoke(main, ["prioritize", "134303"])
        assert result.exit_code == 1
        assert json.loads(result.output)["code"] == "PRIORITIZE_FAILED"


# -- request-tests command --


class TestRequestTests:
    def _result(self, **kw):
        result = {"job": "lustre-reviews", "buildno": 134964, "sent": True}
        result.update(kw)
        return result

    def test_sends_the_lines(self, runner, mock_client):
        mock_client.request_tests.return_value = self._result()
        result = runner.invoke(main, [
            "--envelope", "request-tests", "134964",
            "testgroup=review-dne-selinux-ssk-part-2 testlist=sanity-sec"])
        env = _parse_output(result)
        assert env["ok"] is True
        mock_client.request_tests.assert_called_once_with(
            job="lustre-reviews", buildno=134964, dry_run=False,
            lines=["Test-Parameters: testgroup=review-dne-selinux-ssk-part-2 "
                   "testlist=sanity-sec"])

    def test_optional_and_branch(self, runner, mock_client):
        mock_client.request_tests.return_value = self._result()
        result = runner.invoke(main, [
            "request-tests", "31445", "testlist=sanity", "testlist=sanityn",
            "--optional", "--branch", "b_es7_0"])
        assert result.exit_code == 0, result.output
        kwargs = mock_client.request_tests.call_args[1]
        assert kwargs["job"] == "lustre-b_es-reviews"
        assert kwargs["lines"] == [
            "Test-Parameters: testlist=sanity signofftest=false",
            "Test-Parameters: testlist=sanityn signofftest=false",
        ]

    def test_dry_run_suggests_the_send(self, runner, mock_client):
        mock_client.request_tests.return_value = self._result(sent=False)
        result = runner.invoke(main, ["--envelope", "request-tests", "134964",
                                      "testlist=sanity", "--dry-run"])
        env = _parse_output(result)
        assert mock_client.request_tests.call_args[1]["dry_run"] is True
        assert env["next_actions"][0].startswith(
            'maloo request-tests 134964 "Test-Parameters: testlist=sanity" ')

    def test_refused_attribute_sends_nothing(self, runner, mock_client):
        result = runner.invoke(main, ["request-tests", "134964",
                                      "optional testlist=sanity"])
        assert result.exit_code == 4
        assert json.loads(result.output)["code"] == "INVALID_INPUT"
        mock_client.request_tests.assert_not_called()

    def test_needs_a_line(self, runner, mock_client):
        result = runner.invoke(main, ["request-tests", "134964"])
        assert result.exit_code != 0
        mock_client.request_tests.assert_not_called()

    def test_maloo_refusal(self, runner, mock_client):
        from maloo_tool.errors import ToolError
        mock_client.request_tests.side_effect = ToolError(
            "TEST_REQUEST_FAILED", "Maloo refused the request: not ready")
        result = runner.invoke(main, ["request-tests", "1", "testlist=sanity"])
        assert result.exit_code == 1
        assert json.loads(result.output)["code"] == "TEST_REQUEST_FAILED"

    def test_runtime_error_is_test_request_failed(self, runner, mock_client):
        mock_client.request_tests.side_effect = RuntimeError("no CSRF token")
        result = runner.invoke(main, ["request-tests", "134964",
                                      "testlist=sanity"])
        assert json.loads(result.output)["code"] == "TEST_REQUEST_FAILED"


# -- logs command --


class TestLogs:
    def test_logs_zip_archive(self, runner, mock_client):
        """Logs command should download and extract a zip archive."""
        import io
        import zipfile

        # Create a small zip in memory
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("console.log", "test output line 1\ntest output line 2\n")
        mock_client.download_logs.return_value = buf.getvalue()

        result = runner.invoke(main, ["--envelope", "logs", TSID_1, "--output-dir", "/tmp/test_maloo_logs_unit"])
        env = _parse_output(result)
        assert env["ok"] is True
        assert env["data"]["test_set_id"] == TSID_1
        assert len(env["data"]["files"]) >= 1

    def test_logs_test_logs_flag(self, runner, mock_client, tmp_path):
        """--test-logs adds per-test files, skips ones in the archive."""
        import io
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("console.n1.log", "x\n")
        mock_client.download_logs.return_value = buf.getvalue()
        mock_client.list_test_logs.return_value = [
            {"name": "console.n1.log", "id": "a"},
            {"name": "s.test_1.debug_log.n1.1.log", "id": "b"},
        ]
        mock_client.download_test_log.return_value = b"dk\n"

        result = runner.invoke(main, [
            "--envelope", "logs", TSID_1, "--test-logs",
            "--output-dir", str(tmp_path)])
        env = _parse_output(result)
        names = [f["name"] for f in env["data"]["files"]]
        assert names == ["console.n1.log", "s.test_1.debug_log.n1.1.log"]
        mock_client.download_test_log.assert_called_once_with("b")
        assert (tmp_path / "s.test_1.debug_log.n1.1.log").read_bytes() == b"dk\n"

    def test_logs_session_fetches_matching_session_logs(
            self, runner, mock_client, tmp_path):
        mock_client.list_session_logs.return_value = [
            {"name": "autotest_auster.log", "id": "a"},
            {"name": "autotest_execution.log", "id": "b"},
            {"name": "console.n1.log", "id": "c"},
        ]
        mock_client.download_test_log.side_effect = {
            "a": b"auster: completed with rc 0\n",
            "b": b"Auster exited unexpectedly\n",
        }.get
        result = runner.invoke(main, [
            "logs", "--session", SID_1, "--name", "autotest_*",
            "--output-dir", str(tmp_path), "--grep", "rc 0"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["test_session_id"] == SID_1
        assert data["available"] == [
            "autotest_auster.log", "autotest_execution.log", "console.n1.log"]
        assert [f["name"] for f in data["files"]] == [
            "autotest_auster.log", "autotest_execution.log"]
        assert data["grep_results"][0]["matches"] == [
            "1:auster: completed with rc 0"]
        mock_client.download_logs.assert_not_called()

    def test_logs_grep_reads_a_log_grep_calls_binary(
            self, runner, mock_client, tmp_path):
        """A stray non-text byte makes grep print "binary file matches"
        and no line; -a keeps the lines."""
        mock_client.list_session_logs.return_value = [
            {"name": "autotest_auster.log", "id": "a"}]
        mock_client.download_test_log.return_value = (
            b"\x00junk\nauster: completed with rc 0\n")
        result = runner.invoke(main, [
            "logs", "--session", SID_1, "--output-dir", str(tmp_path),
            "--grep", "completed with rc"])
        data = json.loads(result.output)
        assert data["grep_results"][0]["matches"] == [
            "2:auster: completed with rc 0"]

    def test_logs_session_no_name_matches(self, runner, mock_client):
        mock_client.list_session_logs.return_value = [
            {"name": "autotest_auster.log", "id": "a"}]
        result = runner.invoke(main, [
            "logs", "--session", SID_1, "--name", "nope*"])
        assert result.exit_code == 3
        err = json.loads(result.output)
        assert err["code"] == "NOT_FOUND"
        assert err["details"]["available"] == ["autotest_auster.log"]
        mock_client.download_test_log.assert_not_called()

    def test_logs_session_unknown_id(self, runner, mock_client):
        resp = requests.Response()
        resp.status_code = 404
        mock_client.list_session_logs.side_effect = requests.HTTPError(
            "404 Client Error", response=resp)
        result = runner.invoke(main, ["logs", "--session", SID_1])
        assert result.exit_code == 3
        assert json.loads(result.output)["code"] == "SESSION_NOT_FOUND"

    @pytest.mark.parametrize("args", [
        [],
        [TSID_1, "--session", SID_1],
        ["--session", SID_1, "--test-logs"],
        [TSID_1, "--name", "autotest_*"],
    ])
    def test_logs_refuses_bad_combinations(self, runner, mock_client, args):
        result = runner.invoke(main, ["logs", *args])
        assert result.exit_code == 4
        assert json.loads(result.output)["code"] == "INVALID_INPUT"
        mock_client.download_logs.assert_not_called()
        mock_client.list_session_logs.assert_not_called()

    def test_logs_download_error(self, runner, mock_client):
        """Logs command should handle download failures."""
        mock_client.download_logs.side_effect = Exception("connection timeout")
        result = runner.invoke(main, ["--envelope", "logs", TSID_1])
        env = json.loads(result.output)
        assert env["ok"] is False
        assert result.exit_code != 0


# -- Client unit tests --


class TestClientPagination:
    """Test the pagination logic in MalooClient."""

    def test_get_sessions_respects_max_records(self):
        """get_sessions should stop fetching when max_records reached."""
        from maloo_tool.client import MalooClient
        from maloo_tool.config import MalooConfig

        config = MalooConfig(
            base_url="https://example.com",
            username="test",
            password="test",
        )
        client = MalooClient(config)

        page_data = [{"id": f"s-{i}"} for i in range(200)]
        client._get = MagicMock(return_value=page_data)

        results = client.get_sessions({}, max_records=50)
        assert len(results) == 50
        assert client._get.call_count == 1

    def test_get_paginated_fetches_multiple_pages(self):
        """_get_paginated should fetch multiple pages."""
        from maloo_tool.client import MalooClient
        from maloo_tool.config import MalooConfig

        config = MalooConfig(
            base_url="https://example.com",
            username="test",
            password="test",
        )
        client = MalooClient(config)

        page1 = [{"id": f"s-{i}"} for i in range(200)]
        page2 = [{"id": f"s-{i}"} for i in range(200, 350)]

        client._get = MagicMock(side_effect=[page1, page2])

        results = client._get_paginated("test_sessions", {})
        assert len(results) == 350
        assert client._get.call_count == 2


# -- UUID extraction --


class TestUUIDExtraction:
    def test_extract_from_url(self, runner, mock_client):
        """Session command should extract UUID from full URL."""
        mock_client.get_session.return_value = {
            "id": SID_1,
            "test_group": "full",
            "test_name": "test",
            "test_host": "host1",
            "submission": "2026-01-01T00:00:00.000Z",
            "duration": 100,
            "enforcing": True,
            "test_sets_passed_count": 1,
            "test_sets_failed_count": 0,
            "test_sets_aborted_count": 0,
            "test_sets_count": 1,
        }
        mock_client.get_test_sets.return_value = []
        mock_client.resolve_test_set_names.return_value = {}

        url = f"https://testing.whamcloud.com/test_sessions/{SID_1}"
        result = runner.invoke(main, ["--envelope", "session", url])
        env = _parse_output(result)
        assert env["ok"] is True
        mock_client.get_session.assert_called_with(SID_1)

    def test_invalid_id(self, runner, mock_client):
        result = runner.invoke(main, ["session", "not-a-uuid"])
        assert result.exit_code != 0


# -- _extract_session_id helper --


class TestExtractSessionId:
    def test_bare_uuid(self):
        sid = _extract_session_id("11111111-1111-1111-1111-111111111111")
        assert sid == "11111111-1111-1111-1111-111111111111"

    def test_url_with_uuid(self):
        url = "https://testing.whamcloud.com/test_sessions/aabbccdd-1234-5678-9abc-def012345678"
        sid = _extract_session_id(url)
        assert sid == "aabbccdd-1234-5678-9abc-def012345678"

    def test_uppercase_uuid(self):
        sid = _extract_session_id("AABBCCDD-1234-5678-9ABC-DEF012345678")
        assert sid == "AABBCCDD-1234-5678-9ABC-DEF012345678"

    def test_invalid_raises(self):
        import click
        with pytest.raises(click.BadParameter, match="Cannot extract session ID"):
            _extract_session_id("not-a-uuid")


# -- _parse_review_arg helper --


class TestParseReviewArg:
    def test_gerrit_url_with_plus(self):
        url = "https://review.whamcloud.com/c/ex/lustre-release/+/64266"
        assert _parse_review_arg(url) == "64266"

    def test_simple_gerrit_url(self):
        url = "https://review.whamcloud.com/64266"
        assert _parse_review_arg(url) == "64266"

    def test_plain_number(self):
        assert _parse_review_arg("64266") == "64266"

    def test_commit_hash(self):
        h = "7b77eeb0190d6d93880951533c2e1d1145780375"
        assert _parse_review_arg(h) == h


# -- _resolve_branch_to_job helper --


class TestResolveBranchToJob:
    def test_already_jenkins_job(self):
        assert _resolve_branch_to_job("lustre-reviews") == "lustre-reviews"

    def test_master(self):
        assert _resolve_branch_to_job("master") == "lustre-reviews"

    def test_b_es6_0(self):
        assert _resolve_branch_to_job("b_es6_0") == "lustre-b_es-reviews"

    def test_b_ieel3_0(self):
        assert _resolve_branch_to_job("b_ieel3_0") == "lustre-b_ieel-reviews"

    def test_unknown_b_es_branch(self):
        """Unknown b_es branch should use heuristic."""
        assert _resolve_branch_to_job("b_es9_0") == "lustre-b_es-reviews"

    def test_unknown_b_ieel_branch(self):
        assert _resolve_branch_to_job("b_ieel9_0") == "lustre-b_ieel-reviews"

    def test_generic_branch(self):
        assert _resolve_branch_to_job("some-branch") == "lustre-some-branch"


# -- --type is worked out from the id --


class TestBuggableType:
    @pytest.mark.parametrize("cmd", [
        ["raise-bug", SUBTEST_1], ["link-bug", SUBTEST_1, "LU-1"],
        ["reject-bug", SUBTEST_1, "LU-1"],
    ])
    def test_type_mismatch_refused(self, runner, mock_client, cmd):
        """--type any case; a type the id is not is refused, unsent."""
        result = runner.invoke(main, ["--envelope", *cmd, "--type", "testset"])
        env = json.loads(result.output)
        assert result.exit_code == 4
        assert "is a SubTest, not a TestSet" in env["error"]["message"]
        mock_client.raise_bug.assert_not_called()
        mock_client.create_bug_link.assert_not_called()
        mock_client.review_bug_link.assert_not_called()

    def test_unknown_id_not_found(self, runner, mock_client):
        mock_client.get_test_set.return_value = None
        result = runner.invoke(main, ["--envelope", "link-bug", TSID_1, "LU-1"])
        assert result.exit_code == 3
        mock_client.create_bug_link.assert_not_called()


# -- raise-bug command --


class TestRaiseBug:
    def test_raise_bug_success(self, runner, mock_client):
        mock_client.raise_bug.return_value = {
            "ticket": "LU-99999",
            "url": "https://jira.whamcloud.com/browse/LU-99999",
            "flash": "Created LU-99999",
        }
        result = runner.invoke(main, ["--envelope", "raise-bug", TSID_1, "--project", "LU", "--summary", "test bug"])
        env = _parse_output(result)
        assert env["ok"] is True
        assert env["data"]["buggable_id"] == TSID_1

    def test_raise_bug_runtime_error(self, runner, mock_client):
        mock_client.raise_bug.side_effect = RuntimeError("JIRA connection failed")
        result = runner.invoke(main, ["--envelope", "raise-bug", TSID_1])
        env = json.loads(result.output)
        assert env["ok"] is False
        assert "JIRA connection" in env["error"]["message"]
        assert result.exit_code != 0

    def test_raise_bug_generic_error(self, runner, mock_client):
        mock_client.raise_bug.side_effect = Exception("unexpected")
        result = runner.invoke(main, ["--envelope", "raise-bug", TSID_1])
        env = json.loads(result.output)
        assert env["ok"] is False
        assert result.exit_code != 0

    def test_raise_bug_with_subtest_type(self, runner, mock_client):
        mock_client.raise_bug.return_value = {
            "ticket": "LU-100", "url": "", "flash": "ok"
        }
        result = runner.invoke(main, [
            "--envelope", "raise-bug", SUBTEST_1, "--type", "SubTest",
            "--summary", "subtest bug",
        ])
        env = _parse_output(result)
        assert env["data"]["buggable_type"] == "SubTest"

    def test_raise_bug_type_from_subtest_id(self, runner, mock_client):
        mock_client.raise_bug.return_value = {"ticket": "LU-1", "url": "", "flash": ""}
        env = _parse_output(runner.invoke(main, ["--envelope", "raise-bug", SUBTEST_1]))
        assert mock_client.raise_bug.call_args.kwargs["buggable_type"] == "SubTest"
        assert env["data"]["buggable_type"] == "SubTest"

    def test_type_any_case_accepted(self, runner, mock_client):
        mock_client.raise_bug.return_value = {"ticket": "LU-1", "url": "", "flash": ""}
        result = runner.invoke(main, ["raise-bug", SUBTEST_1, "--type", "subtest"])
        assert result.exit_code == 0, result.output

    def test_raise_bug_passes_component_and_version(self, runner, mock_client):
        mock_client.raise_bug.return_value = {"ticket": "PROJ-1", "url": "", "flash": ""}
        runner.invoke(main, [
            "raise-bug", TSID_1, "--project", "PROJ",
            "--version", "2.0.0", "--component", "Core",
        ])
        kw = mock_client.raise_bug.call_args.kwargs
        assert kw["version"] == "2.0.0"
        assert kw["component"] == "Core"

    def test_raise_bug_invalid_input_exit_4(self, runner, mock_client):
        from maloo_tool.errors import InvalidInputError
        mock_client.raise_bug.side_effect = InvalidInputError(
            "INVALID_INPUT", "Project PROJ needs --version")
        result = runner.invoke(main, ["--envelope", "raise-bug", TSID_1, "--project", "PROJ"])
        env = json.loads(result.output)
        assert env["error"]["code"] == "INVALID_INPUT"
        assert result.exit_code == 4


# -- queue command: branch resolution --


class TestQueueBranchResolution:
    def test_queue_by_branch(self, runner, mock_client):
        """--branch should resolve branch name to job name."""
        mock_client.get_test_queues.return_value = []
        result = runner.invoke(main, ["--envelope", "queue", "--branch", "master"])
        env = _parse_output(result)
        assert env["ok"] is True
        # Should resolve 'master' to 'lustre-reviews'
        params = mock_client.get_test_queues.call_args[0][0]
        assert params["job"] == "lustre-reviews"

    def test_queue_by_build(self, runner, mock_client):
        mock_client.get_test_queues.return_value = [
            {
                "id": "q1", "job": "lustre-master", "buildno": 27341,
                "test_group": "full", "status": "Queued",
                "review_id": None, "review_patch": None,
            }
        ]
        result = runner.invoke(main, ["--envelope", "queue", "--build", "27341"])
        env = _parse_output(result)
        assert env["ok"] is True
        assert env["data"]["queue_entries"][0]["buildno"] == 27341

    def test_queue_review_resolve_failure(self, runner, mock_client):
        """When Gerrit cannot resolve the change, should error."""
        with patch("maloo_tool.cli.get_patchset_revisions",
                   side_effect=GerritLookupError("Gerrit returned HTTP 404")):
            result = runner.invoke(main, ["--envelope", "queue", "--review", "64266"])
        env = json.loads(result.output)
        assert env["ok"] is False
        assert "resolve" in env["error"]["message"].lower()
        # The reason the lookup failed is what the user has to act on.
        assert "HTTP 404" in env["error"]["message"]

    def test_queue_review_with_commit_hash(self, runner, mock_client):
        """Commit hash should be passed through without resolution."""
        mock_client.get_test_queues.return_value = []
        result = runner.invoke(main, [
            "--envelope", "queue", "--review", "7b77eeb0190d6d93880951533c2e1d1145780375"
        ])
        env = _parse_output(result)
        params = mock_client.get_test_queues.call_args[0][0]
        assert params["review_id"] == "7b77eeb0190d6d93880951533c2e1d1145780375"

    def test_queue_api_error(self, runner, mock_client):
        mock_client.get_test_queues.side_effect = Exception("API down")
        result = runner.invoke(main, ["--envelope", "queue", "--status", "Running"])
        env = json.loads(result.output)
        assert env["ok"] is False
        assert result.exit_code != 0


# -- retest command: additional tests --


class TestRetestExtended:
    def test_retest_all_option(self, runner, mock_client):
        mock_client.retest.return_value = "OK"
        result = runner.invoke(main, ["--envelope", "retest", SID_1, "LU-19487", "--option", "all"])
        env = _parse_output(result)
        assert env["data"]["retest_option"] == "all"

    def test_retest_livedebug_option(self, runner, mock_client):
        mock_client.retest.return_value = "OK"
        result = runner.invoke(main, ["--envelope", "retest", SID_1, "LU-19487", "--option", "livedebug"])
        env = _parse_output(result)
        assert env["data"]["retest_option"] == "livedebug"

    def test_retest_extracts_uuid_from_url(self, runner, mock_client):
        mock_client.retest.return_value = "OK"
        url = f"https://testing.whamcloud.com/test_sessions/{SID_1}"
        result = runner.invoke(main, ["--envelope", "retest", url, "LU-100"])
        env = _parse_output(result)
        assert env["data"]["session_id"] == SID_1


# -- logs command: grep tests --


class TestLogsGrep:
    def test_logs_with_grep(self, runner, mock_client):
        """Logs with --grep should search extracted files."""
        import io
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("console.log", "test_81a FAIL\ntest_81b PASS\n")
        mock_client.download_logs.return_value = buf.getvalue()

        result = runner.invoke(main, [
            "--envelope", "logs", TSID_1,
            "--output-dir", "/tmp/test_maloo_grep",
            "--grep", "test_81a",
        ])
        env = _parse_output(result)
        assert env["ok"] is True
        assert env["data"]["grep_pattern"] == "test_81a"
        assert len(env["data"]["grep_results"]) >= 1
        assert env["data"]["grep_results"][0]["match_count"] >= 1

    def test_logs_grep_no_matches(self, runner, mock_client):
        """Grep with no matches should return empty results."""
        import io
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("console.log", "nothing interesting\n")
        mock_client.download_logs.return_value = buf.getvalue()

        result = runner.invoke(main, [
            "--envelope", "logs", TSID_1,
            "--output-dir", "/tmp/test_maloo_grep2",
            "--grep", "nonexistent_pattern",
        ])
        env = _parse_output(result)
        assert env["ok"] is True
        assert env["data"]["grep_results"] == []


    def _grep_session_log(self, mock_client, tmp_path, content, pattern):
        mock_client.list_session_logs.return_value = [
            {"name": "autotest_auster.log", "id": "a"}]
        mock_client.download_test_log.return_value = content
        return CliRunner().invoke(main, ["logs", "--session", SID_1, "--output-dir",
            str(tmp_path), "--grep", pattern])

    @pytest.mark.parametrize("pattern", [
        "rc 0\\|nothing",      # GNU grep's \| still means or
        "nothing|rc 0",         # as grep -E
        "-110",                 # not taken as an option
        r"\(osc_request.c:12\)",
        "AUSTER: COMPLETED",    # case does not matter
    ])
    def test_logs_grep_dialect(self, mock_client, tmp_path, pattern):
        result = self._grep_session_log(
            mock_client, tmp_path,
            b"auster: completed with rc 0 -110 (osc_request.c:12)\n",
            pattern)
        data = json.loads(result.output)
        assert data["grep_results"][0]["match_count"] == 1, pattern
        assert data["grep_searched"] == 1

    def test_logs_grep_line_numbers_agree_with_sed(self, mock_client, tmp_path):
        """Only a newline ends a line: a form feed or a CR inside a line
        does not, so the numbers agree with grep -n and sed -n."""
        result = self._grep_session_log(
            mock_client, tmp_path, b"a\x0cb\r\nc\rd\nhit\r\n", "hit")
        data = json.loads(result.output)
        assert data["grep_results"][0]["matches"] == ["3:hit"]

    def test_logs_bad_grep_pattern_fails_before_download(
            self, runner, mock_client):
        result = runner.invoke(main, ["logs", TSID_1, "--grep", "foo("])
        assert result.exit_code == 4
        assert json.loads(result.output)["code"] == "INVALID_INPUT"
        mock_client.download_logs.assert_not_called()

    def test_logs_marks_a_stub_log(self, mock_client, tmp_path):
        result = self._grep_session_log(
            mock_client, tmp_path,
            b"The requested log file console.n1.log was not found\n",
            "LBUG")
        data = json.loads(result.output)
        assert data["files"][0]["stub"] is True
        assert data["grep_results"] == []
        assert data["grep_searched"] == 1

# -- sessions command: additional coverage --


class TestSessionsExtended:
    def test_sessions_api_error(self, runner, mock_client):
        mock_client.get_sessions.side_effect = Exception("timeout")
        result = runner.invoke(main, ["--envelope", "sessions", "--branch", "lustre-master"])
        env = json.loads(result.output)
        assert env["ok"] is False
        assert result.exit_code != 0

    def test_sessions_no_filters(self, runner, mock_client):
        """Sessions without filters should still work (uses default days)."""
        mock_client.get_sessions.return_value = []
        result = runner.invoke(main, ["--envelope", "sessions"])
        env = _parse_output(result)
        assert env["ok"] is True
        assert env["data"]["filters"] == {}

    def test_sessions_next_actions(self, runner, mock_client):
        """Should suggest next actions when there are results."""
        mock_client.get_sessions.return_value = [
            {
                "id": SID_1, "test_group": "full", "test_name": "test",
                "test_host": "h1", "submission": "2026-01-01", "enforcing": True,
                "test_sets_passed_count": 1, "test_sets_failed_count": 2,
                "test_sets_aborted_count": 0, "test_sets_count": 3,
                "duration": 100, "trigger_job": "lustre-master",
            },
        ]
        result = runner.invoke(main, ["--envelope", "sessions"])
        env = _parse_output(result)
        # Should have next_actions for failed session
        assert env.get("next_actions") is not None
        assert any("failures" in a for a in env["next_actions"])


# -- top-failures command: additional coverage --


class TestTopFailuresExtended:
    def test_top_failures_api_error(self, runner, mock_client):
        mock_client.get_top_failures.side_effect = Exception("connection refused")
        result = runner.invoke(main, ["--envelope", "top-failures"])
        env = json.loads(result.output)
        assert env["ok"] is False
        assert result.exit_code != 0

    def test_top_failures_with_options(self, runner, mock_client):
        mock_client.get_top_failures.return_value = ([], 0, 0)
        result = runner.invoke(main, [
            "--envelope", "top-failures", "lustre-b2_15",
            "--days", "30", "--limit", "5", "--sessions", "100",
        ])
        env = _parse_output(result)
        assert env["data"]["branch"] == "lustre-b2_15"
        assert env["data"]["days"] == 30

    def test_top_failures_next_actions(self, runner, mock_client):
        mock_client.get_top_failures.return_value = (
            [{
                "test_name": "test_1", "suite": "sanity", "count": 3,
                "session_count": 2, "statuses": {"FAIL": 3},
                "error_sample": "err", "example_session_id": SID_1,
                "example_test_set_id": TSID_1,
            }],
            5, 5,
        )
        result = runner.invoke(main, ["--envelope", "top-failures"])
        env = _parse_output(result)
        assert env.get("next_actions") is not None
        assert any("failures" in a for a in env["next_actions"])
        assert any("bugs" in a for a in env["next_actions"])

# -- No-envelope default behavior --


class TestNoEnvelopeDefault:
    """Verify that without --envelope, output is stripped to just data/error."""

    def test_success_outputs_data_only(self, runner, mock_client):
        """Without --envelope, success output should be the data dict directly."""
        mock_client.find_sessions_by_commit.return_value = [
            {
                "id": SID_1,
                "test_group": "full",
                "test_name": "lustre-master--full--1.10",
                "test_host": "host1",
                "submission": "2026-01-15T10:00:00.000Z",
                "enforcing": True,
                "test_sets_passed_count": 5,
                "test_sets_failed_count": 0,
                "test_sets_count": 5,
                "duration": 3600,
            },
        ]

        result = runner.invoke(
            main, ["review", "54321", "--commit", "a" * 40]
        )
        out = json.loads(result.output)
        # Should NOT have envelope keys
        assert "ok" not in out
        assert "meta" not in out
        # Should have the data payload directly
        assert out["review_id"] == 54321
        assert out["session_count"] == 1

    def test_error_outputs_error_only(self, runner, mock_client):
        """Without --envelope, error output should be the error dict directly."""
        result = runner.invoke(main, ["--envelope", "queue"])
        env = json.loads(result.output)
        # With envelope, error has wrapper
        assert env["ok"] is False
        assert "error" in env

        # Without envelope, error output is just the error dict
        result = runner.invoke(main, ["queue"])
        out = json.loads(result.output)
        assert "ok" not in out
        assert "meta" not in out
        assert out["code"] == "MISSING_FILTER"

    def test_envelope_flag_preserves_wrapper(self, runner, mock_client):
        """With --envelope, output should have the full ok/data/meta wrapper."""
        mock_client.find_sessions_by_commit.return_value = []
        result = runner.invoke(
            main, ["--envelope", "review", "99999", "--commit", "a" * 40]
        )
        out = json.loads(result.output)
        assert out["ok"] is True
        assert "data" in out
        assert "meta" in out


class TestUsageErrors:
    """A usage error is JSON INVALID_INPUT with exit 4, not click's text and 2."""

    def _invalid(self, result):
        assert result.exit_code == 4, result.output
        out = json.loads(result.stdout)
        assert out["code"] == "INVALID_INPUT"
        return out

    def test_unknown_command(self, runner):
        out = self._invalid(runner.invoke(main, ["nosuchcmd"]))
        assert "nosuchcmd" in out["message"]

    def test_missing_argument(self, runner):
        out = self._invalid(runner.invoke(main, ["session"]))
        assert "SESSION_URL" in out["message"]
        assert "session" in out["details"]["usage"]

    def test_bad_option_type(self, runner):
        self._invalid(runner.invoke(main, ["review", "notanumber"]))

    def test_unknown_group_option(self, runner):
        self._invalid(runner.invoke(main, ["--bogus", "session", SID_1]))

    def test_unparseable_session_id(self, runner, mock_client):
        out = self._invalid(runner.invoke(main, ["session", "not-a-uuid"]))
        assert "not-a-uuid" in out["message"]

    def test_envelope_wraps_a_usage_error(self, runner):
        result = runner.invoke(main, ["session", "--envelope"])
        assert result.exit_code == 4
        env = json.loads(result.stdout)
        assert env["ok"] is False
        assert env["error"]["code"] == "INVALID_INPUT"
        assert env["meta"]["tool"] == "maloo"
        assert env["meta"]["command"] == "session"


def _http_error(status):
    import requests

    resp = MagicMock(status_code=status)
    return requests.HTTPError(f"{status} Error", response=resp)


class TestEscapedErrors:
    """A failure no command handles is a JSON error with the contract's
    exit code, not a Python traceback."""

    def _error(self, result, code, exit_code):
        assert result.exit_code == exit_code, result.output
        out = json.loads(result.stdout)
        assert out["code"] == code
        return out

    def test_unreachable_server(self, runner, mock_client):
        import requests

        mock_client.get_session.side_effect = requests.ConnectionError("refused")
        out = self._error(
            runner.invoke(main, ["session", SID_1]), "CONNECTION_ERROR", 5
        )
        assert "refused" in out["message"]

    def test_timeout(self, runner, mock_client):
        import requests

        mock_client.get_test_set.side_effect = requests.Timeout("slow")
        self._error(runner.invoke(main, ["subtests", TSID_1]), "TIMEOUT", 5)

    def test_server_error(self, runner, mock_client):
        mock_client.get_test_set.side_effect = _http_error(500)
        self._error(runner.invoke(main, ["subtests", TSID_1]), "API_ERROR", 1)

    def test_refused_credentials(self, runner, mock_client):
        mock_client.get_bug_links.side_effect = _http_error(401)
        self._error(runner.invoke(main, ["bugs", TSID_1]), "AUTH_FAILED", 2)

    def test_write_commands(self, runner, mock_client):
        import requests

        mock_client.create_bug_link.side_effect = requests.ConnectionError("x")
        mock_client.retest.side_effect = requests.ConnectionError("x")
        self._error(
            runner.invoke(main, ["link-bug", TSID_1, "LU-1"]),
            "CONNECTION_ERROR", 5,
        )
        self._error(
            runner.invoke(main, ["retest", SID_1, "LU-1"]),
            "CONNECTION_ERROR", 5,
        )

    def test_commands_with_a_catch_all_map_the_same_way(
        self, runner, mock_client
    ):
        import requests

        mock_client.get_sessions.side_effect = requests.ConnectionError("x")
        self._error(
            runner.invoke(main, ["sessions"]), "CONNECTION_ERROR", 5
        )
        mock_client.get_sessions.side_effect = RuntimeError("odd reply")
        out = self._error(runner.invoke(main, ["sessions"]), "API_ERROR", 1)
        assert out["message"] == "odd reply"

    def test_specific_errors_keep_their_codes(self, runner, mock_client):
        import requests

        mock_client.download_logs.side_effect = requests.ConnectionError("x")
        self._error(
            runner.invoke(main, ["logs", TSID_1]), "DOWNLOAD_FAILED", 1
        )
        mock_client.raise_bug.side_effect = RuntimeError("Raise bug failed: no")
        self._error(
            runner.invoke(main, ["raise-bug", TSID_1]), "RAISE_BUG_FAILED", 1
        )

    def test_envelope(self, runner, mock_client):
        import requests

        mock_client.get_session.side_effect = requests.ConnectionError("x")
        result = runner.invoke(main, ["--envelope", "session", SID_1])
        assert result.exit_code == 5
        env = json.loads(result.stdout)
        assert env["ok"] is False
        assert env["meta"]["command"] == "session"

    def test_missing_credentials(self, runner, tmp_path, monkeypatch):
        env_file = tmp_path / ".env"
        env_file.write_text("MALOO_URL=http://127.0.0.1:9\n")
        monkeypatch.setenv("MALOO_TOOL_ENV_FILE", str(env_file))
        monkeypatch.delenv("MALOO_USER", raising=False)
        monkeypatch.delenv("MALOO_PASS", raising=False)
        out = self._error(
            runner.invoke(main, ["session", SID_1]), "AUTH_MISSING", 2
        )
        assert "MALOO_USER" in out["message"]


class TestSessionUrls:
    """Session links point at the configured Maloo, not a fixed host."""

    SESSION = {"id": SID_1, "test_sets_failed_count": 0}

    def test_review(self, runner, mock_client):
        mock_client.config.base_url = "https://maloo.example.com"
        mock_client.find_sessions_by_commit.return_value = [self.SESSION]
        result = runner.invoke(main, ["review", "54321", "--commit", "a" * 40])
        url = _parse_output(result)["sessions"][0]["url"]
        assert url == f"https://maloo.example.com/test_sessions/{SID_1}"

    def test_sessions(self, runner, mock_client):
        mock_client.config.base_url = "https://maloo.example.com"
        mock_client.get_sessions.return_value = [self.SESSION]
        result = runner.invoke(main, ["sessions"])
        url = _parse_output(result)["sessions"][0]["url"]
        assert url == f"https://maloo.example.com/test_sessions/{SID_1}"


class TestExplicitErrorExitCodes:
    """Errors the commands report themselves exit with the contract's code
    for them; Maloo's own codes keep exit 1."""

    def _error(self, result, code, exit_code):
        assert result.exit_code == exit_code, result.output
        assert json.loads(result.stdout)["code"] == code

    def test_not_found(self, runner, mock_client):
        mock_client.get_session.return_value = None
        mock_client.get_test_set.return_value = None
        self._error(runner.invoke(main, ["session", SID_1]), "NOT_FOUND", 3)
        self._error(runner.invoke(main, ["failures", SID_1]), "NOT_FOUND", 3)
        self._error(runner.invoke(main, ["subtests", TSID_1]), "NOT_FOUND", 3)

    def test_invalid_input(self, runner, mock_client):
        mock_client.get_bug_links.return_value = []
        mock_client.get_session.return_value = {"id": SID_1}
        self._error(runner.invoke(main, ["bugs", SID_1]), "INVALID_INPUT", 4)
        self._error(runner.invoke(main, ["queue"]), "MISSING_FILTER", 4)

    def test_maloo_codes_keep_exit_1(self, runner, mock_client):
        mock_client.create_bug_link.return_value = "ERROR no such ticket"
        self._error(
            runner.invoke(main, ["link-bug", TSID_1, "LU-1"]), "LINK_FAILED", 1
        )
        with patch("maloo_tool.cli.get_patchset_revisions",
                   side_effect=GerritLookupError("HTTP 404")):
            self._error(
                runner.invoke(main, ["review", "54321"]), "RESOLVE_FAILED", 1
            )


# -- abandon command --


class TestAbandon:
    def test_session(self, runner, mock_client):
        mock_client.abandon.return_value = {"sent": True}
        result = runner.invoke(main, ["--envelope", "abandon", "134303",
                                      "--idx", "25"])
        env = _parse_output(result)
        assert env["ok"] is True
        mock_client.abandon.assert_called_once_with(
            job="lustre-reviews", buildno=134303, idx=25, dry_run=False)
        mock_client.prioritize.assert_not_called()

    def test_dry_run_suggests_the_send(self, runner, mock_client):
        mock_client.abandon.return_value = {"sent": False}
        result = runner.invoke(main, ["--envelope", "abandon", "27341",
                                      "--branch", "b_es6_0", "--dry-run"])
        env = _parse_output(result)
        assert any(a.startswith(
            "maloo abandon 27341 --branch lustre-b_es-reviews ")
            for a in env["next_actions"])

    def test_not_offered_is_an_error(self, runner, mock_client):
        from maloo_tool.errors import ToolError
        mock_client.abandon.side_effect = ToolError(
            "ABANDON_NOT_OFFERED", "not offered")
        result = runner.invoke(main, ["abandon", "134303", "--idx", "41"])
        assert result.exit_code == 1
        assert json.loads(result.output)["code"] == "ABANDON_NOT_OFFERED"

    def test_runtime_error_is_abandon_failed(self, runner, mock_client):
        mock_client.abandon.side_effect = RuntimeError("no CSRF token")
        result = runner.invoke(main, ["abandon", "134303"])
        assert result.exit_code == 1
        assert json.loads(result.output)["code"] == "ABANDON_FAILED"


# -- test-history default path: every failure of the range --


class TestTestHistoryFailures:
    ENTRY = {
        "subtest": {
            "id": "sub-1", "test_set_id": TSID_1, "test_session_id": SID_1,
            "created_at": "2026-11-12T10:00:00.000Z", "status": "FAIL",
            "error": "full error text of the run", "duration": 12,
        },
        "session": {
            "id": SID_1, "trigger_job": "lustre-reviews",
            "submission": "2026-11-12T09:00:00.000Z",
            "test_host": "host1", "test_name": "review-ldiskfs",
        },
        "review": {"change": 12345, "patchset": 2, "commit": "abc",
                   "project": "fs/lustre-release", "branch": "master"},
        "bug_links": [{"jira": "LU-12345", "valid": True, "id": "sub-1"}],
    }

    COUNT = {"runs": 6052, "exact": True, "seen": True}

    def _setup(self, mock_client, total=1, entries=None, all_jobs=None,
               count=COUNT):
        mock_client.find_sub_test_script_ids.return_value = ["sc1"]
        mock_client.find_test_set_script_id.return_value = "suite1"
        mock_client.count_suite_runs.return_value = count
        mock_client.get_failed_subtests.return_value = (
            total, [self.ENTRY] if entries is None else entries,
            total if all_jobs is None else all_jobs)

    def _run(self, runner, *args):
        return runner.invoke(main, [
            "--envelope", "test-history", "test_39b", "--suite", "sanity",
            *args])

    def test_output_shape(self, runner, mock_client):
        self._setup(mock_client)
        env = _parse_output(self._run(runner, "--branch", "lustre-reviews"))
        data = env["data"]
        assert list(data) == [
            "test_name", "branch", "suite", "period", "days",
            "sessions_scanned", "sessions_with_suite", "occurrences",
            "summary", "all_jobs", "history", "note"]
        assert data["all_jobs"] == {
            "failures": 1, "suite_runs": 6052, "suite_runs_exact": True,
            "fail_rate_pct": 0.02}
        assert data["branch"] == "lustre-reviews"
        assert data["days"] == 14
        assert data["occurrences"] == 1
        assert data["summary"] == {
            "pass": None, "fail": 1, "skip": None, "fail_rate_pct": None}
        assert data["sessions_scanned"] is None
        assert data["sessions_with_suite"] is None
        assert "--all" in data["note"]
        assert "skip" in data["note"]
        assert "warning" not in data
        [h] = data["history"]
        assert list(h) == [
            "date", "status", "error", "duration", "test_host",
            "session_id", "test_set_id", "review", "job", "bugs"]
        assert h["date"] == "2026-11-12"
        assert h["error"] == "full error text of the run"
        assert h["job"] == "lustre-reviews"
        assert h["bugs"] == [{"ticket": "LU-12345", "state": "accepted"}]
        assert h["review"]["change"] == 12345

    def test_no_session_walk(self, runner, mock_client):
        self._setup(mock_client)
        _parse_output(self._run(runner))
        mock_client.get_test_history.assert_not_called()
        mock_client.get_sessions.assert_not_called()

    def test_arguments_reach_the_client(self, runner, mock_client):
        self._setup(mock_client)
        _parse_output(self._run(
            runner, "--days", "3", "--branch", "lustre-reviews",
            "--limit", "7"))
        mock_client.find_sub_test_script_ids.assert_called_once_with(
            "test_39b", "suite1")
        kw = mock_client.get_failed_subtests.call_args.kwargs
        assert kw["script_ids"] == ["sc1"]
        assert kw["statuses"] == ["FAIL", "TIMEOUT", "CRASH"]
        assert kw["job"] == "lustre-reviews"
        assert kw["limit"] == 7
        assert kw["from_date"] < kw["to_date"]

    def test_default_branch_is_the_filter(self, runner, mock_client):
        self._setup(mock_client)
        _parse_output(self._run(runner))
        kw = mock_client.get_failed_subtests.call_args.kwargs
        assert kw["job"] == "lustre-master"

    def test_branch_all_keeps_every_job(self, runner, mock_client):
        self._setup(mock_client)
        env = _parse_output(self._run(runner, "--branch", "all"))
        assert mock_client.get_failed_subtests.call_args.kwargs["job"] is None
        assert env["data"]["branch"] == "all"

    def test_review_null_and_no_bugs(self, runner, mock_client):
        self._setup(mock_client, entries=[
            {**self.ENTRY, "review": None, "bug_links": []}])
        [h] = _parse_output(self._run(runner))["data"]["history"]
        assert h["review"] is None
        assert h["bugs"] == []

    def test_occurrences_count_before_limit(self, runner, mock_client):
        self._setup(mock_client, total=9)
        data = _parse_output(self._run(runner))["data"]
        assert data["occurrences"] == 9
        assert data["summary"]["fail"] == 9
        assert len(data["history"]) == 1

    def test_all_still_walks(self, runner, mock_client):
        mock_client.get_test_history.return_value = ([], None, STATS_OK)
        _parse_output(self._run(runner, "--all"))
        mock_client.get_test_history.assert_called_once()
        mock_client.get_failed_subtests.assert_not_called()

    def test_no_suite_still_walks(self, runner, mock_client):
        mock_client.get_test_history.return_value = ([], None, STATS_OK)
        _parse_output(runner.invoke(
            main, ["--envelope", "test-history", "test_39b"]))
        mock_client.get_test_history.assert_called_once()
        mock_client.get_failed_subtests.assert_not_called()

    def test_unknown_suite_walks_as_before(self, runner, mock_client):
        mock_client.find_test_set_script_id.return_value = None
        mock_client.get_test_history.return_value = ([], None, STATS_NONE)
        env = _parse_output(self._run(runner))
        mock_client.get_test_history.assert_called_once()
        assert "no data" in env["data"]["warning"]

    def test_all_jobs_failures_are_before_the_job_filter(
            self, runner, mock_client):
        self._setup(mock_client, total=1, all_jobs=2)
        data = _parse_output(self._run(
            runner, "--branch", "lustre-reviews"))["data"]
        assert data["occurrences"] == 1
        assert data["all_jobs"]["failures"] == 2
        assert data["all_jobs"]["fail_rate_pct"] == 0.03

    def test_estimated_suite_runs(self, runner, mock_client):
        self._setup(mock_client, count={
            "runs": 4500, "exact": False, "seen": True})
        data = _parse_output(self._run(runner))["data"]
        assert data["all_jobs"]["suite_runs"] == 4500
        assert data["all_jobs"]["suite_runs_exact"] is False

    def test_failed_count_keeps_the_failures(self, runner, mock_client):
        self._setup(mock_client, count=None)
        data = _parse_output(self._run(runner))["data"]
        assert data["all_jobs"] == {
            "failures": 1, "suite_runs": None, "suite_runs_exact": None,
            "fail_rate_pct": None}
        assert "did not give the count of suite runs" in data["warning"]
        assert len(data["history"]) == 1

    def test_count_is_read_once_in_the_default_path(
            self, runner, mock_client):
        self._setup(mock_client, total=0, entries=[])
        _parse_output(self._run(runner))
        mock_client.count_suite_runs.assert_called_once()
        mock_client.suite_ran.assert_not_called()

    def test_no_failure_suite_ran(self, runner, mock_client):
        self._setup(mock_client, total=0, entries=[])
        data = _parse_output(self._run(
            runner, "--branch", "lustre-reviews"))["data"]
        assert data["occurrences"] == 0
        assert data["history"] == []
        assert "ran in the range" in data["warning"]
        assert "lustre-reviews" in data["warning"]
        assert "--all" in data["note"]

    def test_no_failure_suite_did_not_run(self, runner, mock_client):
        self._setup(mock_client, total=0, entries=[], count={
            "runs": 0, "exact": True, "seen": False})
        data = _parse_output(self._run(runner))["data"]
        assert "did not run" in data["warning"]
        assert "no data" in data["warning"]
        assert data["all_jobs"]["fail_rate_pct"] is None

    def test_no_failure_and_no_count(self, runner, mock_client):
        self._setup(mock_client, total=0, entries=[], count=None)
        data = _parse_output(self._run(runner))["data"]
        assert "not known" in data["warning"]
        assert "did not give the count" in data["warning"]

    def test_unknown_test_in_suite(self, runner, mock_client):
        self._setup(mock_client)
        mock_client.find_sub_test_script_ids.return_value = []
        result = runner.invoke(main, [
            "test-history", "test_39b", "--suite", "sanity"])
        assert result.exit_code == 3
        err = json.loads(result.stdout)
        assert err["code"] == "NOT_FOUND"
        assert "test_39b" in err["message"] and "sanity" in err["message"]
        mock_client.get_failed_subtests.assert_not_called()
