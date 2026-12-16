"""Gerrit REST API client for comment operations."""

import base64
import os
import re
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, urlsplit

import requests
from llm_tool_common.config import load_env_files
from pygerrit2 import (  # type: ignore[import-untyped]
    Anonymous,
    GerritRestAPI,
    HTTPBasicAuth,
)

from .mode import MODE_ENV_VAR, PATCHSET_LEVEL, wrap_rest


def with_patchset_comment(
    comments: Optional[dict[str, list[dict[str, Any]]]],
    message: str,
    unresolved: bool = False,
) -> dict[str, list[dict[str, Any]]]:
    """comments plus message as the first patchset-level comment.

    The web UI posts its reply box this way, as a thread anyone can
    answer; a review's own "message" only makes a change log entry,
    which nobody can reply to.
    """
    merged = {path: list(entries) for path, entries in (comments or {}).items()}
    merged.setdefault(PATCHSET_LEVEL, []).insert(
        0, {"message": message, "unresolved": unresolved})
    return merged


# Credential loading is shared with jira-tool, maloo-tool and jenkins-tool so
# all of them resolve configuration by the same rules: a variable already set
# in the environment always wins, then GERRIT_CLI_ENV_FILE if it names a file,
# then ~/.config/gerrit-cli/.env.
#
# This used to be a private loader calling load_dotenv(override=True) over
# every location, which meant the .env file BEAT the real environment -- so a
# parent process could not choose the identity of a gerrit it spawned, and
# exporting GERRIT_USER by hand silently did nothing.
#

def _load_env_file() -> None:
    """Load the shared env files, keeping the mode out of them.

    The mode variable is a guardrail, not configuration: it comes from
    the process environment only, never from a .env file.
    """
    protected = os.environ.get(MODE_ENV_VAR)
    try:
        load_env_files("gerrit-cli")
    finally:
        if protected is None:
            os.environ.pop(MODE_ENV_VAR, None)
        else:
            os.environ[MODE_ENV_VAR] = protected


# This runs at import, before a command can report anything, so a
# GERRIT_CLI_ENV_FILE naming no file is kept and raised as a
# GerritConfigError where the configuration is first needed.
try:
    _load_env_file()
    ENV_FILE_ERROR: str | None = None
except FileNotFoundError as e:
    ENV_FILE_ERROR = str(e)


# Config file location for error messages
CONFIG_PATH = Path.home() / ".config" / "gerrit-cli" / ".env"

# Default Gerrit URL for when only a change number is provided
# Falls back to GERRIT_URL environment variable
DEFAULT_GERRIT_URL: str | None = os.environ.get("GERRIT_URL")

# The credential set --user selected; cli.py sets it before any client
# exists.  A set inherits GERRIT_SSH_USER from the default one, so it is
# no evidence of whose SSH login the set wants.
CREDENTIAL_SET: str | None = None


# A Change-Id as the commit-msg hook writes it: 'I' plus a 40-character
# SHA1.  Prefixes are accepted too, since Gerrit's change: operator
# resolves them; 8 characters keeps ordinary words out.
CHANGE_ID_RE = re.compile(r"I[0-9a-fA-F]{8,40}")

# Change-Id -> change number, keyed by server.  Resolving costs a query,
# and a single command can parse the same handle many times.
_CHANGE_ID_CACHE: dict[tuple[str, str], int] = {}


CREDENTIAL_HINT = (
    "Set GERRIT_USER and GERRIT_PASS, or run "
    "`install.sh --configure --only gerrit`. The password is generated "
    "in Gerrit under Settings > HTTP Credentials."
)


# The server that GERRIT_USER and GERRIT_PASS are for when GERRIT_URL is
# not set: the default of the maloo, pw and release-priority tools, which
# read the same credentials.
DEFAULT_CREDENTIAL_URL = "https://review.whamcloud.com"


def _origin(url: str) -> tuple[str, str, int] | None:
    """The scheme, host and port of url, or None if url has no clear one.

    A URL with user info, a bad port, no host or a scheme other than
    http(s) has none, so it matches no configured server.
    """
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if (scheme not in ("http", "https") or "@" in parts.netloc
            or not parts.hostname):
        return None
    return scheme, parts.hostname.lower(), port or (
        443 if scheme == "https" else 80)


def _host(url: str) -> str:
    """The host name of url, for a message: never the user info."""
    origin = _origin(url)
    return origin[1] if origin else "an unclear server"


def _held_back_hint(url: str) -> str:
    """Why a request to url went without GERRIT_USER and GERRIT_PASS."""
    configured = os.environ.get("GERRIT_URL") or DEFAULT_CREDENTIAL_URL
    return (f"The login in GERRIT_USER and GERRIT_PASS is for "
            f"{_host(configured)}, so the client does not send it to "
            f"{_host(url)}; see 'A second server' in the gerrit-cli README.")


def is_credential_server(url: str) -> bool:
    """True if url is on the server that GERRIT_USER and GERRIT_PASS are for.

    That is the origin of GERRIT_URL, else of DEFAULT_CREDENTIAL_URL.
    A URL can come from text of other people, such as a commit message,
    so the env credential goes to no other server.
    """
    origin = _origin(url)
    configured = os.environ.get("GERRIT_URL") or DEFAULT_CREDENTIAL_URL
    return origin is not None and origin == _origin(configured)


