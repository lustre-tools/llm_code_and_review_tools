"""CLI entry point for Maloo test results tool."""

import fnmatch
import os
import re
import sys
import tempfile
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
from typing import Any

import click

from llm_tool_common.click_group import JsonErrorGroup
from llm_tool_common.config import (
    CredentialSetError,
    apply_credential_set,
    hoist_args,
)
from llm_tool_common.decorators import error_from_exception
from llm_tool_common.envelope import (
    error_response_from_dict,
    format_json,
    success_response,
)
from llm_tool_common.errors import exit_code_for
from llm_tool_common.update_check import maybe_check_for_updates
from llm_tool_common.version import version_option

from .client import GerritLookupError, MalooClient, get_patchset_revisions
from .config import load_config
from .errors import EXIT_CODES, ErrorCode, ExitCode, ToolError

TOOL_NAME = "maloo"

# Module-level flag for --envelope; toggled by the group callback.
_FULL_ENVELOPE = False

# Match test session URLs or bare UUIDs
UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE,
)


def _extract_session_id(url_or_id: str) -> str:
    """Extract UUID from a Maloo URL or bare ID."""
    m = UUID_RE.search(url_or_id)
    if m:
        return m.group(0)
    raise click.BadParameter(
        f"Cannot extract session ID from: {url_or_id}"
    )


def _make_client() -> MalooClient:
    try:
        config = load_config()
    except ValueError as e:
        raise ToolError(
            ErrorCode.AUTH_MISSING, str(e), exit_code=ExitCode.AUTH_ERROR
        ) from e
    client = MalooClient(config)
    ctx = click.get_current_context(silent=True)
    if ctx is not None:
        ctx.call_on_close(client.save_script_names)
    return client


def _output(envelope: dict[str, Any], pretty: bool) -> None:
    click.echo(format_json(envelope, pretty=pretty, full_envelope=_FULL_ENVELOPE))


def _error(
    code: str, message: str, command: str, pretty: bool,
    details: dict[str, Any] | None = None,
    exit_code: int | None = None,
) -> None:
    env = error_response_from_dict(
        code, message, TOOL_NAME, command, details=details
    )
    _output(env, pretty)
    if exit_code is None:
        exit_code = exit_code_for(code, EXIT_CODES)
    sys.exit(exit_code)


def _fail(exc: Exception, command: str, pretty: bool) -> None:
    """Report an exception the way an unhandled one would be."""
    err = error_from_exception(exc)
    _error(err.code, err.message, command, pretty, exit_code=err.exit_code)


def _session_for(
    client: MalooClient, given_id: str, command: str, pretty: bool,
) -> tuple[str, dict[str, Any], dict[str, Any] | None]:
    """Find the test session for a session id or a test set id.

    Agents often give a test set id where a session id goes.  Such an
    id resolves to the session that holds the test set, and the third
    item says so; it is None for a session id.  An id that is neither
    is NOT_FOUND.
    """
    data = client.get_session(given_id)
    if data:
        return given_id, data, None
    ts = client.get_test_set(given_id)
    sid = ts.get("test_session_id") if ts else None
    data = client.get_session(sid) if sid else None
    if not data:
        _error(
            ErrorCode.NOT_FOUND,
            f"{given_id} is neither a test session nor a test set",
            command, pretty,
        )
    return sid, data, {
        "id_kind": "test_set", "test_set_id": given_id, "session_id": sid,
    }


def _refuse_session_id(
    client: MalooClient, given_id: str, wants: str, command: str,
    pretty: bool, hint: str = "",
) -> None:
    """Fail with INVALID_INPUT if GIVEN_ID is a test session id.

    WANTS names the id kind the command takes, such as "test set".
    HINT, if given, ends the message.
    """
    if not client.get_session(given_id):
        return
    _error(
        ErrorCode.INVALID_INPUT,
        f"{given_id} is a test session id, not a {wants} id. "
        f"`maloo session {given_id}` lists its test sets (suites[].id); "
        f"`maloo failures {given_id}` lists the failed ones."
        + (f" {hint}" if hint else ""),
        command, pretty,
        details={"id": given_id, "id_kind": "test_session"},
    )


_TYPE_HELP = (
    "TestSet or SubTest, any case. Default: worked out from the id; "
    "a type that does not match the id is refused")


def _buggable_type_option(func: Any) -> Any:
    return click.option(
        "--type", "buggable_type", default=None,
        type=click.Choice(["TestSet", "SubTest"], case_sensitive=False),
        help=_TYPE_HELP)(func)


def _resolve_buggable(
    client: MalooClient, buggable_id: str, given: str | None,
    command: str, pretty: bool,
) -> str:
    """Return "TestSet" or "SubTest" for BUGGABLE_ID.

    A session id is refused (INVALID_INPUT), an unknown id is
    NOT_FOUND, and a GIVEN type that does not match the id is
    INVALID_INPUT, all before anything is sent.
    """
    _refuse_session_id(client, buggable_id, "test set or subtest",
                       command, pretty)
    if client.get_subtest(buggable_id):
        actual = "SubTest"
    elif client.get_test_set(buggable_id):
        actual = "TestSet"
    else:
        _error(ErrorCode.NOT_FOUND,
               f"{buggable_id} is neither a test set nor a subtest",
               command, pretty)
    if given and given.lower() != actual.lower():
        _error(
            ErrorCode.INVALID_INPUT,
            f"{buggable_id} is a {actual}, not a {given}. Drop --type; "
            "it is worked out from the id.",
            command, pretty,
            details={"id": buggable_id, "id_kind": actual},
        )
    return actual


class MalooGroup(JsonErrorGroup):
    """Click group whose global options work in any position.

    Click reads a group's own options only before the subcommand name,
    so `maloo session <url> --user bob` would otherwise be a usage
    error while `maloo --user bob session <url>` works.
    """

    tool_name = TOOL_NAME

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        return super().parse_args(
            ctx, hoist_args(args, flags=("--envelope",), options=("--user", "-U"))
        )


@click.group(cls=MalooGroup)
@version_option("maloo")
@click.option("--envelope", is_flag=True, help="Include full response envelope (ok/data/meta wrapper)")
@click.option(
    "--user",
    "-U",
    default=None,
    help="Credential set to use: a [section] alias or a MALOO_USER from "
         "~/.config/maloo-tool/.env",
)
@click.pass_context
def main(ctx: click.Context, envelope: bool, user: str | None) -> None:
    """Maloo test results CLI - query Lustre CI test results."""
    maybe_check_for_updates()
    global _FULL_ENVELOPE
    _FULL_ENVELOPE = envelope

    if user:
        try:
            apply_credential_set("maloo-tool", user)
        except (CredentialSetError, FileNotFoundError) as e:
            _error(ErrorCode.CONFIG_ERROR, str(e), "cli", False)


@main.command()
@click.argument("session_url")
@click.option("--status", type=str, default=None,
              help="Filter suites by status (PASS/FAIL/SKIP/CRASH/...)")
@click.option("--pretty", is_flag=True, help="Pretty-print JSON")
def session(session_url: str, status: str | None, pretty: bool) -> None:
    """Show test session overview.

    SESSION_URL can be a full Maloo URL or a bare UUID.  A test set id
    shows the session that holds the test set, and "resolved_from"
    gives the test set id and the session id it resolved to.

    Use --status PASS/FAIL/... to show only suites with that status.
    """
    given_id = _extract_session_id(session_url)
    client = _make_client()
    sid, data, resolved = _session_for(client, given_id, "session", pretty)

    # Get test sets for summary
    test_sets = client.get_test_sets(sid)
    set_names = client.resolve_test_set_names(test_sets)

    suites = []
    for ts in test_sets:
        if status and ts["status"] != status.upper():
            continue
        name = set_names.get(ts.get("test_set_script_id", ""), "unknown")
        suites.append({
            "id": ts["id"],
            "name": name,
            "status": ts["status"],
            "duration": ts.get("duration"),
            "passed": ts.get("sub_tests_passed_count", 0),
            "failed": ts.get("sub_tests_failed_count", 0),
            "skipped": ts.get("sub_tests_skipped_count", 0),
            "total": ts.get("sub_tests_count", 0),
        })

    result = {
        "session_id": sid,
        "test_group": data.get("test_group"),
        "test_name": data.get("test_name"),
        "test_host": data.get("test_host"),
        "review": client.get_session_review(sid),
        "submission": data.get("submission"),
        "duration": data.get("duration"),
        "enforcing": data.get("enforcing"),
        "passed": data.get("test_sets_passed_count", 0),
        "failed": data.get("test_sets_failed_count", 0),
        "aborted": data.get("test_sets_aborted_count", 0),
        "total": data.get("test_sets_count", 0),
        "suites": suites,
    }
    if resolved:
        result["resolved_from"] = resolved

    next_actions = []
    failed = [s for s in suites if s["status"] == "FAIL"]
    if failed:
        next_actions.append(
            f"maloo failures {sid} -- show failed subtests"
        )
        for f in failed[:3]:
            next_actions.append(
                f"maloo subtests {f['id']} -- details for {f['name']}"
            )

    env = success_response(result, TOOL_NAME, "session", next_actions)
    _output(env, pretty)


# Autotest, not the suite, ends a run whose cleanup did not finish, and it
# reports its own 90-minute budget as the subtest's duration with "Autotest
# time out" as the error.  Both are about Autotest; neither is the failure.
# The cause is one error() line in the suite log, which is far too big to
# pull in unless asked to.
_CLEANUP_NOTE = (
    "status and duration here are Autotest's own, not this failure's -- "
    "cleanup did not finish, so Autotest ended the run and reported its "
    "budget. The real error is in the suite log: `maloo failures "
    "<session> --cleanup-error` pulls it out, or `maloo logs {id}`, then "
    "grep -A5 'start cleanup' {suite}.suite_log.*"
)

_FAILED = ("FAIL", "CRASH", "ABORT", "TIMEOUT")

