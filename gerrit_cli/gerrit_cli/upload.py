"""Upload commits to Gerrit over HTTPS, as the selected account.

`gerrit push` posts staged comment replies; this is the commit upload.
It exists because hand-built `git push` commands kept getting four
things wrong: pushing as the operator's SSH identity instead of the
account the credential set names, putting an HTTP password containing
'/' into a URL, leaving a committer email Gerrit does not accept from
that account, and pushing a HEAD whose Change-Id belongs to some other
change.

By default exactly one commit, HEAD, is uploaded.  --series uploads
every commit between the target branch and HEAD, each to the change its
own Change-Id names.
"""

import os
import re
import shlex
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from .ci_parse import is_bot_participant
from .errors import ErrorCode, ExitCode
from .patch_lock import (account_fields, fetch_lock_state, holder_names,
                         lock_label, remove_all_locks, set_lock)

# Base URL git pushes to; the project is appended.  Defaults to
# $GERRIT_URL/a, Gerrit's authenticated HTTP path.
PUSH_URL_VAR = "GERRIT_PUSH_URL"

# The askpass script reads the credential from these, so it never appears
# in a URL, in argv or in the script file itself.
ASKPASS_USER_VAR = "GERRIT_UPLOAD_USER"
ASKPASS_PASS_VAR = "GERRIT_UPLOAD_PASS"

_ASKPASS_SCRIPT = f"""#!/bin/sh
case "$1" in
Username*) printf '%s\\n' "${ASKPASS_USER_VAR}" ;;
*) printf '%s\\n' "${ASKPASS_PASS_VAR}" ;;
esac
"""

REDACTED = "<redacted>"

CHANGE_ID_FORMAT = re.compile(r"I[0-9a-f]{40}")

# A range this long is a wrong base or a wrong branch, not a series:
# Gerrit would open a change for every commit in it.
MAX_COMMITS = 50

_KNOWN_SHA_BATCH = 10

# Jenkins (devops) and Maloo see a private change only as its reviewers,
# and build and test only the patchsets they saw created: a private
# upload names them in the push itself.
PRIVATE_REVIEWERS = ("devops@whamcloud.com", "maloo@whamcloud.com")