class GerritConfigError(Exception):
    """Raised when Gerrit configuration is missing."""
    pass


class GerritAuthRequired(GerritConfigError):
    """Raised when an operation needs credentials that are not set.

    A subclass of GerritConfigError so callers that already handle a
    missing configuration keep working.
    """
    pass


class _ReadOnlyRestAPI(GerritRestAPI):
    """An anonymous REST client that refuses writes rather than trying.

    Public Gerrit serves reads to anyone, so the tool is useful with no
    credentials at all.  A write without them fails at the server with a
    403 whose body says nothing about credentials being the fix; every
    write in this package goes through post/put/delete/review, so
    refusing here covers them all, including ones added later.
    """

    # Set when the env login exists but is for another server.
    held_back: str | None = None

    def _refuse(self, *_args: Any, **_kwargs: Any) -> Any:
        raise GerritAuthRequired(
            "Gerrit credentials are required to change anything -- reply, "
            "vote, push, abandon, reviewers. Reading works without them. "
            + (self.held_back or CREDENTIAL_HINT)
        )

    def get(self, *args: Any, **kwargs: Any) -> Any:
        try:
            return super().get(*args, **kwargs)
        except requests.HTTPError as exc:
            status = getattr(exc.response, "status_code", None)
            if (self.held_back and status in (401, 403, 404)
                    and self.held_back not in str(exc)):
                exc.args = (f"{exc} {self.held_back}",) + exc.args[1:]
            raise

    post = _refuse
    put = _refuse
    delete = _refuse
    review = _refuse