_CLEANUP_START_RE = re.compile(r"^=== \S+: start cleanup\b")
_FAIL_RE = re.compile(r"@@@@@@ FAIL: ")
_ERRORISH_RE = re.compile(r"error|fail|cannot|denied|busy", re.IGNORECASE)
_CLEANUP_SCAN_LINES = 500
# Shell source the suite log echoes (a function body printed by a trace),
# not an error: "while umount  /mnt/lustre2 2>&1 | grep -q busy; do".
_SHELL_SOURCE_RE = re.compile(
    r"^(while|until|if|elif|for|case)\s|;\s*(do|then)$|\|\s*grep\b|2>&1\s*\|")


def _is_noise(line: str) -> bool:
    return not line or line.startswith(("CMD: ", "Trace dump:", "= "))


def _parse_cleanup_error(lines: Iterable[str]) -> dict[str, Any] | None:
    """The error that ended a suite's cleanup, from its suite log.

    Looks only after the last "=== <suite>: start cleanup" line, so an
    earlier subtest's FAIL is not taken for it.  Gives the first FAIL line
    there with the lines just before it, which carry the command's own
    error, or failing any FAIL line, the first error-looking lines.
    """
    section: list[tuple[int, str]] | None = None
    start = 0
    for lineno, raw in enumerate(lines, 1):
        line = raw.rstrip("\r\n")
        if _CLEANUP_START_RE.match(line):
            section, start = [], lineno
            continue
        if section is not None and lineno - start <= _CLEANUP_SCAN_LINES:
            section.append((lineno, line.strip()))
    if section is None:
        return None

    for i, (lineno, line) in enumerate(section):
        if _FAIL_RE.search(line):
            before = [text for _, text in section[:i] if not _is_noise(text)]
            return {"error": line, "preceding": before[-5:], "line": lineno}

    errorish = [
        (lineno, text) for lineno, text in section
        if not _is_noise(text) and _ERRORISH_RE.search(text)
        and not _SHELL_SOURCE_RE.search(text)
    ]
    if not errorish:
        return None
    return {
        "error": errorish[0][1],
        "preceding": [],
        "following": [text for _, text in errorish[1:5]],
        "line": errorish[0][0],
    }


def _extract_archive(
    data: bytes,
    output_dir: str,
    test_set_id: str,
    want: Callable[[str], bool] | None = None,
) -> list[str]:
    """Extract a download_logs archive; return the paths of its files.

    ``want`` picks members by name.  An archive that is neither zip nor
    tar.gz is saved whole for manual inspection.
    """
    import tarfile
    import zipfile
    from io import BytesIO

    os.makedirs(output_dir, exist_ok=True)
    extracted: list[str] = []
    try:
        with zipfile.ZipFile(BytesIO(data)) as zf:
            for name in zf.namelist():
                if want and not want(name):
                    continue
                zf.extract(name, output_dir)
                extracted.append(os.path.join(output_dir, name))
        return extracted
    except zipfile.BadZipFile:
        pass
    try:
        with tarfile.open(fileobj=BytesIO(data), mode="r:gz") as tf:
            members = [
                m for m in tf.getmembers()
                if not want or want(m.name)
            ]
            tf.extractall(output_dir, members=members)
            return [
                os.path.join(output_dir, m.name)
                for m in members if m.isfile()
            ]
    except Exception:
        raw_path = os.path.join(output_dir, f"{test_set_id}.bin")
        with open(raw_path, "wb") as f:
            f.write(data)
        return [raw_path]


def _find_cleanup_error(
    client: MalooClient, test_set_id: str, suite: str
) -> dict[str, Any]:
    """Download a test set's logs and pull the cleanup error out of them.

    Returns {"cleanup_error": ...} or, when there is none to give,
    {"cleanup_error": None, "cleanup_error_warning": why}.
    """
    try:
        data = client.download_logs(test_set_id)
    except Exception as exc:
        return {
            "cleanup_error": None,
            "cleanup_error_warning": f"log download failed: {exc}",
        }

    def is_suite_log(name: str) -> bool:
        return ".suite_log" in os.path.basename(name)

    with tempfile.TemporaryDirectory(prefix="maloo_cleanup_") as tmp:
        paths = [
            p for p in _extract_archive(data, tmp, test_set_id, is_suite_log)
            if is_suite_log(p) and os.path.isfile(p)
        ]
        if not paths:
            return {
                "cleanup_error": None,
                "cleanup_error_warning": "no suite_log in the test set's logs",
            }
        # The suite's own log first; any other is a fallback.
        paths.sort(key=lambda p: not os.path.basename(p).startswith(suite + "."))
        for path in paths:
            with open(path, encoding="utf-8", errors="replace") as f:
                found = _parse_cleanup_error(f)
            if found:
                return {
                    "cleanup_error": {
                        **found, "suite_log": os.path.basename(path),
                    },
                }
    return {
        "cleanup_error": None,
        "cleanup_error_warning": (
            "no error found after 'start cleanup' in "
            + ", ".join(os.path.basename(p) for p in paths)
        ),
    }


@main.command()
@click.argument("session_url")
@click.option(
    "--cleanup-error", is_flag=True,
    help="For a failed test_cleanup, download its test set's logs and put "
         "the error that ended cleanup in the row as cleanup_error",
)
@click.option("--pretty", is_flag=True, help="Pretty-print JSON")
def failures(session_url: str, cleanup_error: bool, pretty: bool) -> None:
    """Show failed subtests for a test session.

    Drills into each failed test set and shows the individual
    subtest failures with error messages.

    A failed test_cleanup reports Autotest's timeout, not its error, and
    carries a note saying so.  --cleanup-error downloads that test set's
    logs (tens of MB) into a temporary directory, removed afterwards, and
    puts the first FAIL line after "start cleanup" in the suite log, with
    the lines before it, in the row as cleanup_error.  If it cannot,
    cleanup_error is null and cleanup_error_warning says why.

    A test set id shows the failures of the session that holds it, and
    "resolved_from" says so, as in `maloo session`.

    Each suite carries its "test_set_script_id" and each failed subtest
    its "sub_test_script_id": the IDs of the suite and the test that
    the Maloo search page takes.
    """
    given_id = _extract_session_id(session_url)
    client = _make_client()
    sid, data, resolved = _session_for(client, given_id, "failures", pretty)
    extra = {"resolved_from": resolved} if resolved else {}

    test_sets = client.get_test_sets(sid)
    set_names = client.resolve_test_set_names(test_sets)

    failed_sets = [ts for ts in test_sets if ts["status"] in _FAILED]

    if not failed_sets:
        env = success_response(
            {"session_id": sid, "message": "No failures found",
             "failed_suites": [], **extra},
            TOOL_NAME, "failures",
        )
        _output(env, pretty)
        return

    failed_suites = []
    for ts in failed_sets:
        suite_name = set_names.get(ts.get("test_set_script_id", ""), "unknown")
        subtests = [
            st for st in client.get_subtests(test_set_id=ts["id"])
            if st["status"] in _FAILED
        ]
        # One request per name: a failed sanity run has a thousand subtests.
        subtest_names = client.resolve_subtest_names(subtests)

        failed_subtests = []
        for st in subtests:
            st_name = subtest_names.get(
                st.get("sub_test_script_id", ""), f"order_{st.get('order', '?')}"
            )
            row = {
                "id": st.get("id"),
                "name": st_name,
                "sub_test_script_id": st.get("sub_test_script_id"),
                "status": st["status"],
                "error": st.get("error", ""),
                "duration": st.get("duration"),
                "return_code": st.get("return_code"),
            }
            if st_name == "test_cleanup":
                row["note"] = _CLEANUP_NOTE.format(suite=suite_name, id=ts["id"])
                if cleanup_error:
                    row.update(_find_cleanup_error(client, ts["id"], suite_name))
            failed_subtests.append(row)

        failed_suites.append({
            "suite": suite_name,
            "suite_id": ts["id"],
            "test_set_script_id": ts.get("test_set_script_id"),
            "status": ts["status"],
            "failed_count": ts.get("sub_tests_failed_count", 0),
            "total_count": ts.get("sub_tests_count", 0),
            "failed_subtests": failed_subtests,
            "logs_cmd": f"maloo logs {ts['id']}",
        })

    result = {
        "session_id": sid,
        "test_group": data.get("test_group"),
        "test_name": data.get("test_name"),
        "failed_suites": failed_suites,
        **extra,
    }

    suite_ids = [s["suite_id"] for s in failed_suites[:1]]
    next_actions = [
        "maloo subtests <suite_id> -- get all subtests for a suite",
    ]
    for suite_id in suite_ids:
        next_actions.append(
            f"maloo logs {suite_id} -- download test logs"
        )

    env = success_response(result, TOOL_NAME, "failures", next_actions)
    _output(env, pretty)


@main.command()
@click.argument("test_set_id")
@click.option("--status", type=str, default="FAIL",
              help="Filter by status (PASS/FAIL/SKIP/CRASH). Default: FAIL")
@click.option("--all", "show_all", is_flag=True,
              help="Show all subtests (override --status filter)")
@click.option("--pretty", is_flag=True, help="Pretty-print JSON")
def subtests(test_set_id: str, status: str | None, show_all: bool, pretty: bool) -> None:
    """Show subtests for a test set (suite).

    By default shows only FAIL subtests. Use --all to see everything,
    or --status PASS/SKIP/CRASH to filter differently.

    TEST_SET_ID is the UUID of the test set.  A test session id is
    refused with INVALID_INPUT; `maloo session` lists its test sets.
    """
    client = _make_client()

    ts = client.get_test_set(test_set_id)
    if not ts:
        _refuse_session_id(client, test_set_id, "test set", "subtests", pretty)
        _error(ErrorCode.NOT_FOUND, f"Test set {test_set_id} not found", "subtests", pretty)

    all_subtests = client.get_subtests(test_set_id=test_set_id)
    subtest_names = client.resolve_subtest_names(all_subtests)

    # Resolve suite name
    suite_name = "unknown"
    if ts.get("test_set_script_id"):
        script = client.get_test_set_script(ts["test_set_script_id"])
        if script:
            suite_name = script["name"]

    active_filter = None if show_all else status
    items = []
    for st in all_subtests:
        if active_filter and st["status"] != active_filter.upper():
            continue
        st_name = subtest_names.get(
            st.get("sub_test_script_id", ""), f"order_{st.get('order', '?')}"
        )
        item = {
            "id": st.get("id"),
            "name": st_name,
            "status": st["status"],
            "error": st.get("error", ""),
            "duration": st.get("duration"),
            "return_code": st.get("return_code"),
            "order": st.get("order"),
        }
        if st_name == "test_cleanup" and st["status"] in _FAILED:
            item["note"] = _CLEANUP_NOTE.format(suite=suite_name, id=test_set_id)
        items.append(item)

    result = {
        "test_set_id": test_set_id,
        "suite": suite_name,
        "suite_status": ts["status"],
        "total": len(all_subtests),
        "shown": len(items),
        "filter": active_filter,
        "subtests": items,
    }

    env = success_response(result, TOOL_NAME, "subtests")
    _output(env, pretty)