class UploadError(Exception):
    """A refusal or failure, carrying what the JSON error needs."""

    def __init__(
        self,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
        exit_code: int = ExitCode.GENERAL_ERROR,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
        self.exit_code = exit_code

    def __str__(self) -> str:
        return self.message


@dataclass
class Commit:
    sha: str
    parents: list[str]
    subject: str
    committer_name: str
    committer_email: str
    change_ids: list[str] = field(default_factory=list)
    author_email: str = ""
    signoffs: list[str] = field(default_factory=list)

    @property
    def committer(self) -> str:
        return f"{self.committer_name} <{self.committer_email}>"

    @property
    def change_id(self) -> str | None:
        """The Change-Id trailer, None if there is none.

        Raises:
            UploadError: for several different trailers or a malformed
                one, both of which Gerrit refuses.
        """
        if not self.change_ids:
            return None
        if len(set(self.change_ids)) > 1:
            raise UploadError(
                ErrorCode.MULTIPLE_CHANGE_IDS,
                f"Commit {self.sha[:12]} '{self.subject}' has "
                f"{len(self.change_ids)} Change-Id trailers "
                f"({', '.join(self.change_ids)}). Gerrit refuses a commit "
                "like that; keep the one that belongs to its change.",
            )
        change_id = self.change_ids[0]
        if not CHANGE_ID_FORMAT.fullmatch(change_id):
            raise UploadError(
                ErrorCode.INVALID_CHANGE_ID,
                f"Commit {self.sha[:12]} '{self.subject}' has a malformed "
                f"Change-Id '{change_id}'; Gerrit expects 'I' followed by "
                "40 lowercase hex digits.",
            )
        return change_id

    def label(self) -> str:
        return (
            f"{self.sha[:12]} '{self.subject}' "
            f"({self.change_ids[-1] if self.change_ids else 'no Change-Id'})"
        )


@dataclass
class Target:
    project: str
    branch: str
    change_id: str
    change_number: int
    subject: str = ""
    current_patchset: int | None = None
    revisions: dict[str, Any] = field(default_factory=dict)


@dataclass
class Account:
    username: str
    name: str
    preferred_email: str | None
    emails: set[str]


# --------------------------------------------------------------------------
# git
# --------------------------------------------------------------------------

def _git(
    repo: str,
    args: list[str],
    env: dict[str, str] | None = None,
    check: bool = True,
    stdin: bytes | None = None,
) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(
            ["git", "-C", repo, *args],
            capture_output=True,
            env=env,
            input=stdin,
            timeout=600,
        )
    except FileNotFoundError as e:
        raise UploadError(ErrorCode.GIT_ERROR, "git is not installed") from e
    except subprocess.TimeoutExpired as e:
        raise UploadError(
            ErrorCode.GIT_ERROR, f"git {args[0]} timed out after {e.timeout}s"
        ) from e
    if check and result.returncode != 0:
        raise UploadError(
            ErrorCode.GIT_ERROR,
            f"git {' '.join(args)} failed: {_text(result.stderr).strip()}",
        )
    return result


def _text(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _out(repo: str, args: list[str], **kwargs: Any) -> str:
    return _text(_git(repo, args, **kwargs).stdout).strip()


def _toplevel(repo: str) -> str:
    result = _git(repo, ["rev-parse", "--show-toplevel"], check=False)
    if result.returncode != 0:
        raise UploadError(
            ErrorCode.INVALID_INPUT,
            f"{os.path.abspath(repo)} is not inside a git work tree",
            exit_code=ExitCode.INVALID_INPUT,
        )
    return _text(result.stdout).strip()


# One record per commit; fields NUL-separated, records RS-terminated.
_LOG_FORMAT = (
    "%H%x00%P%x00%s%x00%cn%x00%ce%x00"
    "%(trailers:key=Change-Id,valueonly,separator=%x01)%x00"
    "%ae%x00"
    "%(trailers:key=Signed-off-by,valueonly,separator=%x01)%x1e"
)


def _read_commits(repo: str, revs: list[str]) -> list[Commit]:
    """Commits named by a rev-list expression, parents before children."""
    raw = _out(repo, [
        "log", "--reverse", "--topo-order", f"--format={_LOG_FORMAT}", *revs,
    ])
    commits = []
    for record in raw.split("\x1e"):
        record = record.strip("\n")
        if not record:
            continue
        sha, parents, subject, cname, cemail, ids, aemail, sobs = (
            record.split("\x00")
        )
        commits.append(Commit(
            sha=sha,
            parents=parents.split(),
            subject=subject,
            committer_name=cname,
            committer_email=cemail,
            change_ids=[i.strip() for i in ids.split("\x01") if i.strip()],
            author_email=aemail,
            signoffs=[i.strip() for i in sobs.split("\x01") if i.strip()],
        ))
    return commits


def _swap_signoffs(message: bytes, person_email: str, to: str) -> bytes:
    """Replace each Signed-off-by naming person_email with one of `to`."""
    text = message.decode("utf-8", errors="surrogateescape")
    pattern = re.compile(
        r"^Signed-off-by:[^\n]*<" + re.escape(person_email) + r">[ \t]*$",
        re.IGNORECASE | re.MULTILINE,
    )
    text = pattern.sub(lambda _: f"Signed-off-by: {to}", text)
    return text.encode("utf-8", errors="surrogateescape")


def _recommit(
    repo: str, sha: str, parent_map: dict[str, str], name: str, email: str,
    as_author: tuple[str, str] | None = None,
) -> str:
    """Copy a commit with a new committer and, if remapped, new parents.

    Author, tree and message are carried over byte for byte, unless
    ``as_author`` (name, email) is given: then that is the author, and
    each Signed-off-by of the old author becomes one of ``as_author``.
    Built with commit-tree rather than `commit --amend`, which would also
    take whatever is staged in the index.
    """
    raw = _git(repo, ["cat-file", "commit", sha]).stdout
    header, _, message = raw.partition(b"\n\n")
    tree = None
    parents: list[str] = []
    author = None
    encoding = None
    for line in _text(header).split("\n"):
        key, _, value = line.partition(" ")
        if key == "tree":
            tree = value
        elif key == "parent":
            parents.append(parent_map.get(value, value))
        elif key == "author":
            author = value
        elif key == "encoding":
            encoding = value
    match = re.fullmatch(r"(.*) <(.*)> (\d+) ([+-]\d{4})", author or "")
    if not tree or not match:
        raise UploadError(
            ErrorCode.GIT_ERROR, f"Cannot parse commit {sha} to rewrite it"
        )

    author_name, author_email = match.group(1), match.group(2)
    if as_author:
        message = _swap_signoffs(
            message, author_email, f"{as_author[0]} <{as_author[1]}>"
        )
        author_name, author_email = as_author
    env = dict(os.environ)
    env.update({
        "GIT_AUTHOR_NAME": author_name,
        "GIT_AUTHOR_EMAIL": author_email,
        "GIT_AUTHOR_DATE": f"@{match.group(3)} {match.group(4)}",
        "GIT_COMMITTER_NAME": name,
        "GIT_COMMITTER_EMAIL": email,
    })
    env.pop("GIT_COMMITTER_DATE", None)
    args = []
    if encoding:
        args += ["-c", f"i18n.commitEncoding={encoding}"]
    args += ["commit-tree", tree]
    for parent in parents:
        args += ["-p", parent]
    return _text(_git(repo, args, env=env, stdin=message).stdout).strip()


def _rewrite_chain(
    repo: str, commits: list[Commit], head: str, name: str, email: str,
    author_edits: set[str] = frozenset(),
) -> dict[str, str]:
    """Recommit these (parents first) and move HEAD to the new tip.

    Those in ``author_edits`` are also authored and signed off by
    (name, email) instead of their author.
    """
    mapping: dict[str, str] = {}
    for commit in commits:
        mapping[commit.sha] = _recommit(
            repo, commit.sha, mapping, name, email,
            as_author=(name, email) if commit.sha in author_edits else None,
        )
    # Compare-and-swap, so a HEAD that moved since it was read is not
    # silently replaced.
    _git(repo, [
        "update-ref", "-m", f"gerrit upload: committer {email}",
        "HEAD", mapping[head], head,
    ])
    return mapping


# --------------------------------------------------------------------------
# Transport
# --------------------------------------------------------------------------

def push_base_url(gerrit_url: str) -> str:
    override = os.environ.get(PUSH_URL_VAR)
    if override:
        return override.rstrip("/")
    return gerrit_url.rstrip("/") + "/a"


def push_url(gerrit_url: str, project: str, username: str) -> str:
    """The URL git pushes to, naming the account but never its password."""
    url = f"{push_base_url(gerrit_url)}/{project}"
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return url
    if parts.password is not None:
        raise UploadError(
            ErrorCode.CONFIG_ERROR,
            f"{PUSH_URL_VAR} carries a password. Remove it; upload supplies "
            "the credential set's password through GIT_ASKPASS.",
            exit_code=ExitCode.INVALID_INPUT,
        )
    if parts.username is not None:
        if unquote(parts.username) != username:
            raise UploadError(
                ErrorCode.CONFIG_ERROR,
                f"{PUSH_URL_VAR} names user '{unquote(parts.username)}' but "
                f"the credential set is '{username}'.",
                exit_code=ExitCode.INVALID_INPUT,
            )
        return url
    netloc = f"{quote(username, safe='')}@{parts.netloc}"
    return urlunsplit(parts._replace(netloc=netloc))


def _check_url_rewrites(repo: str, url: str) -> None:
    """Refuse when git config would send this URL somewhere else.

    A url.<base>.pushInsteadOf pointing Gerrit at an ssh:// remote is a
    common operator setup, and it would push as the operator.
    """
    result = _git(
        repo,
        ["config", "--get-regexp", r"^url\..*\.(pushinsteadof|insteadof)$"],
        check=False,
    )
    for line in _text(result.stdout).splitlines():
        key, _, prefix = line.partition(" ")
        if prefix and url.startswith(prefix):
            base = key[len("url."):].rsplit(".", 1)[0]
            raise UploadError(
                ErrorCode.CONFIG_ERROR,
                f"git config {key}={prefix} rewrites the upload URL {url} "
                f"to {base}{url[len(prefix):]}, which would not push over "
                "HTTPS as the selected account. Remove that rule for this "
                "repository or push from a repository without it.",
            )


class _Askpass:
    """A GIT_ASKPASS script that answers from the environment."""

    def __init__(self, username: str, password: str):
        self.username = username
        self.password = password
        self.dir: str | None = None
        self.script = ""

    def __enter__(self) -> "_Askpass":
        self.dir = tempfile.mkdtemp(prefix="gerrit-upload-")
        self.script = os.path.join(self.dir, "askpass")
        with open(self.script, "w") as f:
            f.write(_ASKPASS_SCRIPT)
        os.chmod(self.script, 0o700)
        return self

    def __exit__(self, *exc: Any) -> None:
        if self.dir:
            shutil.rmtree(self.dir, ignore_errors=True)

    def env(self) -> dict[str, str]:
        env = dict(os.environ)
        env.update(self.overrides(redact=False))
        return env

    def overrides(self, redact: bool) -> dict[str, str]:
        return {
            "GIT_ASKPASS": self.script if not redact else
            f"<temporary script printing ${ASKPASS_USER_VAR} / "
            f"${ASKPASS_PASS_VAR}>",
            "GIT_TERMINAL_PROMPT": "0",
            ASKPASS_USER_VAR: self.username,
            ASKPASS_PASS_VAR: REDACTED if redact else self.password,
        }


# An empty credential.helper clears every configured helper, so the
# operator's stored login can neither answer for this account nor be
# overwritten with its password.
_GIT_AUTH_ARGS = ["-c", "credential.helper="]


def _transport_error(stderr: str, url: str, username: str) -> UploadError:
    lowered = stderr.lower()
    if any(s in lowered for s in (
        "authentication failed", "401", "could not read username",
        "could not read password", "invalid username or password",
    )):
        return UploadError(
            ErrorCode.AUTH_FAILED,
            f"Gerrit refused the HTTP password of '{username}' at {url}. "
            "Check GERRIT_PASS in the credential set (Gerrit: Settings > "
            "HTTP Credentials).",
            details={"git_stderr": stderr.strip()},
            exit_code=ExitCode.AUTH_ERROR,
        )
    if any(s in lowered for s in (
        "not found", "does not appear to be a git repository",
        "repository not found",
    )):
        return UploadError(
            ErrorCode.NOT_FOUND,
            f"No git repository at {url}",
            details={"git_stderr": stderr.strip()},
        )
    return UploadError(
        ErrorCode.GIT_ERROR,
        f"git could not reach {url}: {stderr.strip()}",
        details={"git_stderr": stderr.strip()},
    )


def _branch_tip(
    repo: str, url: str, client: Any, project: str, branch: str,
    askpass: _Askpass,
) -> str:
    """The server's tip of the target branch, fetched if not local.

    Asked of the REST API, not ``git ls-remote``: that lists every ref
    the server has (refs/changes/* too) and took seconds.
    """
    ref = f"refs/heads/{branch}"
    tip = _rest(f"reading the tip of {branch}",
                client.get_branch_revision, project, branch)
    if tip is None:
        raise UploadError(
            ErrorCode.NOT_FOUND,
            f"Branch '{branch}' does not exist at {url}",
        )

    present = _git(
        repo, ["cat-file", "-e", f"{tip}^{{commit}}"], check=False
    )
    if present.returncode != 0:
        fetched = _git(
            repo,
            [*_GIT_AUTH_ARGS, "fetch", "--no-write-fetch-head", "--no-tags",
             "--quiet", url, ref],
            env=askpass.env(), check=False,
        )
        if fetched.returncode != 0:
            raise _transport_error(_text(fetched.stderr), url, askpass.username)
    return tip


# --------------------------------------------------------------------------
# Gerrit
# --------------------------------------------------------------------------

def _http_status(error: Exception) -> int | None:
    response = getattr(error, "response", None)
    return getattr(response, "status_code", None)


def _rest(what: str, call: Any, *args: Any, **kwargs: Any) -> Any:
    try:
        return call(*args, **kwargs)
    except UploadError:
        raise
    except Exception as e:
        status = _http_status(e)
        if status in (401, 403):
            raise UploadError(
                ErrorCode.AUTH_FAILED,
                f"Gerrit refused the credentials while {what} "
                f"(HTTP {status}). Check GERRIT_USER / GERRIT_PASS in the "
                "credential set.",
                exit_code=ExitCode.AUTH_ERROR,
            ) from e
        raise UploadError(
            ErrorCode.API_ERROR, f"Gerrit REST call failed while {what}: {e}"
        ) from e


def _account(client: Any) -> Account:
    me = _rest("reading the account", client.get_self_account)
    emails = _rest("reading the account's emails", client.get_self_emails)
    registered = {
        e["email"] for e in emails or []
        if e.get("email") and not e.get("pending_confirmation")
    }
    preferred = next(
        (e["email"] for e in emails or []
         if e.get("preferred") and e.get("email")),
        me.get("email"),
    )
    if me.get("email"):
        registered.add(me["email"])
    return Account(
        username=me.get("username") or client.username,
        name=me.get("name") or me.get("display_name")
        or me.get("username") or client.username,
        preferred_email=preferred,
        emails=registered,
    )


def _describe(change: dict[str, Any]) -> str:
    return (
        f"{change.get('_number')} ({change.get('project')} "
        f"{change.get('branch')}, {change.get('status')})"
    )


def _find_change(
    client: Any,
    change_id: str,
    project: str | None,
    branch: str | None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """The change a Change-Id names, narrowed by project and branch.

    Returns the match (None if there is none) and every change carrying
    the Change-Id, for the error that has to say where it does exist.
    """
    matches = _rest(
        f"looking up Change-Id {change_id}", client.search_changes,
        f"change:{change_id}", limit=25, options=[],
    ) or []
    candidates = [
        m for m in matches
        if (not project or m.get("project") == project)
        and (not branch or m.get("branch") == branch)
    ]
    if not candidates:
        return None, matches
    if len(candidates) == 1:
        return candidates[0], matches
    open_changes = [m for m in candidates if m.get("status") == "NEW"]
    if len(open_changes) == 1:
        return open_changes[0], matches
    raise UploadError(
        ErrorCode.AMBIGUOUS_CHANGE,
        f"Change-Id {change_id} matches {len(candidates)} changes: "
        f"{', '.join(_describe(m) for m in candidates)}. Name the change "
        "number, or narrow it with --branch / --project.",
        details={"matches": [_describe(m) for m in candidates]},
    )


def _closed(change: dict[str, Any], commit: Commit | None = None) -> None:
    """Refuse a change Gerrit takes no patchsets on."""
    status = change.get("status")
    if status not in ("MERGED", "ABANDONED"):
        return
    number = change.get("_number")
    what = f"Change {number}"
    if commit is not None:
        what = f"Commit {commit.label()} belongs to change {number}, which"
    hint = (
        f"Restore it first: gerrit restore {number}"
        if status == "ABANDONED" else
        "To upload as a new change on another branch, name no change and "
        "pass --project and --branch."
    )
    raise UploadError(
        ErrorCode.CHANGE_CLOSED,
        f"{what} is {status}; Gerrit accepts no new patchsets on it. {hint}",
    )


def _load_target(client: Any, number: int) -> Target:
    detail = _rest(
        f"reading change {number}", client.get_change, number,
        ["CURRENT_REVISION", "ALL_REVISIONS"],
    )
    _closed(detail)
    revisions = detail.get("revisions") or {}
    current = detail.get("current_revision")
    return Target(
        project=detail.get("project", ""),
        branch=detail.get("branch", ""),
        change_id=detail.get("change_id", ""),
        change_number=int(detail.get("_number", number)),
        subject=detail.get("subject", ""),
        current_patchset=(revisions.get(current) or {}).get("_number"),
        revisions=revisions,
    )


def _same_server(a: str, b: str) -> bool:
    return (urlsplit(a).hostname or "").lower() == (
        urlsplit(b).hostname or ""
    ).lower()


def _resolve_named(
    client: Any, change: str, project: str | None, branch: str | None
) -> int:
    """The change number CHANGE names: a number, a URL or a Change-Id."""
    from .client import GerritCommentsClient

    text = change.strip()
    change_id = GerritCommentsClient.extract_change_id(text)
    if change_id is None:
        try:
            base, number = GerritCommentsClient.parse_gerrit_url(
                text, client.url
            )
        except ValueError as e:
            raise UploadError(
                ErrorCode.INVALID_INPUT, str(e),
                exit_code=ExitCode.INVALID_INPUT,
            ) from e
        if not _same_server(base, client.url):
            raise UploadError(
                ErrorCode.INVALID_INPUT,
                f"{text} is on {base}, but the credential set is for "
                f"{client.url}. Select the matching set with --user.",
                exit_code=ExitCode.INVALID_INPUT,
            )
        return number

    picked, _ = _find_change(client, change_id, project, branch)
    if picked is None:
        raise UploadError(
            ErrorCode.CHANGE_NOT_FOUND,
            f"No change on {client.url} has Change-Id {change_id}"
            + (f" in {project}" if project else "")
            + (f" on {branch}" if branch else ""),
            exit_code=ExitCode.NOT_FOUND,
        )
    return int(picked["_number"])


def _owner_of(client: Any, change_id: str) -> str | None:
    """Best effort: which change a stray Change-Id belongs to."""
    try:
        matches = client.search_changes(
            f"change:{change_id}", limit=5, options=[]
        )
    except Exception:
        return None
    if not matches:
        return None
    return ", ".join(
        f"change {m.get('_number')} ('{m.get('subject', '')}', "
        f"{m.get('branch')})"
        for m in matches
    )


def _head_mismatch(
    client: Any, repo: str, head: Commit, head_change_id: str | None,
    named: Target,
) -> UploadError:
    """The refusal for a HEAD that is not the named change."""
    owner = None
    if head_change_id is None:
        problem = "HEAD has no Change-Id trailer"
        consequence = "Gerrit would not add it to that change"
    else:
        problem = f"HEAD carries Change-Id {head_change_id}"
        owner = _owner_of(client, head_change_id)
        consequence = (
            f"HEAD's Change-Id belongs to {owner}, so pushing would upload "
            "this diff as a patchset of that change"
            if owner else
            "Gerrit would open a new change instead of adding a patchset"
        )
    fix = (
        "Fix HEAD's commit message so its Change-Id trailer is the "
        "change's."
    )
    ancestors = _read_commits(repo, [f"-{MAX_COMMITS}", head.sha])
    for depth, commit in enumerate(reversed(ancestors)):
        if depth and named.change_id in commit.change_ids:
            fix = (
                f"Change {named.change_number} is HEAD~{depth}, "
                f"{commit.label()}. To upload it together with the "
                "commits above it, pass --series; each goes to its own "
                "change."
            )
            if head_change_id is None or not owner:
                fix += (
                    f" Hint: HEAD has {depth} commit(s) over it, and HEAD "
                    f"carries {'no' if head_change_id is None else 'a new'}"
                    " Change-Id; did you mean `git commit --amend`?"
                )
            break
    return UploadError(
        ErrorCode.CHANGE_ID_MISMATCH,
        f"Refusing to upload: {problem} (commit {head.sha[:12]} "
        f"'{head.subject}'), but change {named.change_number} "
        f"('{named.subject}') has Change-Id {named.change_id}; "
        f"{consequence}. Nothing was pushed. {fix}",
        details={
            "head": head.sha,
            "head_change_id": head_change_id,
            "change_number": named.change_number,
            "change_change_id": named.change_id,
        },
    )


def _known_on_gerrit(client: Any, shas: list[str]) -> set[str]:
    """Which of these commits Gerrit already has as a patchset."""
    known: set[str] = set()
    for i in range(0, len(shas), _KNOWN_SHA_BATCH):
        batch = shas[i:i + _KNOWN_SHA_BATCH]
        results = _rest(
            "checking which commits Gerrit already has",
            client.search_changes,
            " OR ".join(f"commit:{sha}" for sha in batch),
            limit=100, options=["ALL_REVISIONS"],
        )
        for change in results or []:
            known.update(set(change.get("revisions") or {}) & set(batch))
    return known


def _with_ancestors(commits: list[Commit], known: set[str]) -> set[str]:
    """known, and every commit in the range below one of them.

    Gerrit has every ancestor of a commit it has, though search does not
    show the ones in changes the account cannot see, such as private ones.
    """
    by_sha = {c.sha: c for c in commits}
    out = set(known)
    stack = [sha for sha in known if sha in by_sha]
    while stack:
        for parent in by_sha[stack.pop()].parents:
            if parent in by_sha and parent not in out:
                out.add(parent)
                stack.append(parent)
    return out


def _patchset_of(
    client: Any, change_id: str, project: str, branch: str, sha: str,
    number: int | None,
) -> tuple[int | None, int | None]:
    """(change number, patchset number) a pushed commit became."""
    try:
        if number is None:
            found = client.search_changes(
                f"change:{change_id} project:{project} branch:{branch}",
                limit=1, options=[],
            )
            if not found:
                return None, None
            number = int(found[0]["_number"])
        detail = client.get_change(number, ["ALL_REVISIONS"])
    except Exception:
        return number, None
    revision = (detail.get("revisions") or {}).get(sha) or {}
    return number, revision.get("_number")


# --------------------------------------------------------------------------
# Push result
# --------------------------------------------------------------------------

def _remote_lines(stderr: str) -> list[str]:
    lines = []
    for raw in re.split(r"[\r\n]+", stderr):
        if raw.startswith("remote:"):
            line = raw[len("remote:"):].strip()
            if line:
                lines.append(line)
    return lines


def _porcelain_status(stdout: str) -> tuple[str, str] | None:
    """(flag, summary) of the one ref update `git push --porcelain` printed."""
    for line in stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and len(parts[0]) == 1:
            return parts[0], parts[2]
    return None


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def _resolve_destination(
    client: Any,
    repo: str,
    head: Commit,
    change: str | None,
    project: str | None,
    branch: str | None,
    series: bool,
) -> tuple[str, str, Target | None]:
    """The project and branch to upload to, and the named change if any.

    From the named change, from --project and --branch, or from the
    change HEAD's Change-Id names.  Without --series the named change
    must be HEAD's.
    """
    head_change_id = head.change_id
    if change:
        named = _load_target(
            client, _resolve_named(client, change, project, branch)
        )
        for flag, wanted, actual in (
            ("--branch", branch, named.branch),
            ("--project", project, named.project),
        ):
            if wanted and wanted != actual:
                raise UploadError(
                    ErrorCode.INVALID_INPUT,
                    f"Change {named.change_number} is in {named.project} "
                    f"on {named.branch}, not {flag} {wanted}. To upload "
                    "HEAD as a new change there, name no change and pass "
                    "--project and --branch.",
                    exit_code=ExitCode.INVALID_INPUT,
                )
        if not series:
            if head_change_id != named.change_id:
                raise _head_mismatch(client, repo, head, head_change_id, named)
            if head.sha in named.revisions:
                raise UploadError(
                    ErrorCode.NO_NEW_CHANGES,
                    f"HEAD {head.sha[:12]} is already patchset "
                    f"{named.revisions[head.sha].get('_number')} of change "
                    f"{named.change_number}; there is nothing new to "
                    "upload.",
                )
        return named.project, named.branch, named

    if project and branch:
        return project, branch, None

    if head_change_id is None:
        raise UploadError(
            ErrorCode.NO_CHANGE_ID,
            f"HEAD {head.sha[:12]} ('{head.subject}') has no Change-Id "
            "trailer, so there is no change to upload it to. Amend the "
            "commit with the Change-Id of the change it belongs to (the "
            "commit-msg hook generates one for a new change)."
            + _parent_hint(client, repo, head),
        )
    picked, everywhere = _find_change(client, head_change_id, project, branch)
    if picked is None:
        where = ""
        if everywhere:
            where = (
                " matching the given --project/--branch (it is on "
                f"{', '.join(_describe(m) for m in everywhere)})"
            )
        raise UploadError(
            ErrorCode.CHANGE_NOT_FOUND,
            f"No change on {client.url} has HEAD's Change-Id "
            f"{head_change_id}{where}. To upload HEAD as a new change, "
            "pass both --project and --branch." + _parent_hint(client, repo, head),
            exit_code=ExitCode.NOT_FOUND,
        )
    _closed(picked)
    return picked["project"], picked["branch"], None


def _parent_hint(client: Any, repo: str, head: Commit) -> str:
    """For a HEAD whose Change-Id names no change: the open change below
    it may be the one it was meant to amend."""
    if len(head.parents) != 1:
        return ""
    parent = _read_commits(repo, ["-1", head.parents[0]])[0]
    if not parent.change_ids or parent.change_ids == head.change_ids:
        return ""
    try:
        found, _ = _find_change(client, parent.change_ids[-1], None, None)
    except UploadError:
        return ""
    if not found or found.get("status") != "NEW":
        return ""
    return (
        f" Hint: HEAD sits on {parent.label()}, change "
        f"{found.get('_number')}; did you mean `git commit --amend`?"
    )


def _amend_hint(
    commits: list[Commit],
    new: list[Commit],
    series: bool,
    plan: list[dict[str, Any]] | None,
    branch: str,
    tip: str,
) -> str:
    """A hint for a range holding a commit made where an amend was meant.

    Such a commit sits on top of the one it should have replaced, and
    carries no Change-Id or a new one.
    """
    in_range = {c.sha for c in commits}
    creates = {e["sha"] for e in plan or [] if e.get("action") == "create"}
    suspects = []
    for c in new:
        if not set(c.parents) & in_range:
            continue
        what = f"{c.sha[:12]} '{c.subject}'"
        cid = c.change_ids[-1] if c.change_ids else None
        if cid is None:
            suspects.append(f"{what} has no Change-Id")
        elif c is commits[-1] and c.sha in creates:
            suspects.append(f"{what} would open a new change")
    if not series and len(new) > 1:
        suspects.append(
            f"{len(new)} are new to Gerrit, where one was expected"
        )
    if not suspects:
        return ""
    return (
        f" Hint: HEAD has {len(commits)} commit(s) over {branch} "
        f"({tip[:12]}); " + "; ".join(suspects)
        + ". Did you mean `git commit --amend`?"
    )


def _check_duplicate_change_ids(
    commits: list[Commit],
    known: set[str],
    named: Target | None,
    branch: str,
    tip: str,
) -> None:
    """Refuse a range in which two commits carry one Change-Id.

    Gerrit rejects the whole push ("same Change-Id in multiple changes").
    The usual cause is a commit made on top of an earlier patchset of
    its own change instead of amending it.
    """
    by_cid: dict[str, list[Commit]] = {}
    for c in commits:
        if c.change_ids:
            by_cid.setdefault(c.change_ids[-1], []).append(c)
    groups = {cid: cs for cid, cs in by_cid.items() if len(cs) > 1}
    if not groups:
        return

    revisions = named.revisions if named else {}

    def describe(c: Commit) -> str:
        what = f"{c.sha[:12]} '{c.subject}'"
        patchset = (revisions.get(c.sha) or {}).get("_number")
        if patchset is not None:
            return (f"{what} (patchset {patchset} of change "
                    f"{named.change_number})")
        if c.sha in known:
            return f"{what} (already on Gerrit)"
        return what

    parts = [
        f"Change-Id {cid} is on {len(cs)} commits: "
        + ", ".join(describe(c) for c in cs)
        for cid, cs in groups.items()
    ]
    if len(groups) == 1:
        cs = next(iter(groups.values()))
        top = commits[-len(cs):]
        if [c.sha for c in top] == [c.sha for c in cs]:
            how = (
                f"`git reset --soft HEAD~{len(cs) - 1} && git commit "
                f"--amend -C {cs[-1].sha[:12]}` folds them into one "
                "commit with the newest one's message"
            )
        else:
            how = (
                f"`git rebase -i {tip[:12]}` and mark the later ones "
                "fixup or squash"
            )
    else:
        how = (
            f"`git rebase -i {tip[:12]}` and mark the later commit of "
            "each pair fixup or squash"
        )
    raise UploadError(
        ErrorCode.DUPLICATE_CHANGE_ID,
        f"Refusing to upload: between {branch} ({tip[:12]}) and HEAD, "
        + "; ".join(parts)
        + ". Gerrit rejects such a push with \"same Change-Id in multiple "
        "changes\". Usually a new commit was made on top of an earlier "
        "patchset of the same change instead of amending it. Squash the "
        f"commits sharing a Change-Id into one: {how}. Then upload "
        "again. Nothing was pushed.",
        details={"duplicates": [
            {"change_id": cid, "commits": [
                {"sha": c.sha, "subject": c.subject,
                 "patchset": (revisions.get(c.sha) or {}).get("_number"),
                 "on_gerrit": c.sha in known}
                for c in cs
            ]}
            for cid, cs in groups.items()
        ]},
    )


def _check_range(
    commits: list[Commit],
    new: list[Commit],
    head: Commit,
    series: bool,
    named: Target | None,
    project: str,
    branch: str,
) -> None:
    """Refuse a range this mode cannot upload."""
    if not series and (len(new) > 1 or new[0].sha != head.sha):
        below = len(commits) - len(new)
        raise UploadError(
            ErrorCode.MULTIPLE_COMMITS,
            f"HEAD is {len(new)} commits ahead of {project} {branch} "
            "that Gerrit does not have yet: "
            + "; ".join(c.label() for c in new)
            + ". `gerrit upload` pushes one commit by default. Pass "
            f"--series to push all {len(new)} as a series, each to its "
            "own change by its Change-Id."
            + (f" ({below} commit(s) below them are already on Gerrit "
               "and are not counted.)" if below else ""),
            details={"commits": [
                {"sha": c.sha, "subject": c.subject,
                 "change_id": c.change_ids[-1] if c.change_ids else None}
                for c in new
            ]},
        )
    if not series:
        return

    missing = [c for c in commits if c.change_id is None]
    if missing:
        raise UploadError(
            ErrorCode.NO_CHANGE_ID,
            "Every commit in a series needs a Change-Id trailer, and "
            "Gerrit would refuse the push without one. Missing on: "
            + "; ".join(c.label() for c in missing) + ".",
            details={"commits": [c.sha for c in missing]},
        )
    if named and named.change_id not in {c.change_id for c in commits}:
        raise UploadError(
            ErrorCode.CHANGE_ID_MISMATCH,
            f"Refusing to upload: change {named.change_number} "
            f"('{named.subject}', Change-Id {named.change_id}) is not any "
            f"of the {len(commits)} commits between {branch} and HEAD: "
            + "; ".join(c.label() for c in commits)
            + ". Nothing was pushed.",
            details={"change_change_id": named.change_id},
        )


def _plan(
    client: Any,
    commits: list[Commit],
    known: set[str],
    project: str,
    branch: str,
) -> list[dict[str, Any]]:
    """What each commit will do on Gerrit: none, update or create."""
    base = client.url.rstrip("/")
    plan = []
    for c in commits:
        entry: dict[str, Any] = {
            "sha": c.sha,
            "subject": c.subject,
            "change_id": c.change_ids[-1] if c.change_ids else None,
            "committer": c.committer,
        }
        if c.sha in known:
            entry["action"] = "none"
        else:
            existing, _ = _find_change(
                client, c.change_id or "", project, branch
            )
            if existing is None:
                entry["action"] = "create"
                entry["change_number"] = None
            else:
                _closed(existing, c)
                number = int(existing["_number"])
                entry["action"] = "update"
                entry["change_number"] = number
                entry["is_private"] = bool(existing.get("is_private"))
                entry["is_wip"] = bool(existing.get("work_in_progress"))
                entry["url"] = f"{base}/c/{project}/+/{number}"
        plan.append(entry)
    return plan


def _check_privacy(plan: list[dict[str, Any]], private: bool | None) -> None:
    """Refuse to update a private change nobody said to keep private."""
    numbers = [e["change_number"] for e in plan if e.get("is_private")]
    if private is not None or not numbers:
        return
    raise UploadError(
        ErrorCode.PRIVATE_CHANGE,
        f"Change {', '.join(map(str, numbers))} is private. Upload with "
        "--private to keep it private (with Jenkins and Maloo as "
        "reviewers), or with --public to make it public. Nothing was "
        "pushed.",
        exit_code=ExitCode.INVALID_INPUT,
        details={"private_changes": numbers},
    )


def _push_options(
    topic: str | None, private: bool | None, plan: list[dict[str, Any]],
    ci_reviewers: bool = True, wip: bool | None = None,
) -> list[str]:
    """The %options of the refs/for push."""
    options = [f"topic={topic}"] if topic else []
    if private:
        options.append("private")
        if ci_reviewers:
            options += [f"r={r}" for r in PRIVATE_REVIEWERS]
    elif private is False and any(e.get("is_private") for e in plan):
        options.append("remove-private")
    if wip:
        options.append("wip")
    elif wip is False and any(e.get("is_wip") for e in plan):
        options.append("ready")
    return options


def _check_signoffs(
    new: list[Commit], account: Account
) -> None:
    """Refuse a commit Gerrit's footer check would reject.

    Gerrit wants a Signed-off-by naming the author, the committer or the
    uploader.  The committer is rewritten to a registered address of the
    account, so the uploader's addresses stand in for it.
    """
    bad = []
    for c in new:
        allowed = {c.author_email.lower(), *(e.lower() for e in account.emails)}
        emails = {
            m.group(1).lower()
            for m in (re.search(r"<([^>]*)>", s) for s in c.signoffs) if m
        }
        if not emails & allowed:
            bad.append(c)
    if not bad:
        return
    raise UploadError(
        ErrorCode.NO_SIGNOFF,
        "Gerrit would reject the push: no Signed-off-by in the message "
        "footer names the author, committer or uploader ("
        f"'{account.username}': {', '.join(sorted(account.emails)) or 'none'}"
        "). Commits: "
        + "; ".join(
            f"{c.label()} [author {c.author_email}, "
            f"signoffs: {', '.join(c.signoffs) or 'none'}]"
            for c in bad
        )
        + ". Add a Signed-off-by for one of them, made by that person; "
        "never add one of the uploading account's own when it is a bot "
        f"({AUTHOR_VAR} set), which is refused. Nothing was rewritten "
        "or pushed.",
        exit_code=ExitCode.INVALID_INPUT,
    )


# Set in an account's credential set ("Name <email>"), it names the person
# who authors and signs off what that account uploads: a bot that cannot
# sign the Developer Certificate of Origin itself.
AUTHOR_VAR = "GERRIT_UPLOAD_AUTHOR"


def _named_author() -> tuple[str, str] | None:
    """(name, email) AUTHOR_VAR names, or None when it is not set."""
    named = os.environ.get(AUTHOR_VAR, "").strip()
    if not named:
        return None
    found = re.fullmatch(r"(.+?)\s*<([^<>\s]+@[^<>\s]+)>", named)
    if found is None:
        raise UploadError(
            ErrorCode.CONFIG_ERROR,
            f"{AUTHOR_VAR} must be 'Name <email>', not {named!r}.",
            exit_code=ExitCode.INVALID_INPUT,
        )
    return found.group(1), found.group(2)


def _check_authorship(new: list[Commit], account: Account) -> None:
    """Refuse a commit the uploading account wrote as itself.

    With AUTHOR_VAR set, a commit authored by the account, or by the named
    person without that person's Signed-off-by, or carrying the account's
    own Signed-off-by on anyone's commit, is not uploaded: a bot cannot
    sign the DCO.  Someone else's commit keeps its author.
    """
    person_id = _named_author()
    if person_id is None:
        return
    named = f"{person_id[0]} <{person_id[1]}>"
    person = person_id[1].lower()
    own = {e.lower() for e in account.emails}
    bad = []
    for c in new:
        signed = {
            m.group(1).lower()
            for m in (re.search(r"<([^>]*)>", s) for s in c.signoffs) if m
        }
        author = c.author_email.lower()
        if author in own or signed & own or (
            author == person and person not in signed
        ):
            bad.append(c)
    if not bad:
        return
    raise UploadError(
        ErrorCode.WRONG_AUTHOR,
        f"Commits uploaded as '{account.username}' are authored by "
        f"{named}, signed off by them, and carry no Signed-off-by of "
        f"'{account.username}'. Commits: "
        + "; ".join(
            f"{c.label()} [author {c.author_email}, "
            f"signoffs: {', '.join(c.signoffs) or 'none'}]"
            for c in bad
        )
        + f'. For the bot\'s own work, amend each with `git commit --amend '
        f'--author="{named}"`, replace its Signed-off-by lines of '
        f"'{account.username}' with `Signed-off-by: {named}`, and upload "
        "again. On someone else's commit, only delete the Signed-off-by of "
        f"'{account.username}'; if no sign-off then names its author, do "
        "not upload it: say so to the change. Nothing was rewritten or "
        "pushed.",
        exit_code=ExitCode.INVALID_INPUT,
    )


def _committer_rewrites(
    commits: list[Commit], known: set[str], account: Account, amend: bool,
    also: set[str] = frozenset(),
) -> list[Commit]:
    """The commits to recommit, parents first.

    One with a committer the account has not registered, or in ``also``
    (pushed with the account as author), and everything above it, since
    its parent changes.
    """
    rewrite: list[Commit] = []
    rewritten: set[str] = set()
    for c in commits:
        if c.sha in known:
            continue
        if c.committer_email not in account.emails or c.sha in also or (
            set(c.parents) & rewritten
        ):
            rewrite.append(c)
            rewritten.add(c.sha)
    foreign = [c for c in rewrite if c.committer_email not in account.emails]
    if foreign and (not amend or not account.preferred_email):
        to = f"{account.name} <{account.preferred_email}>"
        reason = (
            "--no-amend was given" if account.preferred_email
            else "the account has no email address to set"
        )
        raise UploadError(
            ErrorCode.COMMITTER_NOT_REGISTERED,
            "The committer email of "
            + "; ".join(f"{c.label()} [{c.committer}]" for c in foreign)
            + f" is not registered to '{account.username}' (registered: "
            f"{', '.join(sorted(account.emails)) or 'none'}), and "
            f"{reason}. Gerrit would reject the push."
            + (f" Drop --no-amend to set the committer to {to}."
               if account.preferred_email else ""),
        )
    return rewrite


def _add_current_patchsets(
    client: Any, plan: list[dict[str, Any]], named: Target | None
) -> None:
    """For a dry run: the patchset each update would follow."""
    for entry in plan:
        if entry["action"] != "update":
            continue
        number = entry["change_number"]
        if named and named.change_number == number:
            entry["current_patchset"] = named.current_patchset
            continue
        detail = _rest(
            f"reading change {number}", client.get_change, number,
            ["CURRENT_REVISION"],
        )
        current = detail.get("current_revision")
        entry["current_patchset"] = (
            (detail.get("revisions") or {}).get(current) or {}
        ).get("_number")


def _check_expected_patchset(
    client: Any, head_entry: dict[str, Any], expect: int
) -> None:
    """Refuse when the change has moved past the patchset HEAD replaces.

    Read fresh and as late as possible.  The whole point is to catch an
    uploader that overtook this one while the commit was being written,
    and the value read when the destination was resolved is stale by
    exactly the window that matters.
    """
    if head_entry["action"] != "update":
        raise UploadError(
            ErrorCode.INVALID_INPUT,
            "--expect-patchset names the patchset HEAD replaces, so it "
            "cannot be given for an upload that creates a new change.",
            exit_code=ExitCode.INVALID_INPUT,
        )
    number = head_entry["change_number"]
    detail = _rest(
        f"reading change {number}", client.get_change, number,
        ["CURRENT_REVISION", "DETAILED_ACCOUNTS"],
    )
    current = detail.get("current_revision")
    revision = (detail.get("revisions") or {}).get(current) or {}
    actual = revision.get("_number")
    head_entry["current_patchset"] = actual
    if actual == expect:
        return
    uploader = ((revision.get("uploader") or {}).get("name") or "").strip()
    raise UploadError(
        ErrorCode.STALE_PATCHSET,
        f"Change {number} is at patchset {actual}"
        + (f", uploaded by {uploader}" if uploader else "")
        + f", not the patchset {expect} this upload replaces: someone "
        f"else uploaded while this commit was being written, and what "
        f"they changed is not in what you are about to push. Rebase onto "
        f"patchset {actual} and upload again, or drop --expect-patchset "
        f"to supersede it anyway.",
        details={
            "change_number": number,
            "expected_patchset": expect,
            "current_patchset": actual,
            "current_uploader": uploader,
        },
        exit_code=ExitCode.INVALID_INPUT,
    )


def _bot_rebase_warnings(
    client: Any, plan: list[dict[str, Any]], commits: list[Commit], account: Account,
) -> list[str]:
    """A warning for each change whose current patchset an agent such as
    Patch Watcher uploaded onto another parent than the commit replacing
    it: pushing an edit of an earlier patchset would undo that rebase."""
    parent_of = {c.sha: (c.parents[0] if c.parents else "") for c in commits}
    found = []
    for entry in plan:
        if entry["action"] != "update" or not entry.get("change_number"):
            continue
        number = entry["change_number"]
        try:
            detail = client.get_change(
                number, ["CURRENT_REVISION", "CURRENT_COMMIT", "DETAILED_ACCOUNTS"])
        except Exception:
            continue
        current = detail.get("current_revision")
        revision = (detail.get("revisions") or {}).get(current) or {}
        uploader = revision.get("uploader") or {}
        if not is_bot_participant(uploader) or (
            (uploader.get("username") or "") == account.username
        ):
            continue
        parents = [p.get("commit") for p in (revision.get("commit") or {}).get("parents") or ()]
        ours = parent_of.get(entry["sha"], "")
        if not parents or not ours or ours in parents:
            continue
        found.append(
            f"Change {number}'s patchset {revision.get('_number')} was uploaded by "
            f"{uploader.get('name') or uploader.get('username')} onto "
            f"{parents[0][:12]}, and this commit sits on {ours[:12]}. If it "
            "edits an earlier patchset, pushing it undoes that upload (often a "
            "rebase): check out the current patchset (`gerrit checkout`) and "
            "redo the edit on it, unless moving the base is what you meant."
        )
    return found


def _push_failure(
    stderr: str,
    status: tuple[str, str] | None,
    remote: list[str],
    url: str,
    username: str,
    amended: list[dict[str, Any]],
    sha: str,
) -> UploadError:
    """The error for a push git or Gerrit refused."""
    if status is None:
        error = _transport_error(stderr, url, username)
        error.details["committer_amended"] = amended
        return error
    errors = [
        line for line in remote
        if line.lower().startswith(("error", "fatal"))
    ]
    hint = ""
    if "same change-id in multiple changes" in " ".join(
        [status[1], *remote]
    ).lower():
        hint = (
            "Hint: two commits in the pushed range carry the same "
            "Change-Id. Usually a new commit was made on top of an "
            "earlier patchset of the same change instead of amending it; "
            "squash them into one commit and upload again. This is not a "
            "duplicate change on the server."
        )
    details = {
        "rejection": status[1],
        "remote_messages": remote,
        "committer_amended": amended,
        "sha": sha,
    }
    if hint:
        details["hint"] = hint
    return UploadError(
        ErrorCode.PUSH_REJECTED,
        f"Gerrit rejected the push: {status[1]}"
        + (f" -- {' '.join(errors)}" if errors else "")
        + (f". HEAD had already been rewritten to {sha[:12]} to fix the "
           "committer; see details.committer_amended."
           if amended else "")
        + (f" {hint}" if hint else ""),
        details=details,
    )


# --------------------------------------------------------------------------
# Author edit: push as the account, then edit the author back
# --------------------------------------------------------------------------

def _author_edit_targets(
    new: list[Commit], account: Account, enabled: bool
) -> tuple[tuple[str, str] | None, set[str]]:
    """(person, shas) of the new commits AUTHOR_VAR's person wrote.

    Gerrit adds a pushed commit's author and the people its footers
    name as reviewers, and puts them in the attention set; a change
    edit published afterwards adds neither.  So these are pushed with
    the account as author and signer, and edited back once on Gerrit.
    """
    person = _named_author() if enabled else None
    if person is None:
        return None, set()
    email = person[1].lower()
    shas = {c.sha for c in new if c.author_email == email}
    if shas and not account.preferred_email:
        raise UploadError(
            ErrorCode.CONFIG_ERROR,
            f"Account {account.username} has no preferred email to push "
            f"{person[0]}'s commits as before editing the author back. "
            "Set one, or upload with --no-author-edit (the person is then "
            "added as a reviewer).",
            exit_code=ExitCode.INVALID_INPUT,
        )
    return person, shas


def _author_and_message(repo: str, sha: str) -> tuple[str, str, str]:
    """(author name, author email, message) of a commit, as text."""
    raw = _git(repo, ["cat-file", "commit", sha]).stdout
    header, _, message = raw.partition(b"\n\n")
    for line in _text(header).split("\n"):
        key, _, value = line.partition(" ")
        if key == "author":
            found = re.fullmatch(r"(.*) <(.*)> \d+ [+-]\d{4}", value)
            if found:
                return (found.group(1), found.group(2),
                        message.decode("utf-8", errors="replace"))
    raise UploadError(
        ErrorCode.GIT_ERROR, f"Cannot read the author of commit {sha}"
    )


def _reparent_and_push(
    client: Any, repo: str, url: str, ref: str, pushed: str,
    parent: tuple[str, int, int],
) -> None:
    """Push ``pushed`` again with its parent replaced, as a new patchset.

    The fallback when Gerrit refuses the REST rebase: the account may
    push a patchset to a change it does not own, but not rebase it
    (fb-203dede35c39, 403 on a change another account owns).  The edit
    of the parent changed only its author and message, so the tree of
    ``pushed`` is still right on top of it.  ``parent`` is the parent's
    new sha, change number and patchset; that patchset is fetched so
    the commit can be made locally.
    """
    final, number, patchset = parent
    parent_ref = f"refs/changes/{number % 100:02d}/{number}/{patchset}"
    with _Askpass(client.username, client.password) as askpass:
        _git(repo, [*_GIT_AUTH_ARGS, "fetch", "--no-tags", url, parent_ref],
             env=askpass.env())
        fields = _text(_git(repo, [
            "log", "-1", "--format=%an%x00%ae%x00%ad%x00%cn%x00%ce%x00%T",
            "--date=raw", pushed,
        ]).stdout).strip().split("\x00")
        message = _git(repo, ["cat-file", "commit", pushed]).stdout
        message = message.split(b"\n\n", 1)[1] if b"\n\n" in message else b""
        env = dict(os.environ, GIT_AUTHOR_NAME=fields[0],
                   GIT_AUTHOR_EMAIL=fields[1], GIT_AUTHOR_DATE=fields[2],
                   GIT_COMMITTER_NAME=fields[3], GIT_COMMITTER_EMAIL=fields[4])
        new = _text(_git(repo, ["commit-tree", fields[5], "-p", final],
                         env=env, stdin=message).stdout).strip()
        # Gerrit never advertises refs/for/, so "+" changes nothing there;
        # a plain remote that kept the first push would call it behind.
        result = _git(repo, [*_GIT_AUTH_ARGS, "push", "--porcelain", url,
                             f"+{new}:{ref}"], env=askpass.env(), check=False)
    status = _porcelain_status(_text(result.stdout))
    if result.returncode != 0 or status is None or status[0] == "!":
        raise UploadError(
            ErrorCode.GIT_ERROR,
            f"push of {new[:12]} onto {final[:12]} failed: "
            f"{_text(result.stderr).strip()}",
        )


def _edit_authors_back(
    client: Any, repo: str, plan: list[dict[str, Any]],
    originals: dict[str, tuple[str, str, str]], warnings: list[str],
    repush: Any = None,
) -> list[dict[str, Any]]:
    """Give each change pushed as the account its author and message back.

    Bottom up: a change whose parent moved is first rebased onto the
    parent's new patchset, then (if it is one of ``originals``, keyed by
    pushed sha) its author and message are set in a change edit, which
    is published with notify NONE.  When Gerrit refuses the rebase,
    ``repush(pushed, (final, number, patchset))`` pushes the commit onto
    the parent's new patchset instead.  Stops at the first failure with
    a warning naming what is left.  Returns what was done.
    """
    moved: dict[str, tuple[str, int, int]] = {}
    done: list[dict[str, Any]] = []
    for entry in plan:
        number = entry.get("change_number")
        if entry["action"] == "none":
            continue
        if number is None:
            if entry["sha"] in originals or moved:
                warnings.append(
                    f"Pushed, but the change {entry['sha'][:12]} became "
                    "could not be found, so its author was not edited "
                    "back; it and the changes above it keep the account "
                    "as author."
                )
                break
            continue
        pushed = entry["sha"]
        parent = _out(repo, ["rev-parse", f"{pushed}^"])
        original = originals.get(pushed)
        if parent not in moved and original is None:
            continue
        step = "rebase"
        try:
            rebased = parent in moved
            if rebased:
                try:
                    client.rebase_change_onto(number, moved[parent][0])
                except Exception as e:  # noqa: BLE001 -- fall back below
                    if repush is None:
                        raise
                    step = f"rebase ({e}) and the push onto the new parent"
                    repush(pushed, moved[parent])
            if original is not None:
                step = "edit"
                client.set_edit_author(number, original[0], original[1])
                client.set_edit_message(number, original[2])
                step = "publish"
                client.publish_edit(number, "NONE")
            step = "read"
            detail = client.get_change(number, ["CURRENT_REVISION"])
            final = detail["current_revision"]
            patchset = detail["revisions"][final]["_number"]
        except Exception as e:  # noqa: BLE001 -- reported as a warning
            # Entries done so far carry their final sha, not a pushed one.
            left = [
                other.get("change_number") for other in plan
                if other["sha"] in originals
            ]
            warnings.append(
                f"Pushed, but the {step} of change {number} failed ({e}), "
                f"so change(s) {', '.join(str(n) for n in left)} still "
                "have the account as author and signer. To fix one: edit "
                "it on Gerrit (author via REST PUT "
                "/changes/N/edit:identity, message via PUT "
                "/changes/N/edit:message, then POST /changes/N/edit:publish "
                "with notify NONE), then rebase the changes above it. "
                "Local HEAD was left at the pushed commits."
            )
            break
        moved[pushed] = (final, number, patchset)
        entry["pushed_sha"] = pushed
        entry["sha"] = final
        entry["patchset"] = patchset
        done.append({
            "change_number": number,
            "patchset": patchset,
            "sha": final,
            "pushed_sha": pushed,
            "rebased": rebased,
            "author": (f"{original[0]} <{original[1]}>"
                       if original is not None else None),
        })
    return done


def _move_head_to(
    client: Any, repo: str, url: str, number: int, patchset: int,
    final: str, pushed_head: str, warnings: list[str],
) -> bool:
    """Fetch the edited head and move HEAD to it if the tree is the same."""
    ref = f"refs/changes/{number % 100:02d}/{number}/{patchset}"
    with _Askpass(client.username, client.password) as askpass:
        fetched = _git(
            repo, [*_GIT_AUTH_ARGS, "fetch", "--no-tags", url, ref],
            env=askpass.env(), check=False,
        )
    if fetched.returncode != 0:
        warnings.append(
            f"Could not fetch {ref} to move HEAD to the edited commits; "
            f"HEAD is still {pushed_head[:12]}, authored by the account. "
            f"Run: gerrit checkout {number}"
        )
        return False
    trees = [
        _git(repo, ["rev-parse", "--verify", f"{sha}^{{tree}}"],
             check=False).stdout.strip()
        for sha in (final, pushed_head)
    ]
    if not trees[0] or trees[0] != trees[1]:
        warnings.append(
            f"Change {number} patchset {patchset} ({final[:12]}) does not "
            f"have the tree HEAD {pushed_head[:12]} has; HEAD was not "
            "moved to it."
        )
        return False
    moved = _git(
        repo, ["update-ref", "-m", "gerrit upload: author edited back",
               "HEAD", final, pushed_head], check=False,
    )
    if moved.returncode != 0:
        warnings.append(
            f"HEAD moved during the upload; it was not set to {final[:12]}, "
            f"change {number} patchset {patchset}."
        )
        return False
    return True


# --------------------------------------------------------------------------
# patch locks
# --------------------------------------------------------------------------

def _is_merge(commit: Commit) -> bool:
    return len(commit.parents) > 1


def _check_locks(
    client: Any,
    plan: list[dict[str, Any]],
    unlock_merges: bool,
    override_locks: bool,
) -> tuple[list[tuple[dict[str, Any], dict[str, Any]]], "UploadError | None"]:
    """Decide which locks an upload may lift, and refuse the rest.

    A change is locked when anyone holds the project's patch lock label
    (see patch_lock).  Merge and octopus commits are locked after every
    push, so that a rebase runs into the lock instead of moving them.

    Without ``override_locks`` an upload lifts a lock only in one case:
    ``unlock_merges`` (an explicit gc upload, the owner updating on
    purpose) and the only locked change it updates is one merge commit.
    Anything more -- several locked merges, a locked change that is no
    merge, any lock in a rebase-driven upload -- is refused, listing every
    locked change, so that the user decides; ``override_locks`` is their
    yes.

    Return: ([(plan entry, lock state)] to lift and set again, refusal);
            the refusal is an UploadError to raise, or None.
    """
    label = lock_label()
    pairs = []
    for entry in plan:
        if entry.get("action") != "update" or not entry.get("change_number"):
            continue
        _, state = _rest("reading the change's patch lock", fetch_lock_state,
                         client, entry["change_number"], label,
                         with_commit=True)
        if state["configured"] and state["locks"]:
            pairs.append((entry, state))
    if not pairs:
        return [], None
    merges = [p for p in pairs if p[1]["is_merge"]]
    if override_locks or (unlock_merges and len(merges) == 1
                          and len(pairs) == 1):
        return pairs, None

    def described(entry: dict[str, Any], state: dict[str, Any]) -> str:
        kind = "merge commit, " if state["is_merge"] else ""
        holders = holder_names([account_fields(a) for a in state["locks"]])
        return (f"{entry['change_number']} '{entry['subject']}' "
                f"({kind}locked by {holders})")

    count = f"{len(pairs)} locked change{'s' if len(pairs) > 1 else ''}"
    reasons = ""
    if merges:
        reasons += ("Merge commits are locked so that a rebase does not "
                    "move them. ")
    if len(merges) < len(pairs):
        reasons += ("Any other lock is someone's call that the change must "
                    "not move. " if merges else
                    "A lock is someone's call that the change must not "
                    "move. ")
    why = ("" if unlock_merges else
           "This upload comes from a rebase, which never lifts a lock on "
           "its own. ")
    refusal = UploadError(
        ErrorCode.CHANGE_LOCKED,
        f"This upload would update {count}: "
        f"{'; '.join(described(e, st) for e, st in pairs)}. {why}"
        f"{reasons}"
        f"To do it anyway, ask the user; with their OK run the upload "
        f"again with --override-locks: the locks are lifted for the upload "
        f"and set again after it.",
        details={
            "label": label,
            "locked": [
                {"change_number": e["change_number"], "subject": e["subject"],
                 "merge_commit": st["is_merge"],
                 "locked_by": [account_fields(a) for a in st["locks"]]}
                for e, st in pairs],
            "override": "--override-locks",
        },
    )
    return [], refusal


def _unlock_for_upload(
    client: Any, pairs: list[tuple[dict[str, Any], dict[str, Any]]],
    warnings: list[str],
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Lift the locks _check_locks allowed, before the push.

    Return: The (entry, state) pairs lifted, to set again after the push.

    Raises:
        UploadError: CHANGE_LOCKED when a lock cannot be removed; the
            locks removed so far are set again first.
    """
    if not pairs:
        return []
    me = _rest("reading the account", client.get_self_account).get(
        "_account_id")
    done = []
    for entry, state in pairs:
        removed, refused = _rest("removing a patch lock", remove_all_locks,
                                 client, entry["change_number"], state, me)
        if removed:
            done.append((entry, state))
            warnings.append(
                f"Overrode the {state.get('label')} lock of "
                f"{holder_names(removed)} on change "
                f"{entry['change_number']}: lifted for this upload and set "
                f"again after it.")
        if refused:
            _relock(client, done, [])
            raise UploadError(
                ErrorCode.CHANGE_LOCKED,
                f"Change {entry['change_number']} is locked and your account "
                f"may not remove the lock of {holder_names(refused)}; "
                f"nothing was pushed.",
                details={"label": state.get("label"),
                         "change_number": entry["change_number"]},
            )
    return done


def _relock(
    client: Any, pairs: list[tuple[dict[str, Any], dict[str, Any]]],
    warnings: list[str],
) -> list[int]:
    """Lock changes again (best effort). Return: the change numbers locked."""
    locked = []
    for entry, state in pairs:
        try:
            set_lock(client, entry["change_number"], state)
            locked.append(entry["change_number"])
        except Exception as e:  # the push is done; report, do not fail
            warnings.append(
                f"Could not lock change {entry['change_number']} again: {e}. "
                f"Run: gerrit lock {entry['change_number']}")
    return locked


def _lock_pushed_merges(
    client: Any, commits: list[Commit], plan: list[dict[str, Any]],
    warnings: list[str],
) -> list[int]:
    """Lock every merge commit the push created or updated.

    Return: The change numbers locked.  A project without the lock label,
            or a change already locked, is skipped.
    """
    label = lock_label()
    pairs = []
    for commit, entry in zip(commits, plan):
        if (entry.get("action") not in ("create", "update")
                or not entry.get("change_number") or not _is_merge(commit)):
            continue
        try:
            _, state = fetch_lock_state(client, entry["change_number"], label)
        except Exception as e:
            warnings.append(
                f"Could not read change {entry['change_number']}'s patch "
                f"lock to lock the merge commit: {e}")
            continue
        if not state["configured"] or state["locks"]:
            continue
        if not state["permitted"]:
            warnings.append(
                f"Change {entry['change_number']} is a merge commit, but "
                f"your account may not set {label}; it is not locked.")
            continue
        pairs.append((entry, state))
    return _relock(client, pairs, warnings)


def upload(
    client: Any,
    repo: str = ".",
    change: str | None = None,
    branch: str | None = None,
    project: str | None = None,
    topic: str | None = None,
    dry_run: bool = False,
    amend: bool = True,
    series: bool = False,
    expect_patchset: int | None = None,
    base: str | None = None,
    private: bool | None = None,
    ci_reviewers: bool = True,
    wip: bool | None = None,
    author_edit: bool = True,
    max_commits: int | None = None,
    unlock_merges: bool = False,
    override_locks: bool = False,
) -> dict[str, Any]:
    """Push HEAD to refs/for/<branch> as the client's account.

    With AUTHOR_VAR naming a person and ``author_edit`` on, that
    person's new commits are pushed authored and signed off by the
    account and then edited back on Gerrit with notify NONE, so the
    person is not added as a reviewer of their own change.

    Without ``series``, HEAD must be the only commit Gerrit does not
    have yet.  With it, every such commit between the branch and HEAD is
    uploaded, each to the change its own Change-Id names.

    ``base`` names another server branch HEAD is built on (a change
    rebased onto master-next while it still targets master): commits on
    it are left out of the range as Gerrit leaves them out of the push.

    Changes are public unless ``private`` is True, which uploads them
    private with Jenkins and Maloo as reviewers (without them when
    ``ci_reviewers`` is False, so CI neither builds nor tests them);
    False makes private ones public.  Left at None, updating a private
    change is refused.

    ``wip`` True marks the changes work in progress; False marks the
    ones that are work in progress ready for review.  Left at None, a
    change keeps the state it has, and a new one is ready.

    Patch locks (see patch_lock): every merge or octopus commit pushed is
    locked afterwards, so that a rebase runs into the lock.  With
    ``unlock_merges`` (the owner updating on purpose; a rebase-driven
    upload leaves it False) one locked merge commit is lifted, updated and
    locked again.  Any other locked change in the way refuses the upload,
    listing them all; ``override_locks`` lifts every one and sets it again
    after the push.  A dry run reports the list instead of refusing.

    Raises:
        UploadError: on every refusal and failure.  Nothing has been
            pushed when it is raised, and commits have been rewritten
            only if its details say so.
    """
    if not getattr(client, "authenticated", False):
        raise UploadError(
            ErrorCode.AUTH_MISSING,
            "Uploading needs GERRIT_USER and GERRIT_PASS; select the "
            "account with --user.",
            exit_code=ExitCode.AUTH_ERROR,
        )
    if topic is not None and (not topic or re.search(r"[\s,%]", topic)):
        raise UploadError(
            ErrorCode.INVALID_INPUT,
            f"Topic '{topic}' cannot be passed as a push option (no "
            "whitespace, ',' or '%'). Upload without --topic and set it "
            "with: gerrit set-topic <change> <topic>",
            exit_code=ExitCode.INVALID_INPUT,
        )

    if not ci_reviewers and not private:
        raise UploadError(
            ErrorCode.INVALID_INPUT,
            "--no-ci-reviewers applies to a private upload only; a public "
            "change is built and tested without being asked.",
            exit_code=ExitCode.INVALID_INPUT,
        )

    if expect_patchset is not None and series:
        raise UploadError(
            ErrorCode.INVALID_INPUT,
            "--expect-patchset applies to the one change HEAD updates, "
            "which --series does not have. Upload the series without it.",
            exit_code=ExitCode.INVALID_INPUT,
        )

    repo = _toplevel(repo)
    head_sha = _out(repo, ["rev-parse", "--verify", "HEAD^{commit}"])
    head = _read_commits(repo, ["-1", head_sha])[0]

    project, branch, named = _resolve_destination(
        client, repo, head, change, project, branch, series
    )
    if not series and head.change_id is None:
        raise UploadError(
            ErrorCode.NO_CHANGE_ID,
            f"HEAD {head.sha[:12]} ('{head.subject}') has no Change-Id "
            "trailer; Gerrit refuses it. Add one (the commit-msg hook "
            "generates it).",
        )

    account = _account(client)
    url = push_url(client.url, project, client.username)
    _check_url_rewrites(repo, url)

    warnings = []
    if _out(repo, ["status", "--porcelain", "--untracked-files=no"]):
        warnings.append(
            "The work tree has uncommitted changes to tracked files; they "
            "are not in any commit and are not uploaded."
        )

    with _Askpass(client.username, client.password) as askpass:
        tip = _branch_tip(repo, url, client, project, branch, askpass)
        if base and base != branch:
            base_tip = _branch_tip(repo, url, client, project, base, askpass)
            commits = _read_commits(
                repo, [f"^{tip}", f"^{base_tip}", head.sha]
            )
            # Name the range by the base: it is what HEAD sits on.
            over, over_tip = base, base_tip
        else:
            base = None
            commits = _read_commits(repo, [f"{tip}..{head.sha}"])
            over, over_tip = branch, tip
        if not commits:
            raise UploadError(
                ErrorCode.NO_NEW_CHANGES,
                f"HEAD {head.sha[:12]} is already on "
                f"{f'{branch} or {base}' if base else branch}; there is "
                "nothing to upload.",
            )
        limit = MAX_COMMITS if max_commits is None else max_commits
        if len(commits) > limit:
            raise UploadError(
                ErrorCode.TOO_MANY_COMMITS,
                f"HEAD is {len(commits)} commits ahead of {project} "
                f"{over}, over the limit of {limit}; Gerrit would open a "
                "change for each. HEAD is "
                "probably based on another branch -- check --branch, or "
                "if HEAD is based on another server branch such as "
                "master-next, pass --base that-branch. A series that "
                "really is this long needs --max-commits N, and only "
                "when the user asked for it to go up.",
            )

        known = _with_ancestors(
            commits, _known_on_gerrit(client, [c.sha for c in commits])
        )
        new = [c for c in commits if c.sha not in known]
        if not new:
            raise UploadError(
                ErrorCode.NO_NEW_CHANGES,
                f"Every commit between {over} and HEAD {head.sha[:12]} "
                "is already on Gerrit; there is nothing new to upload.",
            )

        _check_duplicate_change_ids(commits, known, named, over, over_tip)

        plan = None
        try:
            _check_range(commits, new, head, series, named, project, branch)
            plan = _plan(client, commits, known, project, branch)
            _check_authorship(new, account)
            _check_signoffs(new, account)
            person, author_edits = _author_edit_targets(
                new, account, author_edit
            )
            rewrite = _committer_rewrites(
                commits, known, account, amend, also=author_edits
            )
            head_entry = plan[-1]
            if expect_patchset is not None:
                _check_expected_patchset(client, head_entry, expect_patchset)
        except UploadError as e:
            hint = _amend_hint(commits, new, series, plan, over, over_tip)
            if hint:
                e.message += hint
                e.details["hint"] = hint.strip()
            raise
        _check_privacy(plan, private)
        to_lift, lock_refusal = _check_locks(client, plan, unlock_merges,
                                             override_locks)
        if lock_refusal and not dry_run:
            raise lock_refusal
        if lock_refusal:
            warnings.append(lock_refusal.message)
        warnings.extend(_bot_rebase_warnings(client, plan, commits, account))

        to = f"{account.name} <{account.preferred_email}>"
        amended = [
            {"old_sha": c.sha, "new_sha": None, "subject": c.subject,
             "from": c.committer, "to": to}
            for c in rewrite
        ]

        ref = f"refs/for/{branch}"
        options = _push_options(topic, private, plan, ci_reviewers, wip)
        if options:
            ref += "%" + ",".join(options)

        def push_args(sha: str) -> list[str]:
            return [*_GIT_AUTH_ARGS, "push", "--porcelain", url,
                    f"{sha}:{ref}"]

        data: dict[str, Any] = {
            "dry_run": dry_run,
            "pushed": False,
            "series": series,
            "project": project,
            "branch": branch,
            "base": base,
            "ref": ref,
            "topic": topic,
            "private": bool(private),
            "reviewers_added": (list(PRIVATE_REVIEWERS)
                                if private and ci_reviewers else []),
            "wip": (bool(head_entry.get("is_wip")) if wip is None
                    else wip),
            "account": account.username,
            "sha": head.sha,
            "change_number": head_entry.get("change_number"),
            "change_id": head_entry["change_id"],
            "url": head_entry.get("url"),
            "new_change": head_entry["action"] == "create",
            "committer_amended": amended,
            "author_edit": [
                {"sha": c.sha, "subject": c.subject,
                 "change_number": e.get("change_number"),
                 "author": f"{person[0]} <{person[1]}>" if person else None,
                 "pushed_as": to}
                for c, e in zip(commits, plan) if c.sha in author_edits
            ],
            "commits": plan,
            "warnings": warnings,
            "lock": {
                "label": lock_label(),
                "overridden": [e["change_number"] for e, _ in to_lift],
                "needs_override": (lock_refusal.details["locked"]
                                   if lock_refusal else []),
                "merges_to_lock": [e.get("change_number") or e["subject"]
                                   for c, e in zip(commits, plan)
                                   if _is_merge(c)
                                   and e["action"] != "none"],
                "locked": [],
            },
        }

        if dry_run:
            _add_current_patchsets(client, plan, named)
            data["current_patchset"] = head_entry.get("current_patchset")
            data["push"] = {
                "command": shlex.join(["git", *push_args(
                    ("<HEAD after author and committer rewrite>"
                     if author_edits else "<HEAD after committer amend>")
                    if rewrite else head.sha
                )]),
                "env": askpass.overrides(redact=True),
            }
            return data

        # Before any rewrite: a lock that cannot be removed stops the
        # upload with the commits untouched.
        unlocked = _unlock_for_upload(client, to_lift, warnings)
        originals = {
            sha: _author_and_message(repo, sha) for sha in author_edits
        }
        if rewrite:
            try:
                mapping = _rewrite_chain(
                    repo, rewrite, head.sha, account.name,
                    account.preferred_email or "", author_edits=author_edits,
                )
            except BaseException:
                _relock(client, unlocked, warnings)
                raise
            originals = {mapping[k]: v for k, v in originals.items()}
            for entry in amended:
                entry["new_sha"] = mapping[entry["old_sha"]]
            for entry in plan:
                if entry["sha"] in mapping:
                    entry["old_sha"] = entry["sha"]
                    entry["sha"] = mapping[entry["sha"]]
                    entry["committer"] = to
            data["sha"] = mapping[head.sha]

        result = _git(
            repo, push_args(data["sha"]), env=askpass.env(), check=False
        )

    stdout, stderr = _text(result.stdout), _text(result.stderr)
    remote = _remote_lines(stderr)
    status = _porcelain_status(stdout)
    if result.returncode != 0 or status is None or status[0] == "!":
        _relock(client, unlocked, warnings)
        if author_edits and _git(
            repo, ["update-ref", "-m", "gerrit upload: push failed",
                   "HEAD", head.sha, data["sha"]], check=False,
        ).returncode == 0:
            # The account-authored copies were only for the push.
            amended, data["sha"] = [], head.sha
        raise _push_failure(
            stderr, status, remote, url, client.username, amended, data["sha"]
        )

    for entry in plan:
        if entry["action"] == "none":
            continue
        number, patchset = _patchset_of(
            client, entry["change_id"], project, branch, entry["sha"],
            entry.get("change_number"),
        )
        entry["change_number"] = number
        entry["patchset"] = patchset
        if number:
            entry["url"] = f"{client.url.rstrip('/')}/c/{project}/+/{number}"


    if author_edits:
        pushed_head = data["sha"]
        done = _edit_authors_back(
            client, repo, plan, originals, warnings,
            repush=lambda sha, parent: _reparent_and_push(
                client, repo, url, ref, sha, parent),
        )
        data["author_edit"] = done
        if done:
            data["author_edit_note"] = (
                "Expected: each change in author_edit[] got two patchsets, "
                "the push with the account as author, then the change edit "
                "that put the author back (notify NONE). Not a bug; "
                "patchset is the edited one.")
        if (done and head_entry.get("pushed_sha") == pushed_head
                and _move_head_to(
                    client, repo, url, head_entry["change_number"],
                    head_entry["patchset"], head_entry["sha"], pushed_head,
                    warnings)):
            data["sha"] = head_entry["sha"]

    # After the author edits: a lock would refuse their change edit.
    relocked = _relock(client, unlocked, warnings)
    data["lock"]["locked"] = sorted(set(relocked) | set(
        _lock_pushed_merges(client, commits, plan, warnings)))
    data.update({
        "pushed": True,
        "change_number": head_entry.get("change_number"),
        "patchset": head_entry.get("patchset"),
        "url": head_entry.get("url"),
        "remote_messages": remote,
    })
    return data