class GerritCommentsClient:
    """Client for interacting with Gerrit comments via REST API."""

    def __init__(
        self,
        url: Optional[str] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
    ):
        """Initialize the Gerrit client.

        Args:
            url: Gerrit server URL. Defaults to GERRIT_URL env var.
            username: Gerrit username. Defaults to GERRIT_USER env var,
                if url is on the server it is for (is_credential_server).
            password: Gerrit HTTP password. Defaults to GERRIT_PASS env
                var, on the same condition.

        Raises:
            GerritConfigError: If required credentials are not configured.
        """
        if ENV_FILE_ERROR:
            raise GerritConfigError(ENV_FILE_ERROR)
        self.url = url or os.environ.get("GERRIT_URL")
        # Another server reads anonymously.
        own = bool(self.url) and is_credential_server(self.url)
        self.username = username or (
            os.environ.get("GERRIT_USER") if own else None)
        self.password = password or (
            os.environ.get("GERRIT_PASS") if own else None)
        # An account chosen for this client, by argument or by --user, is
        # the one its SSH fallbacks act as too.
        self._chosen_user = username or (
            self.username if CREDENTIAL_SET else None
        )

        if not self.url:
            raise GerritConfigError(
                "Missing configuration: GERRIT_URL. "
                f"Set the environment variable or create {CONFIG_PATH}"
            )

        # Credentials are optional: reads are served anonymously by a
        # public Gerrit, and half a credential is not a credential --
        # Gerrit rejects a request carrying one, where the same request
        # with no Authorization header would have been answered.
        if self.username and self.password:
            self.rest = GerritRestAPI(
                url=self.url, auth=HTTPBasicAuth(self.username, self.password)
            )
        else:
            # Anonymous() rather than auth=None: None makes pygerrit2 take
            # a ~/.netrc login as the client's own.  requests still adds
            # a ~/.netrc entry for the request's host, the user's own
            # setting for that host.
            self.rest = _ReadOnlyRestAPI(url=self.url, auth=Anonymous())
            if (not own and os.environ.get("GERRIT_USER")
                    and os.environ.get("GERRIT_PASS")):
                self.rest.held_back = _held_back_hint(self.url)
        self.rest.kwargs["timeout"] = 60
        # The drafts mode gate rewrites review posts into drafts.
        self.rest = wrap_rest(self.rest)

    @property
    def authenticated(self) -> bool:
        """True when this client can change anything."""
        return bool(self.username and self.password)

    @staticmethod
    def extract_change_id(text: str) -> str | None:
        """Return the Change-Id in a change handle, if it is one.

        Accepts the bare Change-Id, Gerrit's project~branch~Change-Id
        triplet (URL-encoded or not) and the /q/ URLs Gerrit links to.
        """
        candidate = text.strip().replace("%7E", "~").replace("%7e", "~")
        candidate = candidate.rstrip("/").split("/")[-1].split("~")[-1]
        if CHANGE_ID_RE.fullmatch(candidate):
            return candidate
        return None

    @classmethod
    def resolve_change_id(
        cls, change_id: str, base_url: str | None = None
    ) -> int:
        """Look up the change number a Change-Id names.

        Args:
            change_id: The Change-Id, with its leading 'I'
            base_url: Gerrit to query. Defaults to DEFAULT_GERRIT_URL.

        Returns:
            The change number

        Raises:
            ValueError: If the Change-Id matches no change, or matches
                several and none of them is the only open one.
        """
        base = (base_url or DEFAULT_GERRIT_URL or "").rstrip("/")
        cache_key = (base, change_id.lower())
        cached = _CHANGE_ID_CACHE.get(cache_key)
        if cached is not None:
            return cached

        client = cls(url=base or None)
        matches = client.search_changes(
            f"change:{change_id}", limit=10, options=[]
        )
        if not matches:
            raise ValueError(
                f"No change on {client.url.rstrip('/')} has Change-Id "
                f"{change_id}"
            )

        chosen = matches[0]
        if len(matches) > 1:
            # One Change-Id, several changes: a backport series shares
            # the Change-Id across branches. An open one is what the
            # caller is working on; anything else needs the number.
            open_changes = [
                c for c in matches if c.get("status") == "NEW"
            ]
            if len(open_changes) != 1:
                listed = ", ".join(
                    f"{c.get('_number')} ({c.get('branch')}, "
                    f"{c.get('status')})"
                    for c in matches
                )
                raise ValueError(
                    f"Change-Id {change_id} matches {len(matches)} "
                    f"changes: {listed}. Pass the change number."
                )
            chosen = open_changes[0]

        number = int(chosen["_number"])
        _CHANGE_ID_CACHE[cache_key] = number
        return number

    @classmethod
    def parse_gerrit_url(
        cls, url: str, default_base_url: str | None = None
    ) -> tuple[str, int]:
        """Parse a Gerrit URL, change number or Change-Id.

        Supports:
        - https://review.whamcloud.com/c/fs/lustre-release/+/61965
        - https://review.whamcloud.com/fs/lustre-release/+/61965 (no "/c/")
        - https://review.whamcloud.com/61965
        - https://review.whamcloud.com/c/fs/lustre-release/+/61965/3 (with patchset)
        - 61965 (just the change number, uses default base URL)
        - If2706506135264f501c6cbc6243ed449f9792605 (Change-Id, resolved
          against the server; also the project~branch~Change-Id triplet)

        Args:
            url: Gerrit URL, change number or Change-Id
            default_base_url: Base URL to use if only a change number is provided.
                              Defaults to DEFAULT_GERRIT_URL.

        Returns:
            Tuple of (base_url, change_number)
        """
        # Check if it's just a number
        if url.isdigit():
            base = default_base_url or DEFAULT_GERRIT_URL
            if not base and ENV_FILE_ERROR:
                raise GerritConfigError(ENV_FILE_ERROR)
            if not base:
                raise ValueError(
                    f"Could not parse Gerrit URL or change number: {url}. "
                    "Set GERRIT_URL environment variable to use change numbers directly."
                )
            return base, int(url)

        # Pattern for project/+/number style URLs, with or without the "/c/":
        # .../c/fs/lustre-release/+/61965 and the bare .../fs/lustre-release/+/61965
        match = re.match(r"(https?://[^/]+)/(?:[^/]+/)*\+/(\d+)(?:/\d+)?", url)
        if match:
            return match.group(1), int(match.group(2))

        # Pattern for simple /number style URLs
        match = re.match(r"(https?://[^/]+)/(\d+)(?:/\d+)?", url)
        if match:
            return match.group(1), int(match.group(2))

        change_id = cls.extract_change_id(url)
        if change_id:
            base = default_base_url or DEFAULT_GERRIT_URL
            if not base and ENV_FILE_ERROR:
                raise GerritConfigError(ENV_FILE_ERROR)
            if not base:
                raise ValueError(
                    f"Could not resolve Change-Id {change_id}. "
                    "Set GERRIT_URL environment variable to use Change-Ids "
                    "directly."
                )
            # A Change-Id URL can name a server other than the default.
            match = re.match(r"(https?://[^/]+)/", url)
            if match:
                base = match.group(1)
            return base, cls.resolve_change_id(change_id, base)

        raise ValueError(
            f"Could not parse Gerrit URL, change number or Change-Id: {url}"
        )

    def get_change_detail(self, change_number: int) -> dict[str, Any]:
        """Get detailed information about a change.

        Args:
            change_number: The change number

        Returns:
            Dict with change details including revisions
        """
        return self.rest.get(
            f"/changes/{change_number}?"
            "o=ALL_REVISIONS&o=CURRENT_REVISION&o=CURRENT_COMMIT&o=DETAILED_ACCOUNTS"
        )

    def get_change(
        self, change_number: int, options: list[str] | None = None
    ) -> dict[str, Any]:
        """Get a change with just the output options asked for."""
        query = "&".join(f"o={opt}" for opt in options or [])
        return self.rest.get(
            f"/changes/{change_number}" + (f"?{query}" if query else "")
        )

    def get_mergeable(
        self, change_number: int, revision: str = "current"
    ) -> dict[str, Any]:
        """Whether a revision still merges into its branch as it is.

        Gerrit works this out on request; review.whamcloud.com leaves
        'mergeable' out of the change itself.  The answer carries
        submit_type, strategy and mergeable.
        """
        return self.rest.get(
            f"/changes/{change_number}/revisions/{revision}/mergeable"
        )

    def get_self_account(self) -> dict[str, Any]:
        """The account these credentials log in as."""
        return self.rest.get("/accounts/self")

    def get_branch_revision(self, project: str, branch: str) -> str | None:
        """The commit a branch points at on the server, or None if the
        project has no such branch.

        One REST call; ``git ls-remote`` takes seconds, because the
        server advertises every ref (refs/changes/* runs to 185,000).
        """
        try:
            info = self.rest.get(
                f"/projects/{quote(project, safe='')}"
                f"/branches/{quote(branch, safe='')}")
        except Exception as e:
            if getattr(getattr(e, "response", None), "status_code", None) == 404:
                return None
            raise
        return info.get("revision") if isinstance(info, dict) else None

    def get_self_emails(self) -> list[dict[str, Any]]:
        """Email addresses registered to the logged-in account."""
        return self.rest.get("/accounts/self/emails")

    def get_comments(
        self, change_number: int, context_padding: int | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Get all published comments for a change.

        Args:
            change_number: The change number
            context_padding: When set, each comment on a file line also
                carries ``context_lines``: the lines it is on plus this
                many either side, cut by the server (Gerrit 3.4+).

        Returns:
            Dict mapping file paths to lists of comments
        """
        query = (f"?enable-context=true&context-padding={context_padding}"
                 if context_padding is not None else "")
        return self.rest.get(f"/changes/{change_number}/comments{query}")

    def get_messages(self, change_number: int) -> list[dict[str, Any]]:
        """Get all review messages (top-level comments) for a change.

        These are the overall review comments posted when someone submits a review,
        as opposed to inline comments on specific files/lines.

        Args:
            change_number: The change number

        Returns:
            List of message dicts with keys: id, author, date, message, _revision_number
        """
        return self.rest.get(f"/changes/{change_number}/messages")

    def post_review(
        self,
        change_number: int,
        revision_id: str,
        message: Optional[str] = None,
        comments: Optional[dict[str, list[dict[str, Any]]]] = None,
        labels: Optional[dict[str, int]] = None,
        unresolved: bool = False,
        thread: bool = True,
    ) -> dict[str, Any]:
        """Post a review with optional comments and labels.

        Args:
            change_number: The change number
            revision_id: The revision SHA or "current"
            message: Optional overall review message, posted as a
                patchset-level comment (see with_patchset_comment)
            comments: Optional dict mapping file paths to comment lists
            labels: Optional dict mapping label names to values
            unresolved: Open the message's thread as unresolved
            thread: False posts the message as a bare change message,
                a change log entry nobody can reply to

        Returns:
            Response from the API
        """
        review_input: dict[str, Any] = {}

        if message and thread:
            comments = with_patchset_comment(comments, message, unresolved)
        elif message:
            review_input["message"] = message

        if comments:
            review_input["comments"] = comments

        if labels:
            review_input["labels"] = labels

        return self.rest.post(
            f"/changes/{change_number}/revisions/{revision_id}/review",
            json=review_input,
        )

    def get_drafts(self, change_number: int) -> dict[str, list[dict[str, Any]]]:
        """Get the draft comments of the logged-in account on a change.

        Returns:
            Dict mapping file paths to lists of draft comments
        """
        return self.rest.get(f"/changes/{change_number}/drafts")

    def create_draft(self, change_number: int, revision_id: str,
                     comment: dict[str, Any]) -> dict[str, Any]:
        """Create a draft comment (a CommentInput with "path") on a
        revision; returns the CommentInfo, whose "id" names the draft."""
        return self.rest.put(
            f"/changes/{change_number}/revisions/{revision_id}/drafts",
            json=comment,
        )

    def update_draft(self, change_number: int, revision_id: str,
                     draft_id: str, comment: dict[str, Any]) -> dict[str, Any]:
        """Change one of the logged-in account's draft comments (a
        CommentInput); returns the CommentInfo. The draft stays a draft."""
        return self.rest.put(
            f"/changes/{change_number}/revisions/{revision_id}"
            f"/drafts/{draft_id}",
            json=comment,
        )

    def delete_draft(self, change_number: int, revision_id: str,
                     draft_id: str) -> None:
        """Delete one of the logged-in account's draft comments."""
        self.rest.delete(
            f"/changes/{change_number}/revisions/{revision_id}/drafts/{draft_id}")

    def delete_comment(self, change_number: int, revision_id: str,
                       comment_id: str, reason: str) -> dict[str, Any]:
        """Replace a published comment's text with Gerrit's removal notice
        and the reason, and resolve it; needs the Administrate Server
        capability. Gerrit rewrites the change's history, so every
        change-message id from this point on changes."""
        return self.rest.post(
            f"/changes/{change_number}/revisions/{revision_id}"
            f"/comments/{comment_id}/delete",
            json={"reason": reason},
        )

    def delete_message(self, change_number: int, message_id: str,
                       reason: str) -> dict[str, Any]:
        """Replace a change message with Gerrit's removal notice and the
        reason; needs the Administrate Server capability. The message and
        every later one get new ids."""
        return self.rest.post(
            f"/changes/{change_number}/messages/{message_id}/delete",
            json={"reason": reason},
        )

    def publish_drafts(self, change_number: int) -> dict[str, Any]:
        """Publish every draft comment of the logged-in account on the
        change, on all patch sets.

        In drafts mode the gate rewrites a review POST into drafts, so
        this call publishes nothing. cmd_publish_drafts refuses first.
        """
        return self.rest.post(
            f"/changes/{change_number}/revisions/current/review",
            json={"drafts": "PUBLISH_ALL_REVISIONS"},
        )

    def reply_to_comment(
        self,
        change_number: int,
        revision_id: str,
        file_path: str,
        comment_id: str,
        message: str,
        line: Optional[int] = None,
        mark_resolved: bool = False,
    ) -> dict[str, Any]:
        """Reply to a specific comment.

        Args:
            change_number: The change number
            revision_id: The revision SHA or "current"
            file_path: Path to the file containing the comment
            comment_id: ID of the comment to reply to
            message: Reply message
            line: Line number (should match original comment)
            mark_resolved: Whether to mark the thread as resolved

        Returns:
            Response from the API
        """
        comment_input = {
            "in_reply_to": comment_id,
            "message": message,
            "unresolved": not mark_resolved,
        }

        if line is not None:
            comment_input["line"] = line

        comments = {file_path: [comment_input]}

        return self.post_review(
            change_number=change_number,
            revision_id=revision_id,
            comments=comments,
        )

    def format_change_url(self, project: str, change_number: int) -> str:
        """Format a web URL for a change.

        Args:
            project: Project name
            change_number: Change number

        Returns:
            Full URL to the change
        """
        return f"{self.url}/c/{project}/+/{change_number}"

    def get_reviewers(self, change_number: int) -> list[dict[str, Any]]:
        """Get all reviewers for a change.

        Args:
            change_number: The change number

        Returns:
            List of reviewer account dicts
        """
        return self.rest.get(f"/changes/{change_number}/reviewers")

    def add_reviewer(
        self,
        change_number: int,
        reviewer: str,
        state: str = "REVIEWER",
    ) -> dict[str, Any]:
        """Add a reviewer to a change.

        Args:
            change_number: The change number
            reviewer: Account ID, email, or username of the reviewer
            state: "REVIEWER" (default) or "CC"

        Returns:
            Response with added reviewer info
        """
        return self.rest.post(
            f"/changes/{change_number}/reviewers",
            json={"reviewer": reviewer, "state": state},
        )

    def remove_reviewer(self, change_number: int, reviewer: str) -> None:
        """Remove a reviewer from a change.

        Args:
            change_number: The change number
            reviewer: Account ID, email, or username of the reviewer
        """
        self.rest.delete(f"/changes/{change_number}/reviewers/{reviewer}")

    def delete_vote(
        self, change_number: int, account: int | str, label: str
    ) -> None:
        """Remove one account's vote on a label of a change.

        Gerrit lets an account remove its own vote, and others' where it
        has the label's Remove Label permission (or owns the change, or
        is an admin); it answers 403 otherwise.

        Args:
            change_number: The change number
            account: Account ID, username, or "self"
            label: The label's name
        """
        self.rest.post(
            f"/changes/{change_number}/reviewers/{account}/votes/{label}/delete",
            json={},
        )

    def abandon_change(
        self,
        change_number: int,
        message: str = "",
    ) -> dict[str, Any]:
        """Abandon a Gerrit change.

        Tries REST API first, falls back to SSH if REST returns 401.

        Args:
            change_number: The change number
            message: Optional message explaining why

        Returns:
            Response from the API (change info)
        """
        body: dict[str, Any] = {}
        if message:
            body["message"] = message
        try:
            return self.rest.post(
                f"/changes/{change_number}/abandon",
                json=body,
            )
        except Exception as e:
            if "401" not in str(e):
                raise
            # REST 401 — fall back to SSH
            return self._abandon_via_ssh(change_number, message)

    def _abandon_via_ssh(
        self,
        change_number: int,
        message: str = "",
    ) -> dict[str, Any]:
        """Abandon a change via Gerrit SSH interface.

        Used as fallback when REST API returns 401.
        Discovers SSH user from GERRIT_SSH_USER env var,
        git remote URL, or GERRIT_USER.

        Args:
            change_number: The change number
            message: Optional message explaining why

        Returns:
            Dict with change_number and status
        """
        import subprocess
        from urllib.parse import urlparse

        parsed = urlparse(self.url)
        host = parsed.hostname
        ssh_port = os.environ.get("GERRIT_SSH_PORT", "29418")
        ssh_user = self._ssh_user(host)

        if not ssh_user:
            raise Exception(
                "Cannot determine SSH user for Gerrit. "
                "Set GERRIT_SSH_USER env var or configure "
                "a git remote pointing to Gerrit."
            )

        cmd = [
            "ssh", "-p", ssh_port,
            f"{ssh_user}@{host}",
            "gerrit", "review", "--abandon",
        ]
        if message:
            cmd.extend(["--message", f'"{message}"'])
        cmd.append(f"{change_number},1")

        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )
        if result.returncode != 0:
            stderr = result.stderr.decode().strip()
            raise Exception(
                f"SSH abandon failed for {change_number}: {stderr}"
            )
        return {
            "status": "ABANDONED",
            "_number": change_number,
        }

    def set_topic(
        self,
        change_number: int,
        topic: str,
    ) -> dict[str, Any]:
        """Set the topic on a Gerrit change.

        Tries REST API first, falls back to SSH if REST returns 401.

        Args:
            change_number: The change number
            topic: The topic name to set

        Returns:
            Dict with change_number and topic
        """
        try:
            self.rest.put(
                f"/changes/{change_number}/topic",
                json={"topic": topic},
            )
            return {"_number": change_number, "topic": topic}
        except Exception as e:
            if "401" not in str(e):
                raise
            return self._set_topic_via_ssh(change_number, topic)

    def _set_topic_via_ssh(
        self,
        change_number: int,
        topic: str,
    ) -> dict[str, Any]:
        """Set topic via Gerrit SSH interface.

        Used as fallback when REST API returns 401.
        """
        import subprocess
        from urllib.parse import urlparse

        parsed = urlparse(self.url)
        host = parsed.hostname
        ssh_port = os.environ.get("GERRIT_SSH_PORT", "29418")
        ssh_user = self._ssh_user(host)

        if not ssh_user:
            raise Exception(
                "Cannot determine SSH user for Gerrit. "
                "Set GERRIT_SSH_USER env var or configure "
                "a git remote pointing to Gerrit."
            )

        cmd = [
            "ssh", "-p", ssh_port,
            f"{ssh_user}@{host}",
            "gerrit", "set-topic",
            str(change_number),
            topic,
        ]

        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )
        if result.returncode != 0:
            stderr = result.stderr.decode().strip()
            raise Exception(
                f"SSH set-topic failed for {change_number}: {stderr}"
            )
        return {
            "_number": change_number,
            "topic": topic,
        }

    def get_hashtags(
        self,
        change_number: int,
    ) -> list[str]:
        """Get the hashtags on a Gerrit change.

        Args:
            change_number: The change number

        Returns:
            List of hashtag strings
        """
        return self.rest.get(f"/changes/{change_number}/hashtags")

    def get_related_changes(
        self,
        change_number: int,
    ) -> list[dict]:
        """Get the relation chain for a change (git parent/child series).

        Returns changes in order from series root (ancestor) to tip
        (descendant). The current change is included in the list.

        Args:
            change_number: The change number

        Returns:
            List of dicts with keys: _change_number, _revision_number,
            _current_revision_number, status, change_id, and commit
            (the related patchset's commit: sha in commit.commit,
            subject in commit.subject)
        """
        result = self.rest.get(
            f"/changes/{change_number}/revisions/current/related"
        )
        return result.get("changes", [])

    def get_current_revisions(
        self,
        change_numbers: list[int],
    ) -> dict[int, str]:
        """Map each change to its current revision sha, in one query.

        For a merged change that is the commit that landed.
        """
        if not change_numbers:
            return {}
        query = " OR ".join(f"change:{n}" for n in change_numbers)
        changes = self.search_changes(
            query, limit=len(change_numbers), options=["CURRENT_REVISION"]
        )
        return {
            c["_number"]: c["current_revision"]
            for c in changes
            if c.get("_number") and c.get("current_revision")
        }

    def add_hashtags(
        self,
        change_number: int,
        add: list[str],
        remove: list[str] | None = None,
    ) -> list[str]:
        """Add (and optionally remove) hashtags on a Gerrit change.

        Args:
            change_number: The change number
            add: Hashtags to add
            remove: Hashtags to remove (optional)

        Returns:
            Updated list of hashtags on the change
        """
        body: dict[str, Any] = {"add": add}
        if remove:
            body["remove"] = remove
        return self.rest.post(
            f"/changes/{change_number}/hashtags",
            json=body,
        )

    def restore_change(
        self,
        change_number: int,
        message: str = "",
    ) -> dict[str, Any]:
        """Restore an abandoned Gerrit change.

        Tries REST API first, falls back to SSH if REST returns 401.

        Args:
            change_number: The change number
            message: Optional message explaining why

        Returns:
            Response from the API (change info)
        """
        body: dict[str, Any] = {}
        if message:
            body["message"] = message
        try:
            return self.rest.post(
                f"/changes/{change_number}/restore",
                json=body,
            )
        except Exception as e:
            if "401" not in str(e):
                raise
            return self._restore_via_ssh(change_number, message)

    def _restore_via_ssh(
        self,
        change_number: int,
        message: str = "",
    ) -> dict[str, Any]:
        """Restore a change via Gerrit SSH interface."""
        import subprocess
        from urllib.parse import urlparse

        parsed = urlparse(self.url)
        host = parsed.hostname
        ssh_port = os.environ.get("GERRIT_SSH_PORT", "29418")
        ssh_user = self._ssh_user(host)

        if not ssh_user:
            raise Exception(
                "Cannot determine SSH user for Gerrit. "
                "Set GERRIT_SSH_USER env var or configure "
                "a git remote pointing to Gerrit."
            )

        cmd = [
            "ssh", "-p", ssh_port,
            f"{ssh_user}@{host}",
            "gerrit", "review", "--restore",
        ]
        if message:
            cmd.extend(["--message", f'"{message}"'])
        cmd.append(f"{change_number},1")

        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )
        if result.returncode != 0:
            stderr = result.stderr.decode().strip()
            raise Exception(
                f"SSH restore failed for {change_number}: {stderr}"
            )
        return {
            "status": "NEW",
            "_number": change_number,
        }

    def rebase_change(
        self,
        change_number: int,
    ) -> dict[str, Any]:
        """Trigger a server-side rebase of a Gerrit change.

        Tries REST API first, falls back to SSH if REST returns 401.

        Args:
            change_number: The change number

        Returns:
            Response from the API (change info)
        """
        try:
            return self.rest.post(
                f"/changes/{change_number}/rebase",
                json={},
            )
        except Exception as e:
            if "401" not in str(e):
                raise
            return self._rebase_via_ssh(change_number)

    def rebase_change_onto(
        self, change_number: int, base: str
    ) -> dict[str, Any]:
        """Rebase a change onto a commit (a patchset of another change)."""
        return self.rest.post(
            f"/changes/{change_number}/rebase", json={"base": base}
        )

    def set_edit_author(
        self, change_number: int, name: str, email: str
    ) -> Any:
        """Set the author in the change edit, creating the edit."""
        return self.rest.put(
            f"/changes/{change_number}/edit:identity",
            json={"name": name, "email": email, "type": "AUTHOR"},
        )

    def set_edit_message(self, change_number: int, message: str) -> Any:
        """Set the commit message in the change edit."""
        return self.rest.put(
            f"/changes/{change_number}/edit:message",
            json={"message": message},
        )

    def publish_edit(self, change_number: int, notify: str = "NONE") -> Any:
        """Publish the change edit as a new patchset."""
        return self.rest.post(
            f"/changes/{change_number}/edit:publish",
            json={"notify": notify},
        )

    def _rebase_via_ssh(
        self,
        change_number: int,
    ) -> dict[str, Any]:
        """Rebase a change via Gerrit SSH interface."""
        import subprocess
        from urllib.parse import urlparse

        parsed = urlparse(self.url)
        host = parsed.hostname
        ssh_port = os.environ.get("GERRIT_SSH_PORT", "29418")
        ssh_user = self._ssh_user(host)

        if not ssh_user:
            raise Exception(
                "Cannot determine SSH user for Gerrit. "
                "Set GERRIT_SSH_USER env var or configure "
                "a git remote pointing to Gerrit."
            )

        # Get current patchset number
        change = self.get_change_detail(change_number)
        revisions = change.get("revisions", {})
        current_ps = 1
        for rev_data in revisions.values():
            ps = rev_data.get("_number", 1)
            if ps > current_ps:
                current_ps = ps

        cmd = [
            "ssh", "-p", ssh_port,
            f"{ssh_user}@{host}",
            "gerrit", "review", "--rebase",
            f"{change_number},{current_ps}",
        ]

        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
        )
        if result.returncode != 0:
            stderr = result.stderr.decode().strip()
            raise Exception(
                f"SSH rebase failed for {change_number}: {stderr}"
            )
        return {
            "status": "NEW",
            "_number": change_number,
        }

    def get_diff(
        self,
        change_number: int,
        file_path: str,
        revision_a: Optional[str],
        revision_b: str = "current",
    ) -> dict[str, Any]:
        """Get the diff for a file between two revisions.

        Args:
            change_number: The change number
            file_path: Path to the file
            revision_a: Base revision (patchset number or SHA), or None
                for revision_b's parent commit
            revision_b: Target revision (default "current")

        Returns:
            Diff info from the API
        """
        encoded_path = quote(file_path, safe="")
        base = f"?base={revision_a}" if revision_a is not None else ""
        return self.rest.get(
            f"/changes/{change_number}/revisions/{revision_b}"
            f"/files/{encoded_path}/diff{base}"
        )

    def get_files_between_patchsets(
        self,
        change_number: int,
        patchset_a: Optional[int],
        patchset_b: int,
    ) -> dict[str, dict[str, Any]]:
        """Get list of files changed between two patchsets.

        Args:
            change_number: The change number
            patchset_a: Base patchset number, or None for patchset_b's
                parent commit
            patchset_b: Target patchset number

        Returns:
            Dict mapping file paths to file info
        """
        base = f"?base={patchset_a}" if patchset_a is not None else ""
        return self.rest.get(
            f"/changes/{change_number}/revisions/{patchset_b}/files{base}"
        )

    def get_text(self, endpoint: str) -> str:
        """The text of an endpoint that answers with a file: /patch, /content.

        Gerrit sends the file as a JSON string to a request that accepts
        JSON, and pygerrit2 parses that string.  Gerrit sends base64 to
        any other request.  Content-Type shows which body arrived:
        pygerrit2 uses the same header to decide if it parses JSON.  Do
        not guess from the body: source text can also decode as base64.

        Raises:
            ValueError: The body is not JSON and not base64.
        """
        body, response = self.rest.get(endpoint, return_response=True)
        content_type = response.headers.get("Content-Type", "")
        if content_type.split(";")[0] == "application/json":
            return body
        return base64.b64decode(body, validate=True).decode(
            "utf-8", errors="replace")

    def _ssh_user(self, host: str) -> str:
        """Who a REST-to-SSH fallback logs in as.

        The account chosen for this client, so that a fallback never acts
        as someone else; otherwise GERRIT_SSH_USER, then discovery.
        """
        if self._chosen_user:
            return self._chosen_user
        return (
            os.environ.get("GERRIT_SSH_USER", "")
            or self._discover_ssh_user(host)
        )

    @staticmethod
    def _discover_ssh_user(host: str) -> str:
        """Try to find SSH username for Gerrit.

        Checks in order:
        1. Git remote URLs with ssh://user@host
        2. Shell alias definitions (gitpush* aliases)
        3. User config .env file (not cwd .env which
           may be a template)

        Args:
            host: Gerrit hostname to match against

        Returns:
            Username string, or empty string if not found
        """
        import subprocess

        # 1. Check git remotes
        try:
            result = subprocess.run(
                ["git", "remote", "-v"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=5,
            )
            if result.returncode == 0:
                for line in result.stdout.decode().splitlines():
                    if host in line and "ssh://" in line:
                        match = re.match(
                            r".*ssh://([^@]+)@"
                            + re.escape(host),
                            line,
                        )
                        if match:
                            return match.group(1)
        except Exception:
            pass

        # 2. Check shell aliases (bash)
        try:
            result = subprocess.run(
                ["bash", "-ic", "alias"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=5,
            )
            if result.returncode == 0:
                for line in result.stdout.decode().splitlines():
                    if host in line and "ssh://" in line:
                        match = re.search(
                            r"ssh://([^@]+)@"
                            + re.escape(host),
                            line,
                        )
                        if match:
                            return match.group(1)
        except Exception:
            pass

        # 3. Check user config .env directly
        user_env = (
            Path.home() / ".config"
            / "gerrit-cli" / ".env"
        )
        if user_env.exists():
            try:
                for line in user_env.read_text().splitlines():
                    line = line.strip()
                    if line.startswith("GERRIT_USER="):
                        val = line.split("=", 1)[1].strip()
                        if val and val != "your-username":
                            return val
            except Exception:
                pass

        return ""

    def suggest_accounts(
        self,
        query: str,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Suggest accounts matching a query string (fuzzy search).

        Args:
            query: Search string (name, email, or username)
            limit: Maximum number of results

        Returns:
            List of matching account dicts with _account_id, name, email, username
        """
        encoded_query = quote(query, safe="")
        return self.rest.get(f"/accounts/?suggest&q={encoded_query}&n={limit}")

    def search_accounts(
        self,
        name: Optional[str] = None,
        email: Optional[str] = None,
        username: Optional[str] = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Search for accounts by name, email, or username.

        Args:
            name: Search by display name
            email: Search by email
            username: Search by username
            limit: Maximum number of results

        Returns:
            List of matching account dicts
        """
        parts = []
        if name:
            parts.append(f"name:{name}")
        if email:
            parts.append(f"email:{email}")
        if username:
            parts.append(f"username:{username}")

        if not parts:
            return []

        query = " OR ".join(parts)
        encoded_query = quote(query, safe="")
        # o=DETAILS: without it Gerrit returns bare _account_ids, and a
        # caller matching on name (reviewer-candidates --load) finds none.
        return self.rest.get(
            f"/accounts/?q={encoded_query}&n={limit}&o=DETAILS")

    def search_changes(
        self,
        query: str,
        limit: int = 25,
        start: int = 0,
        options: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Search for changes using a Gerrit query string.

        Args:
            query: Gerrit search query (e.g. "owner:self status:open",
                   "project:fs/lustre-release topic:LU-12345")
            limit: Maximum number of results (default 25)
            start: Offset for pagination (default 0)
            options: Additional output options (e.g. ["CURRENT_REVISION",
                     "DETAILED_ACCOUNTS"]). If None, includes
                     CURRENT_REVISION and DETAILED_ACCOUNTS.

        Returns:
            List of change dicts matching the query
        """
        if options is None:
            options = ["CURRENT_REVISION", "DETAILED_ACCOUNTS"]

        encoded_query = quote(query, safe="")
        params = f"/changes/?q={encoded_query}&n={limit}&S={start}"
        for opt in options:
            params += f"&o={opt}"

        return self.rest.get(params)

    def search_all(
        self,
        query: str,
        max_results: int = 500,
        page_size: int = 100,
        options: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Search, following Gerrit's pages until the results run out or
        ``max_results`` are in.

        Gerrit marks the last change of a page with ``_more_changes`` when
        there are more; that flag, not a full page, decides -- a server may
        cap a page below what was asked for. When the results are cut at
        ``max_results``, the last one kept still carries ``_more_changes``,
        so a caller can tell a complete answer from a truncated one.
        """
        results: list[dict[str, Any]] = []
        start = 0
        while len(results) < max_results:
            page = self.search_changes(
                query,
                limit=min(page_size, max_results - len(results)),
                start=start,
                options=options,
            )
            if not page:
                break
            results.extend(page)
            if not page[-1].get("_more_changes"):
                break
            start += len(page)
        return results