@main.command()
@click.argument("review_id", type=int)
@click.option("--patch", type=int, default=None,
              help="Patchset number (default: the review's current/latest patchset)")
@click.option(
    "--commit", "commit_id", default=None,
    help="Revision SHA of the patchset to look up directly, skipping "
         "auto-resolution via Gerrit (e.g. from `gerrit info <review>`)",
)
@click.option("--all-patchsets", is_flag=True,
              help="Fetch sessions for every patchset instead of just one "
                   "(can be very slow on heavily-retested reviews)")
@click.option("--pretty", is_flag=True, help="Pretty-print JSON")
def review(
    review_id: int, patch: int | None, commit_id: str | None,
    all_patchsets: bool, pretty: bool,
) -> None:
    """Find test sessions for a Gerrit review.

    REVIEW_ID is the Gerrit change number.  Maloo stores no change
    number to query -- code_reviews carries only a commit hash -- so
    the patchset is resolved to its revision SHA automatically via
    Gerrit's REST API, with the gerrit CLI's login when one is set.  Pass --commit <sha> to query an exact
    revision directly instead (e.g. from `gerrit info <review>`).

    By default only the review's current (latest) patchset is queried.
    Use --patch to look at a specific patchset, or --all-patchsets to
    fetch sessions across every patchset ever uploaded (slow for
    reviews with many patchsets/retests).
    """
    client = _make_client()

    if not commit_id:
        try:
            revisions, current = get_patchset_revisions(review_id)
        except GerritLookupError as exc:
            _error(
                ErrorCode.RESOLVE_FAILED,
                f"Could not resolve Gerrit change {review_id}: {exc}. "
                f"Pass --commit <sha> directly, e.g. from "
                f"`gerrit info {review_id}`.",
                "review", pretty,
            )
            return
        if not all_patchsets:
            if patch is None:
                patch = current
            commit_id = revisions.get(patch)
            if commit_id is None:
                _error(
                    ErrorCode.RESOLVE_FAILED,
                    f"Gerrit change {review_id} has no patchset {patch} "
                    f"(current is {current}).",
                    "review", pretty,
                )
                return

    try:
        if all_patchsets and not commit_id:
            sessions = []
            seen_ids: set[str] = set()
            for _, commit in sorted(revisions.items()):
                try:
                    patch_sessions = client.find_sessions_by_commit(commit)
                except Exception:
                    # One patchset's lookup hiccuping (network blip,
                    # unresolvable/empty patchset) shouldn't abort the
                    # whole --all-patchsets scan.
                    continue
                for s in patch_sessions:
                    if s.get("id") not in seen_ids:
                        seen_ids.add(s.get("id"))
                        sessions.append(s)
        else:
            sessions = client.find_sessions_by_commit(commit_id)
    except Exception as exc:
        _fail(exc, "review", pretty)
        return

    if not sessions:
        env = success_response(
            {"review_id": review_id, "patch": patch, "commit": commit_id,
             "message": "No test sessions found", "sessions": []},
            TOOL_NAME, "review",
        )
        _output(env, pretty)
        return

    items = []
    for s in sessions:
        items.append({
            "session_id": s.get("id"),
            "test_group": s.get("test_group"),
            "test_name": s.get("test_name"),
            "idx": s.get("idx"),
            "test_host": s.get("test_host"),
            "submission": s.get("submission"),
            "enforcing": s.get("enforcing"),
            "passed": s.get("test_sets_passed_count", 0),
            "failed": s.get("test_sets_failed_count", 0),
            "total": s.get("test_sets_count", 0),
            "duration": s.get("duration"),
            "url": f"{client.config.base_url}/test_sessions/{s.get('id')}",
        })

    result = {
        "review_id": review_id,
        "patch": patch,
        "commit": commit_id,
        "session_count": len(items),
        "sessions": items,
    }

    next_actions = []
    failed = [s for s in items if s["failed"] > 0]
    for f in failed[:3]:
        next_actions.append(
            f"maloo failures {f['session_id']} -- failures for {f['test_group']}"
        )

    env = success_response(result, TOOL_NAME, "review", next_actions or None)
    _output(env, pretty)


def _link_state(link: dict[str, Any]) -> str:
    """A bug link's state from Maloo's ``valid``: true, null or false."""
    if "valid" not in link:
        return "unknown"
    valid = link["valid"]
    if valid is True:
        return "accepted"
    if valid is False:
        return "rejected"
    return "pending"


@main.command()
@click.argument("buggable_id")
@click.option(
    "--direct-only", is_flag=True,
    help="Only links on BUGGABLE_ID itself, not on its child subtests",
)
@click.option(
    "--related", is_flag=True, hidden=True,
    help="Accepted for old invocations; child subtest links are the default",
)
@click.option("--pretty", is_flag=True, help="Pretty-print JSON")
def bugs(buggable_id: str, direct_only: bool, related: bool, pretty: bool) -> None:
    """Show bug links for a test set or subtest.

    BUGGABLE_ID is the UUID of a test set or subtest.  A test set's failure
    is usually linked on the failed subtest rather than on the set -- Maloo
    auto-links DCO tickets there -- so links on its child subtests are
    included unless --direct-only.  Each link gives its ticket, its state
    (accepted, pending or rejected) and the subtest it is attached to.

    Its "status" and "summary" are both Maloo's own copy of the ticket,
    taken when the link was made and never refreshed: an Open ticket can
    read Abandoned here, and a renamed one keeps its old title.  Ask
    `jira get` for either before acting on it.  Maloo also auto-links by
    signature, which mislinks: a link to a ticket with nothing to do with
    the test is ordinary, and its origin is not in the API to report.
    """
    client = _make_client()
    found = client.get_bug_links(buggable_id)
    if not direct_only:
        found += client.get_bug_links(buggable_id, related=True)
    # The related query repeats the direct links, and Maloo can return one
    # subtest's link twice over; neither is a second link.
    links: list[dict[str, Any]] = []
    seen = set()
    for link in found:
        key = (link.get("id"), link.get("jira"), link.get("valid"))
        if key not in seen:
            seen.add(key)
            links.append(link)

    # A link record's id is the test set or subtest it is attached to.
    subtest_names: dict[str, str | None] = {}
    items = []
    for link in links:
        attached = str(link.get("id") or buggable_id)
        subtest = None
        if attached != buggable_id:
            if attached not in subtest_names:
                row = client.get_subtest(attached)
                script = (
                    client.get_sub_test_script(row["sub_test_script_id"])
                    if row and row.get("sub_test_script_id") else None
                )
                subtest_names[attached] = script["name"] if script else None
            subtest = subtest_names[attached]
        items.append({
            **link,
            "ticket": link.get("jira") or link.get("bug_upstream_id") or "",
            "state": _link_state(link),
            "buggable_id": attached,
            "subtest": subtest,
        })

    if not items:
        _refuse_session_id(
            client, buggable_id, "test set or subtest", "bugs", pretty
        )

    result = {
        "buggable_id": buggable_id,
        "count": len(items),
        "bug_links": items,
    }

    next_actions = [
        "maloo link-bug <test_set_id> <JIRA_TICKET> -- associate a bug with a test failure",
    ]

    env = success_response(result, TOOL_NAME, "bugs", next_actions)
    _output(env, pretty)


@main.command(name="link-bug")
@click.argument("buggable_id")
@click.argument("jira_ticket")
@_buggable_type_option
@click.option(
    "--state", type=click.Choice(["accepted", "pending"]),
    default="accepted", help="Bug link state (default: accepted)")
@click.option("--pretty", is_flag=True, help="Pretty-print JSON")
def link_bug(
    buggable_id: str,
    jira_ticket: str,
    buggable_type: str | None,
    state: str,
    pretty: bool,
) -> None:
    """Associate a JIRA bug with a test set or subtest.

    This marks a test failure as a known bug so it doesn't
    block patch landing.

    The link is read back after it is made, and "state" is the state Maloo
    stored.  Maloo answers OK to a link for a ticket the target already
    carries and leaves that link as it was, so a pending link Maloo made
    by signature stays pending.  Asked for an accepted link, link-bug then
    accepts that pending one as the web UI's Accept does, and reports
    "previous_state": "pending" (LINK_ACCEPT_FAILED if that fails).  Only
    run it once the failure is checked to be the ticket's.  Any other
    stored state -- a rejected link, or an accepted one asked to be
    pending -- is an error (LINK_STATE_MISMATCH).  If the read-back itself
    fails, the link was requested but its state is unknown: "state" is
    null and "warning" says so.

    Link a failed subtest by its own id unless the cause is outside the
    test (a previous test's leftovers, an infrastructure fault); then
    link the test set.

    \b
    Examples:
      maloo link-bug <subtest_id> LU-12345
      maloo link-bug <test_set_id> LU-12345

    A test session id is refused with INVALID_INPUT before anything is
    sent.
    """
    client = _make_client()
    buggable_class = _resolve_buggable(
        client, buggable_id, buggable_type, "link-bug", pretty)
    resp = client.create_bug_link(
        buggable_class=buggable_class,
        buggable_id=buggable_id,
        bug_upstream_id=jira_ticket,
        bug_state=state,
    )
    if not resp.startswith("OK"):
        _error(ErrorCode.LINK_FAILED, resp, "link-bug", pretty)

    result: dict[str, Any] = {
        "success": True,
        "buggable_class": buggable_class,
        "buggable_id": buggable_id,
        "bug": jira_ticket,
        "requested_state": state,
        "state": None,
        "response": resp,
    }
    check = f"maloo bugs {buggable_id} --direct-only"

    def stored_states() -> list[str] | None:
        try:
            links = client.get_bug_links(buggable_id)
        except Exception as exc:
            result["warning"] = (
                f"Maloo answered {resp!r} but reading the link back failed "
                f"({exc}), so its state is unconfirmed. Check it with "
                f"`{check}`."
            )
            env = success_response(result, TOOL_NAME, "link-bug", [check])
            _output(env, pretty)
            return None
        return sorted({
            _link_state(link) for link in links
            if (link.get("jira") or link.get("bug_upstream_id") or "").upper()
            == jira_ticket.upper()
            and str(link.get("id") or buggable_id) == buggable_id
        })

    stored = stored_states()
    if stored is None:
        return

    if state == "accepted" and state not in stored and "pending" in stored:
        try:
            ref = client.review_bug_link(
                buggable_class, buggable_id, jira_ticket, "Accepted"
            )
        except Exception as exc:
            _error(
                ErrorCode.LINK_ACCEPT_FAILED,
                f"{buggable_id} already carries a pending {jira_ticket} "
                f"link, and accepting it failed: {exc}",
                "link-bug", pretty,
                {"buggable_id": buggable_id, "bug": jira_ticket,
                 "stored_states": stored, "response": resp},
            )
        result["previous_state"] = "pending"
        result["bug_reference_id"] = ref
        stored = stored_states()
        if stored is None:
            return
        if state not in stored:
            _error(
                ErrorCode.LINK_ACCEPT_FAILED,
                f"Maloo took the Accept of the pending {jira_ticket} link on "
                f"{buggable_id}, but it reads back as {'/'.join(stored)}. "
                f"Check it with `{check}`.",
                "link-bug", pretty,
                {"buggable_id": buggable_id, "bug": jira_ticket,
                 "stored_states": stored, "bug_reference_id": ref},
            )

    if state in stored:
        result["state"] = state
        env = success_response(result, TOOL_NAME, "link-bug")
        _output(env, pretty)
        return

    details = {
        "buggable_id": buggable_id,
        "bug": jira_ticket,
        "requested_state": state,
        "stored_states": stored,
        "response": resp,
    }
    if not stored:
        _error(
            ErrorCode.LINK_NOT_STORED,
            f"Maloo answered {resp!r} but {buggable_id} carries no "
            f"{jira_ticket} link on reading it back. Check the id and "
            f"--type, and `{check}`.",
            "link-bug", pretty, details,
        )
    _error(
        ErrorCode.LINK_STATE_MISMATCH,
        f"Maloo answered {resp!r} but the {jira_ticket} link on "
        f"{buggable_id} is {'/'.join(stored)}, not {state}: it already "
        "existed, and link-bug only accepts a pending link. "
        "`maloo reject-bug` rejects a link or resets it to pending.",
        "link-bug", pretty, details,
    )


@main.command(name="reject-bug")
@click.argument("buggable_id")
@click.argument("jira_ticket")
@_buggable_type_option
@click.option(
    "--reset", is_flag=True,
    help="Set the link back to pending instead of rejecting it")
@click.option("--pretty", is_flag=True, help="Pretty-print JSON")
def reject_bug(
    buggable_id: str,
    jira_ticket: str,
    buggable_type: str | None,
    reset: bool,
    pretty: bool,
) -> None:
    """Reject a bug link on a test set or subtest, or reset it to pending.

    Maloo has no way to delete a link; rejecting it is how the web UI takes
    a wrong one back, and a rejected link no longer covers the failure.
    --reset makes an accepted link pending again, as the UI's Reset does.
    Either works on a link however it was made, Maloo's own auto-links
    included, so check the link is wrong before rejecting it.  The link
    is read back afterwards and "state" is what Maloo stored.

    \b
    Examples:
      maloo reject-bug <subtest_id> LU-9
      maloo reject-bug <test_set_id> LU-12345 --reset
    """
    client = _make_client()
    buggable_class = _resolve_buggable(
        client, buggable_id, buggable_type, "reject-bug", pretty)
    target = "pending" if reset else "rejected"
    check = f"maloo bugs {buggable_id} --direct-only"
    details: dict[str, Any] = {"buggable_id": buggable_id, "bug": jira_ticket}

    def stored_states() -> list[str]:
        return sorted({
            _link_state(link) for link in client.get_bug_links(buggable_id)
            if (link.get("jira") or link.get("bug_upstream_id") or "").upper()
            == jira_ticket.upper()
            and str(link.get("id") or buggable_id) == buggable_id
        })

    stored = stored_states()
    if not stored:
        _error(
            ErrorCode.LINK_NOT_STORED,
            f"{buggable_id} carries no {jira_ticket} link. Check the id "
            f"and `{check}`.",
            "reject-bug", pretty, details,
        )
    result: dict[str, Any] = {
        "success": True,
        "buggable_class": buggable_class,
        "buggable_id": buggable_id,
        "bug": jira_ticket,
        "previous_state": "/".join(stored),
        "state": target,
    }
    if stored == [target]:
        _output(success_response(result, TOOL_NAME, "reject-bug"), pretty)
        return
    try:
        result["bug_reference_id"] = client.review_bug_link(
            buggable_class, buggable_id, jira_ticket,
            "Pending" if reset else "Rejected",
        )
    except Exception as exc:
        _error(
            ErrorCode.LINK_REVIEW_FAILED,
            f"Setting the {jira_ticket} link on {buggable_id} to {target} "
            f"failed: {exc}",
            "reject-bug", pretty, {**details, "stored_states": stored},
        )
    try:
        after = stored_states()
    except Exception as exc:
        result["state"] = None
        result["warning"] = (
            f"Maloo took the change, but reading the link back failed ({exc}), "
            f"so its state is unconfirmed. Check it with `{check}`."
        )
        _output(success_response(result, TOOL_NAME, "reject-bug", [check]), pretty)
        return
    if target not in after:
        _error(
            ErrorCode.LINK_REVIEW_FAILED,
            f"Maloo took the change of the {jira_ticket} link on {buggable_id}, "
            f"but it reads back as {'/'.join(after) or 'gone'}. Check it with "
            f"`{check}`.",
            "reject-bug", pretty, {**details, "stored_states": after},
        )
    _output(success_response(result, TOOL_NAME, "reject-bug"), pretty)


@main.command(name="raise-bug")
@click.argument("buggable_id")
@click.option(
    "--project", default="LU",
    help="Jira project (default: LU)")
@click.option(
    "--summary", default="",
    help="Required. For a real test failure: '<suite> test_<n>: "
         "<@@@@@@ FAIL message>'")
@click.option(
    "--description", default="",
    help="Required. Triage details, added to Maloo's default "
         "description (test set link, error, session details)")
@click.option(
    "--component", default="",
    help="Jira component, for a project whose form lists components")
@click.option(
    "--version", "version", default="",
    help="Affected version, for a project whose form lists versions")
@_buggable_type_option
@click.option("--pretty", is_flag=True, help="Pretty-print JSON")
def raise_bug(
    buggable_id: str,
    project: str,
    summary: str,
    description: str,
    component: str,
    version: str,
    buggable_type: str | None,
    pretty: bool,
) -> None:
    """Raise a new Jira bug via Maloo and link it to the test failure.

    Uses Maloo's "Raise bug" web form, which creates the Jira issue and
    links it to BUGGABLE_ID.  Give the failed subtest's id unless the
    cause is outside the test (a previous test's leftovers, an
    infrastructure fault); then give the test set's.  The type is
    worked out from the id.

    --summary is used as given.  --description goes in place of the
    placeholder at the end of Maloo's default description, which
    already has the test set link, the subtest's error and the session
    details.

    \b
    Examples:
      maloo raise-bug <subtest_id> \\
          --summary 'sanity test_81a: wrong size 4096 != 8192' \\
          --description 'Not the patch: fails on master since ...'
      maloo raise-bug <subtest_id> --project <project> \\
          --version <version> --component <component> \\
          --summary ... --description ...

    Every missing or bad value -- --summary, --description, --project,
    and --version and --component for a project that needs them -- is
    named in one INVALID_INPUT error, with the choices, before
    anything is sent.
    A test session id is refused the same way.
    """
    client = _make_client()
    buggable_type = _resolve_buggable(
        client, buggable_id, buggable_type, "raise-bug", pretty)
    try:
        result = client.raise_bug(
            buggable_id=buggable_id,
            buggable_type=buggable_type,
            project=project,
            summary=summary,
            description=description,
            component=component,
            version=version,
        )
        result["buggable_id"] = buggable_id
        result["buggable_type"] = buggable_type
        result["project"] = project
        env = success_response(result, TOOL_NAME, "raise-bug")
        _output(env, pretty)
    except ToolError as exc:
        _error(exc.code, exc.message, "raise-bug", pretty,
               details=exc.details or None, exit_code=exc.exit_code)
    except RuntimeError as exc:
        _error(ErrorCode.RAISE_BUG_FAILED, str(exc), "raise-bug", pretty)
    except Exception as exc:
        _fail(exc, "raise-bug", pretty)


@main.command()
@click.option("--branch", type=str, default=None,
              help="Filter by branch (trigger_job), e.g. lustre-master")
@click.option("--days", type=int, default=7,
              help="Number of days to look back (default: 7)")
@click.option("--host", type=str, default=None,
              help="Filter by test host name")
@click.option("--failed", is_flag=True, default=False,
              help="Only show sessions with failures")
@click.option("--limit", type=int, default=20,
              help="Max sessions to return (default: 20)")
@click.option("--pretty", is_flag=True, help="Pretty-print JSON")
def sessions(
    branch: str | None,
    days: int,
    host: str | None,
    failed: bool,
    limit: int,
    pretty: bool,
) -> None:
    """List and search test sessions.

    Shows recent test sessions, optionally filtered by branch,
    host, or failure status.

    \b
    Examples:
      maloo sessions --branch lustre-master
      maloo sessions --branch lustre-master --failed --days 14
      maloo sessions --host onyx-53vm1 --days 3
      maloo sessions --limit 50
    """
    client = _make_client()

    today = datetime.now(timezone.utc).date()
    from_date = (today - timedelta(days=days)).strftime("%Y-%m-%d")
    to_date = today.strftime("%Y-%m-%d")

    params: dict[str, Any] = {
        "from": from_date,
        "to": to_date,
    }
    if branch:
        params["trigger_job"] = branch
    if host:
        params["test_host"] = host
    if failed:
        params["test_sets_failed"] = "true"

    try:
        raw = client.get_sessions(params, max_records=limit)
    except Exception as exc:
        _fail(exc, "sessions", pretty)
        return

    items = []
    for s in raw:
        items.append({
            "session_id": s.get("id"),
            "test_group": s.get("test_group"),
            "test_name": s.get("test_name"),
            "idx": s.get("idx"),
            "test_host": s.get("test_host"),
            "submission": s.get("submission"),
            "enforcing": s.get("enforcing"),
            "passed": s.get("test_sets_passed_count", 0),
            "failed": s.get("test_sets_failed_count", 0),
            "aborted": s.get("test_sets_aborted_count", 0),
            "total": s.get("test_sets_count", 0),
            "duration": s.get("duration"),
            "trigger_job": s.get("trigger_job"),
            "url": f"{client.config.base_url}/test_sessions/{s.get('id')}",
        })

    filters = {}
    if branch:
        filters["branch"] = branch
    if host:
        filters["host"] = host
    if failed:
        filters["failed_only"] = True

    result = {
        "period": f"{from_date} to {to_date}",
        "days": days,
        "filters": filters,
        "count": len(items),
        "sessions": items,
    }

    next_actions = []
    if items:
        next_actions.append(
            f"maloo session {items[0]['session_id']}"
            f" -- details for most recent session"
        )
        has_failed = [s for s in items if s["failed"] > 0]
        if has_failed:
            next_actions.append(
                f"maloo failures {has_failed[0]['session_id']}"
                f" -- see failures"
            )

    env = success_response(result, TOOL_NAME, "sessions", next_actions or None)
    _output(env, pretty)


FAILURE_STATUSES = ("FAIL", "TIMEOUT", "CRASH")


def _test_history_by_failures(
    client: MalooClient,
    test_name: str,
    branch: str,
    suite: str,
    suite_script_id: str,
    days: int,
    limit: int,
    from_date: str,
    to_date: str,
    pretty: bool,
) -> None:
    """test-history's default path: every failure of the range.

    One filtered read of the failed runs for each script ID and status,
    not a walk of sessions, and a best-effort count of the suite's runs.
    No pass is counted, and no read goes out with no status: it costs
    the server about 30 s a day for a heavy test.
    """
    job = None if branch == "all" else branch
    where = "on any job" if job is None else f"on {branch}"
    try:
        script_ids = client.find_sub_test_script_ids(
            test_name, suite_script_id)
        if not script_ids:
            _error(
                ErrorCode.NOT_FOUND,
                f"No test named {test_name} in suite {suite}",
                "test-history", pretty,
            )
        total, entries, all_jobs_failures = client.get_failed_subtests(
            script_ids=script_ids,
            statuses=list(FAILURE_STATUSES),
            from_date=from_date,
            to_date=to_date,
            job=job,
            limit=max(limit, 0),
        )
        suite_count = client.count_suite_runs(
            suite_script_id, from_date, to_date, days)
    except Exception as exc:
        _fail(exc, "test-history", pretty)
        return

    history = []
    for e in entries:
        row = e["subtest"]
        sess = e["session"] or {}
        submission = sess.get("submission") or ""
        history.append({
            "date": (submission or row.get("created_at") or "")[:10],
            "status": row.get("status"),
            "error": (row.get("error") or "")[:200],
            "duration": row.get("duration"),
            "test_host": sess.get("test_host") or "",
            "session_id": row.get("test_session_id"),
            "test_set_id": row.get("test_set_id"),
            "review": e["review"],
            "job": sess.get("trigger_job"),
            "bugs": [
                {
                    "ticket": b.get("jira") or b.get("bug_upstream_id") or "",
                    "state": _link_state(b),
                }
                for b in e["bug_links"]
            ],
        })

    runs = suite_count["runs"] if suite_count else None
    exact = suite_count["exact"] if suite_count else None
    result: dict[str, Any] = {
        "test_name": test_name,
        "branch": branch,
        "suite": suite,
        "period": f"{from_date} to {to_date}",
        "days": days,
        "sessions_scanned": None,
        "sessions_with_suite": None,
        "occurrences": total,
        "summary": {
            "pass": None,
            "fail": total,
            "skip": None,
            "fail_rate_pct": None,
        },
        "all_jobs": {
            "failures": all_jobs_failures,
            "suite_runs": runs,
            "suite_runs_exact": exact,
            "fail_rate_pct": (
                round(100 * all_jobs_failures / runs, 2) if runs else None
            ),
        },
        "history": history,
        "note": "This list counts failures only, from the whole range. "
                "Pass counts and pass entries need --all, which reads "
                "only the newest --sessions sessions. all_jobs.suite_runs "
                "counts runs of the suite, so it is too high for a test "
                "that some configurations skip.",
    }
    warnings = []
    if suite_count is None:
        warnings.append(
            "Maloo did not give the count of suite runs in time, so "
            "all_jobs has no suite_runs and no rate. A second try can be "
            "fast."
        )
    if total == 0:
        if suite_count is None:
            warnings.append(
                f"No failure of {test_name} is recorded {where}; whether "
                f"suite {suite} ran in the range is not known."
            )
        elif suite_count["seen"]:
            warnings.append(
                f"Suite {suite} ran in the range, but no failure of "
                f"{test_name} is recorded {where}."
            )
        else:
            warnings.append(
                f"Suite {suite} did not run in the range "
                f"{from_date} to {to_date}, so this is no data, not a "
                f"clean record."
            )
    if warnings:
        result["warning"] = " ".join(warnings)

    next_actions = []
    if history:
        top = history[0]
        next_actions.append(
            f"maloo failures {top['session_id']}"
            f" -- see all failures in the newest session"
        )
        next_actions.append(
            f"maloo bugs {top['test_set_id']} -- check bug links"
        )
    env = success_response(
        result, TOOL_NAME, "test-history", next_actions or None)
    _output(env, pretty)


@main.command(name="test-history")
@click.argument("test_name")
@click.option("--branch", type=str, default="lustre-master",
              help="Name of a test job, not a Git branch (default: "
                   "lustre-master; e.g. lustre-reviews, or a review job "
                   "of another branch family); 'all' keeps every job "
                   "(default path only)")
@click.option("--suite", type=str, default=None,
              help="Suite name (e.g. sanity, replay-single); with it "
                   "and without --all the default path is used")
@click.option("--days", type=int, default=14,
              help="Number of days to look back (default: 14)")
@click.option("--sessions", "max_sessions", type=int, default=30,
              help="Max sessions containing the suite to examine "
                   "(default: 30); up to 5x that many are scanned to "
                   "find them; used by --all and by a run without --suite")
@click.option("--all", "show_all", is_flag=True,
              help="Walk the newest sessions and include PASS entries "
                   "and the pass/fail counts")
@click.option("--limit", type=int, default=10,
              help="Max history entries to return (default: 10)")
@click.option("--pretty", is_flag=True, help="Pretty-print JSON")
def test_history(
    test_name: str,
    branch: str,
    suite: str | None,
    days: int,
    max_sessions: int,
    show_all: bool,
    limit: int,
    pretty: bool,
) -> None:
    """Show the history of a specific test.

    With --suite and without --all (the default), the command lists
    each failure (FAIL, TIMEOUT or CRASH) of the test over the whole
    --days range, newest first, complete: it does not walk sessions,
    so the window is the range, not the session limit.  Each entry
    names its "job", the Gerrit change and patchset its session tested
    under "review" (null for a branch run), and the bug links of the
    subtest under "bugs".  "summary.fail" and "occurrences" count the
    failures on the job in --branch before --limit.  The command counts
    no pass: "pass", "skip", "fail_rate_pct", "sessions_scanned" and
    "sessions_with_suite" are null.

    "all_jobs" says how rare the failure is: "failures" on every job,
    "suite_runs" (the runs of the suite in the range on every job) and
    "fail_rate_pct", such as 2 failures in about 6000 runs of the
    suite.  It reads at most 3 pages of the suite's test sets.  When
    "suite_runs_exact" is false, the count is an estimate from the rows
    read.  It is best effort: if Maloo is slow, those two values are
    null and a "warning" says so.  A test that some configurations
    skip has fewer runs than its suite, so the rate is too low.

    --all gives the pass entries and the pass and fail counts of the
    newest --sessions sessions of the job instead.  On a busy job those
    sessions can be from one day, so --all cannot show weeks.  Without
    --suite, or with an unknown suite, the command does the same walk.

    Cost of the default path: 2 reads to find the suite and the test,
    one for each script ID and status, one for each distinct session
    of a failure when --branch names a job (--branch all skips these),
    at most 3 for the suite count, and up to 3 for each entry printed
    (session, review, bug links), so --limit bounds those.

    --branch takes the name of a test job (lustre-reviews,
    lustre-master, a review job of another branch family), not a Git
    branch.  --branch all, with --suite and without --all, keeps every
    job.

    \b
    TEST_NAME is the subtest name (e.g. test_39b).

    \b
    Examples:
      maloo test-history test_39b --suite sanity --days 30
      maloo test-history test_39b --suite sanity --branch lustre-reviews
      maloo test-history test_39b --suite sanity --branch all --days 7
      maloo test-history test_39b --suite sanity --all --sessions 50
      maloo test-history test_1b --branch lustre-reviews
    """
    client = _make_client()

    today = datetime.now(timezone.utc).date()
    from_date = (today - timedelta(days=days)).strftime("%Y-%m-%d")
    to_date = today.strftime("%Y-%m-%d")

    if suite and not show_all:
        try:
            suite_script_id = client.find_test_set_script_id(suite)
        except Exception as exc:
            _fail(exc, "test-history", pretty)
            return
        # An unknown suite falls through to the walk, as it always did.
        if suite_script_id:
            _test_history_by_failures(
                client, test_name, branch, suite, suite_script_id,
                days, limit, from_date, to_date, pretty,
            )
            return

    try:
        history, resolved_suite, stats = client.get_test_history(
            test_name=test_name,
            trigger_job=branch,
            from_date=from_date,
            to_date=to_date,
            suite=suite,
            max_sessions=max_sessions,
        )
    except Exception as exc:
        _fail(exc, "test-history", pretty)
        return

    # Compute summary stats
    total = len(history)
    pass_count = sum(1 for h in history if h["status"] == "PASS")
    fail_count = sum(1 for h in history if h["status"] in ("FAIL", "CRASH", "TIMEOUT"))
    skip_count = sum(1 for h in history if h["status"] == "SKIP")
    fail_rate = (fail_count / total * 100) if total > 0 else 0.0

    # Filter history entries: default to failures only
    if show_all:
        filtered = history
    else:
        filtered = [h for h in history if h["status"] in ("FAIL", "CRASH", "TIMEOUT")]

    # Apply limit
    filtered = filtered[:limit]
    reviews = {
        sid: client.get_session_review(sid)
        for sid in {h["session_id"] for h in filtered}
    }

    no_data = total == 0

    result = {
        "test_name": test_name,
        "branch": branch,
        "suite": resolved_suite or suite,
        "period": f"{from_date} to {to_date}",
        "days": days,
        "sessions_scanned": stats["sessions_scanned"],
        "sessions_with_suite": stats["sessions_with_suite"],
        "occurrences": total,
        "summary": {
            "pass": pass_count,
            "fail": fail_count,
            "skip": skip_count,
            "fail_rate_pct": None if no_data else round(fail_rate, 1),
        },
        "history": [
            {
                "date": h["submission"][:10] if h["submission"] else "",
                "status": h["status"],
                "error": h["error"][:200] if h["error"] else "",
                "duration": h["duration"],
                "test_host": h["test_host"],
                "session_id": h["session_id"],
                "test_set_id": h["test_set_id"],
                "review": reviews.get(h["session_id"]),
            }
            for h in filtered
        ],
    }

    if no_data:
        if stats["sessions_with_suite"] == 0:
            result["warning"] = (
                f"No run of suite {suite or '(any)'!s} in the "
                f"{stats['sessions_scanned']} sessions scanned on "
                f"{branch}, so this is no data, not a clean record. "
                f"A branch runs only some suites."
            )
        else:
            result["warning"] = (
                f"Suite ran in {stats['sessions_with_suite']} scanned "
                f"session(s) on {branch} but {test_name} did not appear "
                f"in any of them."
            )

    next_actions = []
    if no_data and stats["sessions_with_suite"] == 0:
        if branch != "lustre-reviews":
            next_actions.append(
                f"maloo test-history {test_name}"
                f" --suite {suite} --branch lustre-reviews"
                f" -- review runs carry the per-group suites"
                if suite else
                f"maloo test-history {test_name} --branch lustre-reviews"
            )
        next_actions.append(
            f"maloo test-history {test_name}"
            + (f" --suite {suite}" if suite else "")
            + f" --branch {branch} --sessions {max_sessions * 4}"
            + " -- scan further back"
        )
    failed_entries = [h for h in history if h["status"] in ("FAIL", "CRASH", "TIMEOUT")]
    if failed_entries:
        ex = failed_entries[-1]
        next_actions.append(
            f"maloo failures {ex['session_id']}"
            f" -- see all failures in that session"
        )
        next_actions.append(
            f"maloo bugs {ex['test_set_id']}"
            f" -- check bug links"
        )

    env = success_response(result, TOOL_NAME, "test-history", next_actions or None)
    _output(env, pretty)


def _parse_review_arg(value: str) -> str:
    """Parse a --review value into a change number or commit hash.

    Accepts:
      - A Gerrit URL: https://review.whamcloud.com/c/ex/lustre-release/+/64266
      - A plain change number: 64266
      - A commit hash: 7b77eeb0190d6d93880951533c2e1d1145780375

    Returns the change number (digits only) or commit hash string.
    """
    # Full Gerrit URL — extract the change number
    m = re.match(r"https?://[^/]+/c/[^/]+(?:/[^/]+)*/\+/(\d+)", value)
    if m:
        return m.group(1)
    m = re.match(r"https?://[^/]+/(\d+)", value)
    if m:
        return m.group(1)
    return value


# Map common git branch names to their Jenkins review job names.
# Integration branch jobs (lustre-b_es6_0, lustre-master) use the
# branch name directly as lustre-{branch}, but review jobs have
# different naming conventions.
_BRANCH_TO_REVIEW_JOB = {
    "master": "lustre-reviews",
    "b_es6_0": "lustre-b_es-reviews",
    "b_es7_0": "lustre-b_es-reviews",
    "b_es5_2": "lustre-b_es-reviews",
    "b_es5_1": "lustre-b_es-reviews",
    "b_es5_0": "lustre-b_es-reviews",
    "b_ieel3_0": "lustre-b_ieel-reviews",
    "b_ieel2_3": "lustre-b_ieel-reviews",
}


def _resolve_branch_to_job(branch: str) -> str:
    """Resolve a git branch name to a Jenkins job name.

    If the value already looks like a Jenkins job name (starts with
    'lustre-'), return it as-is.  Otherwise try the known mapping,
    then fall back to 'lustre-{branch}'.
    """
    if branch.startswith("lustre-"):
        return branch
    if branch in _BRANCH_TO_REVIEW_JOB:
        return _BRANCH_TO_REVIEW_JOB[branch]
    # Heuristic: b_es* branches use lustre-b_es-reviews
    if branch.startswith("b_es"):
        return "lustre-b_es-reviews"
    if branch.startswith("b_ieel"):
        return "lustre-b_ieel-reviews"
    return f"lustre-{branch}"


@main.command()
@click.option("--review", "review_id", type=str, default=None,
              help="Gerrit change number, URL, or commit hash")
@click.option("--build", "buildno", type=int, default=None,
              help="Jenkins build number")
@click.option("--branch", "job", type=str, default=None,
              help="Git branch or Jenkins job name (e.g. b_es6_0, lustre-reviews)")
@click.option("--status", type=str, default=None,
              help="Filter by queue status (e.g. Queued, Running)")
@click.option("--limit", type=int, default=20,
              help="Max entries to return (default: 20)")
@click.option("--pretty", is_flag=True, help="Pretty-print JSON")
def queue(
    review_id: str | None,
    buildno: int | None,
    job: str | None,
    status: str | None,
    limit: int,
    pretty: bool,
) -> None:
    """Show test queue status.

    Lists queued and running tests, optionally filtered by
    Gerrit review, build number, branch/job, or status.

    --review accepts a Gerrit change number (e.g. 64266), a full
    Gerrit URL, or a commit hash.  Change numbers are automatically
    resolved to their current patchset's commit hash via Gerrit's
    REST API.

    --branch accepts a git branch name (e.g. b_es6_0, master) or a
    Jenkins job name (e.g. lustre-b_es-reviews, lustre-reviews).
    Branch names are mapped to their review job names automatically.

    \b
    Examples:
      maloo queue --review 64266
      maloo queue --review https://review.whamcloud.com/c/ex/lustre-release/+/64266
      maloo queue --build 27341
      maloo queue --branch b_es6_0
      maloo queue --branch lustre-reviews
      maloo queue --status Running
    """
    client = _make_client()

    params: dict[str, Any] = {}
    resolved_review = review_id  # track what we actually queried with
    if review_id is not None:
        review_id = _parse_review_arg(review_id)
        # A pure integer is a Gerrit change number: resolve it to the
        # current patchset's commit hash.
        if review_id.isdigit():
            try:
                revisions, current = get_patchset_revisions(int(review_id))
            except GerritLookupError as exc:
                _error(
                    ErrorCode.RESOLVE_FAILED,
                    f"Could not resolve Gerrit change {review_id} to a "
                    f"commit hash: {exc}. Try --build <buildno> or pass "
                    f"the commit hash directly.",
                    "queue",
                    pretty,
                )
                return
            params["review_id"] = revisions[current]
            resolved_review = revisions[current]
        else:
            # Assume it's already a commit hash
            params["review_id"] = review_id
    if buildno is not None:
        params["buildno"] = buildno
    if job:
        job = _resolve_branch_to_job(job)
        params["job"] = job
    if status:
        params["status"] = status

    if not params:
        _error(
            ErrorCode.MISSING_FILTER,
            "At least one filter required: --review, --build, --branch, or --status",
            "queue",
            pretty,
        )
        return

    try:
        raw = client.get_test_queues(params, max_records=limit)
    except Exception as exc:
        _fail(exc, "queue", pretty)
        return

    items = []
    for q in raw:
        entry: dict[str, Any] = {
            "id": q.get("id"),
            "job": q.get("job"),
            "buildno": q.get("buildno"),
            "test_group": q.get("test_group"),
            "idx": q.get("idx"),
            "distros": q.get("distros"),
            "status": q.get("status"),
            "info": q.get("info"),
            "instance": q.get("instance"),
            "remain": q.get("remain"),
            "review_id": q.get("review_id"),
            "review_patch": q.get("review_patch"),
        }
        # Include current suite/test if running
        if q.get("suite"):
            entry["suite"] = q["suite"]
        if q.get("test"):
            entry["test"] = q["test"]
        items.append(entry)

    filters = {}
    if review_id is not None:
        filters["review_id"] = review_id
        if resolved_review != review_id:
            filters["resolved_revision"] = resolved_review
    if buildno is not None:
        filters["buildno"] = buildno
    if job:
        filters["job"] = job
    if status:
        filters["status"] = status

    result = {
        "filters": filters,
        "count": len(items),
        "queue_entries": items,
    }

    next_actions = []
    if items and items[0].get("review_id"):
        next_actions.append(
            f"maloo review {items[0]['review_id']}"
            f" -- see test sessions for this review"
        )

    env = success_response(result, TOOL_NAME, "queue", next_actions or None)
    _output(env, pretty)


@main.command(name="top-failures")
@click.argument("branch", default="lustre-master")
@click.option("--days", type=int, default=7, help="Number of days to look back (default: 7)")
@click.option("--limit", type=int, default=20, help="Max failures to show (default: 20)")
@click.option("--sessions", "max_sessions", type=int, default=50,
              help="Max test sessions to examine (default: 50)")
@click.option("--pretty", is_flag=True, help="Pretty-print JSON")
def top_failures(
    branch: str,
    days: int,
    limit: int,
    max_sessions: int,
    pretty: bool,
) -> None:
    """Show most common test failures for a branch.

    Queries recent test sessions that have failures, drills into
    each one to find failing subtests, and aggregates by test name.

    \b
    BRANCH is the trigger_job name (default: lustre-master).
    Common branches: lustre-master, lustre-b2_15, lustre-b2_12

    \b
    Examples:
      maloo top-failures
      maloo top-failures lustre-master --days 14
      maloo top-failures lustre-b2_15 --days 30 --limit 10
      maloo top-failures --sessions 100
    """
    client = _make_client()

    today = datetime.now(timezone.utc).date()
    from_date = (today - timedelta(days=days)).strftime("%Y-%m-%d")
    to_date = today.strftime("%Y-%m-%d")

    try:
        failures, sessions_examined, _ = client.get_top_failures(
            trigger_job=branch,
            from_date=from_date,
            to_date=to_date,
            max_sessions=max_sessions,
        )
    except Exception as exc:
        _fail(exc, "top-failures", pretty)
        return  # unreachable, _error calls sys.exit

    top = failures[:limit]

    result = {
        "branch": branch,
        "period": f"{from_date} to {to_date}",
        "days": days,
        "sessions_examined": sessions_examined,
        "unique_failures": len(failures),
        "showing": len(top),
        "top_failures": [
            {
                "rank": i + 1,
                "suite": f["suite"],
                "test_name": f["test_name"],
                "count": f["count"],
                "session_count": f["session_count"],
                "statuses": f["statuses"],
                "error_sample": f["error_sample"],
                "example_session_id": f["example_session_id"],
                "example_test_set_id": f["example_test_set_id"],
            }
            for i, f in enumerate(top)
        ],
    }

    next_actions = []
    if top:
        ex = top[0]
        next_actions.append(
            f"maloo failures {ex['example_session_id']}"
            f" -- see failures in example session"
        )
        next_actions.append(
            f"maloo bugs {ex['example_test_set_id']}"
            f" -- check bug links for top failure"
        )

    env = success_response(result, TOOL_NAME, "top-failures", next_actions or None)
    _output(env, pretty)


@main.command()
@click.argument("session_url")
@click.argument("jira_ticket")
@click.option(
    "--option", type=click.Choice(["single", "all", "livedebug"]),
    default="single",
    help="Retest scope: single session, all sessions, or livedebug (default: single)")
@click.option("--pretty", is_flag=True, help="Pretty-print JSON")
def retest(session_url: str, jira_ticket: str, option: str, pretty: bool) -> None:
    """Request a retest of a test session.

    Requires a JIRA ticket to justify the retest.

    \b
    Examples:
      maloo retest <session_url> LU-19487
      maloo retest <session_url> LU-19487 --option all
      maloo retest <session_url> LU-19487 --option livedebug
    """
    sid = _extract_session_id(session_url)
    client = _make_client()

    resp = client.retest(session_id=sid, option=option, bug_id=jira_ticket)

    result = {
        "success": True,
        "session_id": sid,
        "retest_option": option,
        "bug_id": jira_ticket,
        "response": resp,
    }
    env = success_response(result, TOOL_NAME, "retest")
    _output(env, pretty)


@main.command()
@click.argument("build", type=int)
@click.option("--idx", type=int, default=None,
              help="Prioritize this session of the build (its queue idx, "
                   "from 'maloo queue'); without it, the whole build")
@click.option("--branch", "job", type=str, default="lustre-reviews",
              help="Git branch or Jenkins job of the build "
                   "(default: lustre-reviews)")
@click.option("--dry-run", is_flag=True,
              help="Check the queue and show the request, but do not send it")
@click.option("--pretty", is_flag=True, help="Pretty-print JSON")
def prioritize(
    build: int, idx: int | None, job: str, dry_run: bool, pretty: bool,
) -> None:
    """Prioritize a build's test sessions in the Maloo test queue.

    Does what the test queue page's Prioritize does: --idx N is "This
    session", without it "Entire build".  Access-controlled: Maloo
    offers Prioritize only to accounts given that permission, and many
    accounts do not have it.  Where it does, it offers it in practice on
    sessions still Waiting for a test cluster.  The page is read first
    and nothing is sent unless it offers Prioritize there, so an account
    without the permission gets PRIORITIZE_NOT_OFFERED on every session.
    --dry-run stops after that check.

    \b
    Examples:
      maloo prioritize 134303 --dry-run
      maloo prioritize 134303 --idx 41
      maloo prioritize 27341 --branch b_es6_0
    """
    _queue_action("prioritize", ErrorCode.PRIORITIZE_FAILED, build, idx,
                  job, dry_run, pretty)


@main.command()
@click.argument("build", type=int)
@click.option("--idx", type=int, default=None,
              help="Abandon this session of the build (its queue idx, "
                   "from 'maloo queue'); without it, the whole build")
@click.option("--branch", "job", type=str, default="lustre-reviews",
              help="Git branch or Jenkins job of the build "
                   "(default: lustre-reviews)")
@click.option("--dry-run", is_flag=True,
              help="Check the queue and show the request, but do not send it")
@click.option("--pretty", is_flag=True, help="Pretty-print JSON")
def abandon(
    build: int, idx: int | None, job: str, dry_run: bool, pretty: bool,
) -> None:
    """Abandon a build's test sessions in the Maloo test queue.

    Does what the test queue page's Abandon does: --idx N is "This
    session", without it "Entire build".  There is no undo.
    Access-controlled: Maloo offers Abandon only to accounts given that
    permission, and decides by the session's state as well.  The page
    is read first and nothing is sent unless it offers Abandon there,
    so an account without the permission gets ABANDON_NOT_OFFERED.
    --dry-run stops after that check.

    \b
    Examples:
      maloo abandon 134303 --dry-run
      maloo abandon 134303 --idx 41
      maloo abandon 27341 --branch b_es6_0
    """
    _queue_action("abandon", ErrorCode.ABANDON_FAILED, build, idx, job,
                  dry_run, pretty)


def _queue_action(
    call: str, failed: str, build: int, idx: int | None, job: str,
    dry_run: bool, pretty: bool,
) -> None:
    """Run one of the test queue page's actions and print the result."""
    job = _resolve_branch_to_job(job)
    client = _make_client()
    try:
        result = getattr(client, call)(
            job=job, buildno=build, idx=idx, dry_run=dry_run,
        )
    except ToolError as exc:
        _error(exc.code, exc.message, call, pretty,
               details=exc.details or None, exit_code=exc.exit_code)
        return
    except RuntimeError as exc:
        _error(failed, str(exc), call, pretty)
        return
    except Exception as exc:
        _fail(exc, call, pretty)
        return

    next_actions = [f"maloo queue --build {build} -- see the build's queue"]
    if dry_run:
        prefix = f"maloo {call} {build}"
        if idx is not None:
            prefix += f" --idx {idx}"
        if job != "lustre-reviews":
            prefix += f" --branch {job}"
        next_actions.insert(0, f"{prefix} -- send it")
    env = success_response(result, TOOL_NAME, call, next_actions)
    _output(env, pretty)


@main.command(name="request-tests")
@click.argument("build", type=int)
@click.argument("test_parameters", nargs=-1, required=True)
@click.option("--branch", "job", type=str, default="lustre-reviews",
              help="Git branch or Jenkins job of the build "
                   "(default: lustre-reviews)")
@click.option("--optional", is_flag=True,
              help="Add signofftest=false, for a run asked for as optional "
                   "while Maloo has not voted yet")
@click.option("--dry-run", is_flag=True,
              help="Check the lines and show the request, but do not send it")
@click.option("--pretty", is_flag=True, help="Pretty-print JSON")
def request_tests(
    build: int, test_parameters: tuple[str, ...], job: str, optional: bool,
    dry_run: bool, pretty: bool,
) -> None:
    """Request additional test sessions for an existing build.

    Does what "Test-Parameter request" on Maloo's related sessions page
    does.  Each TEST_PARAMETERS argument is one 'Test-Parameters:' line,
    in commit message syntax; the prefix may be left out.  Maloo runs
    them in addition to the build's sessions.  Once Maloo has voted on
    the patchset they are optional; while its enforced sessions still
    run, they are enforced too, unless --optional (signofftest=false)
    is given.
    forjanitoronly, forbuildonly, fortestonly, ignore, optional and
    trivial are refused.  The sessions show up in the test queue a few
    minutes later; Maloo emails the account if it cannot run them.

    BUILD is the Jenkins build number (from `jenkins review <change>`
    or Maloo's Gerrit message "sessions will be run for Build N").

    \b
    Examples:
      maloo request-tests 134964 \\
          "testgroup=review-dne-selinux-ssk-part-2 testlist=sanity-sec"
      maloo request-tests 134964 "testlist=sanity env=ONLY=56"
      maloo request-tests 31445 "testlist=sanity-compr" --branch b_es7_0
      maloo request-tests 134964 "testlist=sanity-sec" --dry-run
    """
    job = _resolve_branch_to_job(job)
    command = "request-tests"
    try:
        lines = MalooClient.tp_request_lines(test_parameters, optional)
        client = _make_client()
        result = client.request_tests(
            job=job, buildno=build, lines=lines, dry_run=dry_run,
        )
    except ToolError as exc:
        _error(exc.code, exc.message, command, pretty,
               details=exc.details or None, exit_code=exc.exit_code)
        return
    except RuntimeError as exc:
        _error(ErrorCode.TEST_REQUEST_FAILED, str(exc), command, pretty)
        return
    except Exception as exc:
        _fail(exc, command, pretty)
        return

    next_actions = [f"maloo queue --build {build} -- see the sessions once "
                    "queued (takes a few minutes)"]
    if dry_run:
        args = " ".join(f'"{line}"' for line in lines)
        branch = f" --branch {job}" if job != "lustre-reviews" else ""
        next_actions.insert(
            0, f"maloo request-tests {build} {args}{branch} -- send it")
    env = success_response(result, TOOL_NAME, command, next_actions)
    _output(env, pretty)


def _grep_regex(pattern: str) -> re.Pattern[str]:
    """Compile a --grep PATTERN: a Python regular expression, which reads
    as grep -E does, matched without regard to case.  GNU grep's \\| also
    means "or", so a pattern written for grep keeps working.  Raises
    re.error for a bad pattern."""
    out = []
    i = 0
    while i < len(pattern):
        pair = pattern[i:i + 2]
        if pattern[i] == "\\" and len(pair) == 2:
            out.append("|" if pair == "\\|" else pair)
            i += 2
        else:
            out.append(pattern[i])
            i += 1
    return re.compile("".join(out), re.IGNORECASE)


def _grep_files(
    regex: re.Pattern[str], paths: list[str]
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Search each file for REGEX, as grep -ain does: every byte is text,
    lines split at newline only, so the numbers agree with sed -n.

    Returns one row for each file with a match, and one row for each
    file that could not be read.
    """
    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for fpath in paths:
        matches = []
        try:
            with open(fpath, "rb") as fh:
                for number, raw in enumerate(fh, 1):
                    line = raw.decode("utf-8", errors="replace")
                    line = line.rstrip("\r\n")
                    if regex.search(line):
                        matches.append(f"{number}:{line}")
        except OSError as exc:
            errors.append({"file": os.path.basename(fpath), "error": str(exc)})
            continue
        if matches:
            results.append({
                "file": os.path.basename(fpath),
                "path": fpath,
                "match_count": len(matches),
                "matches": matches[:50],
            })
    return results, errors


# Maloo serves a log it did not keep as a stub of about 66 bytes: "The
# requested log file ... was not found".
_STUB_MAX = 512


def _is_stub(path: str) -> bool:
    try:
        if os.path.getsize(path) > _STUB_MAX:
            return False
        with open(path, "rb") as fh:
            return b"was not found" in fh.read()
    except OSError:
        return False


def _file_rows(paths: list[str]) -> list[dict[str, Any]]:
    """One row for each file; "stub": true marks a log Maloo did not keep."""
    rows = []
    for f in paths:
        row: dict[str, Any] = {
            "name": os.path.basename(f),
            "path": f,
            "size": os.path.getsize(f) if os.path.isfile(f) else 0,
        }
        if _is_stub(f):
            row["stub"] = True
        rows.append(row)
    return rows


def _fetch_test_logs(
    client: MalooClient, items: Iterable[dict[str, str]], output_dir: str,
) -> list[str]:
    """Download each /test_logs/<id> file into OUTPUT_DIR; return paths."""
    os.makedirs(output_dir, exist_ok=True)
    paths = []
    for item in items:
        dest = os.path.join(output_dir, os.path.basename(item["name"]))
        with open(dest, "wb") as fh:
            fh.write(client.download_test_log(item["id"]))
        paths.append(dest)
    return paths


def _session_logs(
    client: MalooClient, session_id: str, names: tuple[str, ...],
    output_dir: str, pretty: bool,
) -> dict[str, Any]:
    """Download the "Session logs" of a test session's web page."""
    try:
        listed = client.list_session_logs(session_id)
    except Exception as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status == 404:
            _error(ErrorCode.SESSION_NOT_FOUND,
                   f"{session_id} is not a test session id", "logs", pretty)
        _error(ErrorCode.DOWNLOAD_FAILED, str(exc), "logs", pretty)
    available = [item["name"] for item in listed]
    chosen = [
        item for item in listed
        if not names or any(fnmatch.fnmatch(item["name"], n) for n in names)
    ]
    if names and not chosen:
        _error(ErrorCode.NOT_FOUND,
               f"no session log matches {', '.join(names)}",
               "logs", pretty, details={"available": available})
    try:
        paths = _fetch_test_logs(client, chosen, output_dir)
    except Exception as exc:
        _error(ErrorCode.DOWNLOAD_FAILED, str(exc), "logs", pretty)
    return {
        "test_session_id": session_id,
        "output_dir": output_dir,
        "available": available,
        "files": paths,
    }


@main.command()
@click.argument("test_set_id", required=False)
@click.option("--session", "session_id", type=str, default=None,
              help="Fetch the session logs of this test session instead: "
                   "autotest_execution.log, autotest_auster.log and each "
                   "node's console and syslog log")
@click.option("--name", "names", multiple=True, metavar="GLOB",
              help="With --session, fetch only the logs whose name matches "
                   "GLOB (repeatable), e.g. --name 'autotest_*'")
@click.option("--output-dir", type=str, default=None,
              help="Directory to extract logs into "
                   "(default: $TMPDIR/maloo_logs/<id>)")
@click.option("--grep", "grep_pattern", type=str, default=None,
              help="Search the logs for a Python regular expression, "
                   "without regard to case (as grep -Eai does; \\| also "
                   "means or). grep_searched counts the files searched; "
                   "a file with \"stub\": true is a log Maloo did not keep")
@click.option("--test-logs", is_flag=True,
              help="Also fetch the per-test debug_log (lctl dk), dmesg "
                   "and test_log files that the archive omits")
@click.option("--pretty", is_flag=True, help="Pretty-print JSON")
def logs(
    test_set_id: str | None,
    session_id: str | None,
    names: tuple[str, ...],
    output_dir: str | None,
    grep_pattern: str | None,
    test_logs: bool,
    pretty: bool,
) -> None:
    """Download and extract test logs for a test set (suite), or the
    session logs of a test session.

    TEST_SET_ID is the UUID of the test set. You can find it
    from 'maloo failures' or 'maloo session' output.  If the download
    fails for a test session id, the error says so (INVALID_INPUT).

    --session SESSION_ID reads the "Session logs" of the test session
    page instead.  When Autotest ended a session ("Auster exited
    unexpectedly"), autotest_execution.log and autotest_auster.log tell
    a real death of Auster from a late report of the monitor.

    Extracts under $TMPDIR, in a directory named for the id:
    every suite's archive holds the same console.*.log names, so a
    shared directory has one extraction overwriting another's.

    \b
    Examples:
      maloo logs <test_set_id>
      maloo logs <test_set_id> --grep "test_81a"
      maloo logs <test_set_id> --output-dir /tmp/my_logs
      maloo logs <test_set_id> --test-logs
      maloo logs --session <session_id> --name 'autotest_*'
    """
    if bool(test_set_id) == bool(session_id):
        _error(ErrorCode.INVALID_INPUT,
               "give exactly one of TEST_SET_ID and --session SESSION_ID",
               "logs", pretty)
    if session_id and test_logs:
        _error(ErrorCode.INVALID_INPUT,
               "--test-logs is for a test set, not --session",
               "logs", pretty)
    if names and not session_id:
        _error(ErrorCode.INVALID_INPUT, "--name needs --session",
               "logs", pretty)
    regex = None
    if grep_pattern is not None:
        try:
            regex = _grep_regex(grep_pattern)
        except re.error as exc:
            _error(ErrorCode.INVALID_INPUT,
                   f"bad --grep pattern {grep_pattern!r}: {exc}",
                   "logs", pretty)
    the_id = session_id or test_set_id
    assert the_id is not None
    if output_dir is None:
        output_dir = os.path.join(
            tempfile.gettempdir(), "maloo_logs", the_id
        )

    client = _make_client()

    if session_id:
        result = _session_logs(client, session_id, names, output_dir, pretty)
        extracted_files = result["files"]
    else:
        assert test_set_id is not None
        try:
            data = client.download_logs(test_set_id)
        except Exception as exc:
            try:
                _refuse_session_id(
                    client, test_set_id, "test set", "logs", pretty,
                    hint=f"`maloo logs --session {test_set_id}` fetches "
                         "its session logs.")
            except Exception:
                pass
            _error(ErrorCode.DOWNLOAD_FAILED, str(exc), "logs", pretty)
            return

        extracted_files = _extract_archive(data, output_dir, test_set_id)

        if test_logs:
            try:
                have = {os.path.basename(f) for f in extracted_files}
                extracted_files += _fetch_test_logs(
                    client,
                    (item for item in client.list_test_logs(test_set_id)
                     if item["name"] not in have),
                    output_dir,
                )
            except Exception as exc:
                _error(ErrorCode.DOWNLOAD_FAILED, str(exc), "logs", pretty)
                return
        result = {
            "test_set_id": test_set_id,
            "output_dir": output_dir,
            "archive_size": len(data),
        }

    result["files"] = _file_rows(extracted_files)
    if regex is not None:
        files = [f for f in extracted_files if os.path.isfile(f)]
        result["grep_pattern"] = grep_pattern
        result["grep_results"], errors = _grep_files(regex, files)
        result["grep_searched"] = len(files)
        if errors:
            result["grep_errors"] = errors

    env = success_response(result, TOOL_NAME, "logs")
    _output(env, pretty)


if __name__ == "__main__":
    main()
