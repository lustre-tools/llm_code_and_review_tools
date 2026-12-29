"""Unit tests for CLI module."""

import json

import pytest
import responses
from click.testing import CliRunner

from jira_tool.cli import (
    _normalize_comment,
    _normalize_comments,
    _normalize_issue,
    _parse_visibility,
    extract_issue_key,
    extract_field,
    main,
)
from jira_tool.commands._helpers import _trim_issue


@pytest.fixture
def runner():
    """Create CLI runner."""
    return CliRunner()


@pytest.fixture
def mock_env(monkeypatch):
    """Set up mock environment variables."""
    monkeypatch.setenv("JIRA_SERVER", "https://jira.example.com")
    monkeypatch.setenv("JIRA_TOKEN", "test-token")


class TestExtractField:
    """Tests for extract_field function."""

    def test_simple_field(self):
        """Should extract top-level field."""
        data = {"key": "PROJ-123", "status": "Open"}
        assert extract_field(data, "key") == "PROJ-123"
        assert extract_field(data, "status") == "Open"

    def test_nested_field(self):
        """Should extract nested field with dot notation."""
        data = {"assignee": {"name": "jdoe", "displayName": "John Doe"}}
        assert extract_field(data, "assignee.name") == "jdoe"
        assert extract_field(data, "assignee.displayName") == "John Doe"

    def test_missing_field(self):
        """Should return None for missing field."""
        data = {"key": "PROJ-123"}
        assert extract_field(data, "status") is None
        assert extract_field(data, "assignee.name") is None


class TestTrimIssue:
    """Tests for _trim_issue, which --fields output goes through."""

    def test_a_field_under_another_name_survives(self):
        issue = _normalize_issue({"key": "A-1", "fields": {
            "fixVersions": [{"name": "2.18"}]}})
        assert _trim_issue(issue, ["fixVersions"]) == {
            "key": "A-1", "fix_versions": ["2.18"]}


class TestExtractIssueKey:
    """Tests for extract_issue_key function."""

    def test_bare_key(self):
        """Should return bare key unchanged."""
        assert extract_issue_key("PROJ-123") == "PROJ-123"
        assert extract_issue_key("LU-19839") == "LU-19839"
        assert extract_issue_key("ABC_DEF-1") == "ABC_DEF-1"

    def test_browse_url(self):
        """Should extract key from browse URL."""
        assert extract_issue_key("https://jira.example.com/browse/PROJ-123") == "PROJ-123"
        assert extract_issue_key("https://jira.whamcloud.com/browse/LU-19839") == "LU-19839"
        assert extract_issue_key("http://jira.example.com/browse/TEST-1") == "TEST-1"

    def test_browse_url_with_query(self):
        """Should extract key from browse URL with query params."""
        assert extract_issue_key("https://jira.example.com/browse/PROJ-123?focusedCommentId=123") == "PROJ-123"

    def test_rest_api_url(self):
        """Should extract key from REST API URL."""
        assert extract_issue_key("https://jira.example.com/rest/api/2/issue/PROJ-123") == "PROJ-123"

    def test_fallback_pattern_match(self):
        """Should find key pattern anywhere in string."""
        assert extract_issue_key("some text PROJ-456 more text") == "PROJ-456"

    def test_invalid_returns_original(self):
        """Should return original if no key found."""
        assert extract_issue_key("not-a-key") == "not-a-key"
        assert extract_issue_key("lowercase-123") == "lowercase-123"


class TestNormalizeIssue:
    """Tests for issue normalization."""

    def test_normalize_full_issue(self):
        """Should normalize all fields."""
        raw = {
            "key": "PROJ-123",
            "id": "10001",
            "self": "https://jira.example.com/rest/api/2/issue/10001",
            "fields": {
                "summary": "Test issue",
                "description": "Issue description",
                "status": {"name": "Open"},
                "priority": {"name": "High"},
                "issuetype": {"name": "Bug"},
                "project": {"key": "PROJ"},
                "assignee": {"displayName": "John Doe"},
                "reporter": {"displayName": "Jane Doe"},
                "resolution": {"name": "Fixed"},
                "created": "2024-01-15T10:00:00.000+0000",
                "updated": "2024-01-15T12:00:00.000+0000",
                "labels": ["bug", "urgent"],
                "components": [{"name": "llite"}],
                "fixVersions": [{"name": "Lustre 2.18.0"}],
                "versions": [{"name": "Lustre 2.17.0"}],
            },
        }

        result = _normalize_issue(raw)

        assert result["key"] == "PROJ-123"
        assert result["id"] == "10001"
        assert result["summary"] == "Test issue"
        assert result["description"] == "Issue description"
        assert result["status"] == "Open"
        assert result["priority"] == "High"
        assert result["issue_type"] == "Bug"
        assert result["project"] == "PROJ"
        assert result["assignee"] == "John Doe"
        assert result["reporter"] == "Jane Doe"
        assert result["resolution"] == "Fixed"
        assert result["labels"] == ["bug", "urgent"]
        assert result["components"] == ["llite"]
        assert result["fix_versions"] == ["Lustre 2.18.0"]
        assert result["affects_versions"] == ["Lustre 2.17.0"]

    def test_normalize_issue_with_null_fields(self):
        """Should handle null/missing fields."""
        raw = {
            "key": "PROJ-123",
            "fields": {
                "summary": "Test",
                "assignee": None,
                "resolution": None,
            },
        }

        result = _normalize_issue(raw)

        assert result["assignee"] is None
        assert result["resolution"] is None
        assert result["fix_versions"] == []


class TestNormalizeComment:
    """Tests for comment normalization."""

    def test_normalize_comment(self):
        """Should normalize comment fields."""
        raw = {
            "id": "12345",
            "body": "Comment text",
            "author": {
                "displayName": "John Doe",
                "emailAddress": "john@example.com",
            },
            "updateAuthor": {"displayName": "Jane Doe"},
            "created": "2024-01-15T10:00:00.000+0000",
            "updated": "2024-01-15T12:00:00.000+0000",
        }

        result = _normalize_comment(raw)

        assert result["id"] == "12345"
        assert result["body"] == "Comment text"
        assert result["author"] == "John Doe"
        assert result["author_email"] == "john@example.com"
        assert result["update_author"] == "Jane Doe"

    def test_normalize_comment_with_visibility(self):
        """Should include visibility when present."""
        raw = {
            "id": "12345",
            "body": "Restricted",
            "author": {"displayName": "John Doe"},
            "visibility": {"type": "role", "value": "Developers"},
            "created": "2024-01-15T10:00:00.000+0000",
        }

        result = _normalize_comment(raw)

        assert result["visibility"]["type"] == "role"
        assert result["visibility"]["value"] == "Developers"

    def test_normalize_comment_without_visibility(self):
        """Should not include visibility when absent."""
        raw = {
            "id": "12345",
            "body": "Public",
            "author": {"displayName": "John Doe"},
            "created": "2024-01-15T10:00:00.000+0000",
        }

        result = _normalize_comment(raw)

        assert "visibility" not in result


class TestParseVisibility:
    """Tests for _parse_visibility helper."""

    def test_parse_role_visibility(self):
        """Should parse role:Name format."""
        result = _parse_visibility("role:Developers")
        assert result == {"type": "role", "value": "Developers"}

    def test_parse_group_visibility(self):
        """Should parse group:Name format."""
        result = _parse_visibility("group:jira-users")
        assert result == {"type": "group", "value": "jira-users"}

    def test_parse_visibility_with_spaces(self):
        """Should handle spaces around colon."""
        result = _parse_visibility("role : Project Admins")
        assert result == {"type": "role", "value": "Project Admins"}

    def test_parse_visibility_case_insensitive_type(self):
        """Should accept uppercase type."""
        result = _parse_visibility("Role:Developers")
        assert result == {"type": "role", "value": "Developers"}

    def test_parse_visibility_no_colon(self):
        """Should reject missing colon."""
        from click import BadParameter

        with pytest.raises(BadParameter, match="Invalid visibility format"):
            _parse_visibility("Developers")

    def test_parse_visibility_invalid_type(self):
        """Should reject invalid type."""
        from click import BadParameter

        with pytest.raises(BadParameter, match="Invalid visibility type"):
            _parse_visibility("user:john")

    def test_parse_visibility_empty_value(self):
        """Should reject empty value."""
        from click import BadParameter

        with pytest.raises(BadParameter, match="cannot be empty"):
            _parse_visibility("role:")


class TestNormalizeComments:
    """Tests for comments batch normalization."""

    def test_normalize_comments_with_content(self):
        """Should include full comment content."""
        raw = {
            "comments": [
                {
                    "id": "1",
                    "body": "First",
                    "author": {"displayName": "User"},
                    "created": "2024-01-15T10:00:00.000+0000",
                },
                {
                    "id": "2",
                    "body": "Second",
                    "author": {"displayName": "User"},
                    "created": "2024-01-15T11:00:00.000+0000",
                },
            ],
            "total": 2,
        }

        result = _normalize_comments(raw, summary_only=False)

        assert result["total_comments"] == 2
        assert len(result["comments"]) == 2
        assert result["comments"][0]["body"] == "First"

    def test_normalize_comments_summary_only(self):
        """Should only include summaries."""
        raw = {
            "comments": [
                {
                    "id": "1",
                    "body": "A" * 200,
                    "author": {"displayName": "User"},
                    "created": "2024-01-15T10:00:00.000+0000",
                },
            ],
            "total": 1,
        }

        result = _normalize_comments(raw, summary_only=True)

        assert "comments" not in result
        assert "comments_summary" in result
        assert result["comments_summary"][0]["body_preview"].endswith("...")
        assert len(result["comments_summary"][0]["body_preview"]) <= 103  # 100 + "..."


class TestCLIIssueGet:
    """Tests for 'jira get' command."""

    @responses.activate
    def test_issue_get_success(self, runner, mock_env):
        """Should return issue in envelope."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={
                "key": "PROJ-123",
                "fields": {
                    "summary": "Test issue",
                    "status": {"name": "Open"},
                },
            },
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "get","PROJ-123"])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert data["data"]["key"] == "PROJ-123"
        assert data["meta"]["command"] == "get"

    @responses.activate
    def test_issue_get_custom(self, runner, mock_env):
        """--custom asks for every field with their names, and returns
        the non-empty custom fields by name as readable values."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={
                "key": "PROJ-123",
                "names": {
                    "customfield_1": "Steps To Reproduce",
                    "customfield_2": "Severity",
                    "customfield_3": "Empty",
                    "customfield_4": "Owners",
                    "customfield_5": "Steps To Reproduce",
                },
                "fields": {
                    "summary": "Test issue",
                    "customfield_1": {"type": "doc", "version": 1, "content": [
                        {"type": "paragraph", "content": [{"type": "text", "text": "mount it"}]},
                    ]},
                    "customfield_2": {"value": "3", "id": "21084"},
                    "customfield_3": None,
                    "customfield_4": [{"displayName": "A"}, {"displayName": "B"}],
                    "customfield_5": "plain",
                },
            },
            status=200,
        )

        result = runner.invoke(main, ["get", "PROJ-123", "--custom"])

        assert result.exit_code == 0
        custom = json.loads(result.output)["custom_fields"]
        assert custom == {
            "Steps To Reproduce": "mount it",
            "Severity": "3",
            "Owners": ["A", "B"],
            "customfield_5": "plain",
        }
        params = responses.calls[0].request.params
        assert params["expand"] == "names"
        assert "*all" in params["fields"].split(",")

    @responses.activate
    def test_issue_get_custom_with_fields(self, runner, mock_env):
        """--fields with --custom returns the named fields and the
        custom fields, not every field that *all brought."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={
                "key": "PROJ-123",
                "names": {"customfield_1": "Conclusion"},
                "fields": {
                    "summary": "Test issue",
                    "description": "long text",
                    "labels": ["x"],
                    "customfield_1": "done",
                },
            },
            status=200,
        )

        result = runner.invoke(main, ["get", "PROJ-123", "--fields", "summary", "--custom"])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["summary"] == "Test issue"
        assert "description" not in data
        assert "labels" not in data
        assert data["custom_fields"] == {"Conclusion": "done"}

    @responses.activate
    def test_issue_get_without_custom(self, runner, mock_env):
        """Without --custom, get adds no custom_fields and no expand."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"key": "PROJ-123", "fields": {"summary": "Test issue"}},
            status=200,
        )

        result = runner.invoke(main, ["get", "PROJ-123"])

        assert result.exit_code == 0
        assert "custom_fields" not in json.loads(result.output)
        assert "expand" not in responses.calls[0].request.params

    @pytest.mark.parametrize("alias", ["view", "show"])
    @responses.activate
    def test_alias_is_get(self, runner, mock_env, alias):
        """'jira view' and 'jira show' run get, and stay out of --help."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"key": "PROJ-123", "fields": {"summary": "Test issue"}},
            status=200,
        )

        result = runner.invoke(main, ["--envelope", alias, "PROJ-123"])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["data"]["key"] == "PROJ-123"
        assert data["meta"]["command"] == "get"
        help_out = runner.invoke(main, ["--help"]).output
        assert f" {alias} " not in help_out

    @responses.activate
    def test_issue_get_not_found(self, runner, mock_env):
        """Should return error envelope for 404."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-999",
            json={"errorMessages": ["Issue not found"]},
            status=404,
        )

        result = runner.invoke(main, ["--envelope", "get","PROJ-999"])

        assert result.exit_code == 3  # NOT_FOUND
        data = json.loads(result.output)
        assert data["ok"] is False
        assert "ISSUE_NOT_FOUND" in data["error"]["code"]

    @responses.activate
    def test_missing_filter_is_not_a_missing_issue(self, runner, mock_env):
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/filter/99999",
            json={"errorMessages": ["The selected filter is not available to you"]},
            status=404,
        )

        result = runner.invoke(main, ["filter", "get", "99999"])

        assert result.exit_code == 3
        assert json.loads(result.output)["code"] == "NOT_FOUND"

    @responses.activate
    def test_issue_get_pretty(self, runner, mock_env):
        """Should format with indentation when --pretty."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"key": "PROJ-123", "fields": {}},
            status=200,
        )

        result = runner.invoke(main, ["--pretty", "get", "PROJ-123"])

        assert result.exit_code == 0
        assert "\n" in result.output
        assert "  " in result.output

    @responses.activate
    def test_issue_get_output_field(self, runner, mock_env):
        """Should output only requested field as plain text."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={
                "key": "PROJ-123",
                "fields": {"status": {"name": "Open"}, "summary": "Test issue"},
            },
            status=200,
        )

        result = runner.invoke(main, ["get","PROJ-123", "--output", "key"])
        assert result.exit_code == 0
        assert result.output.strip() == "PROJ-123"
        # Should not be JSON
        assert "{" not in result.output

    @responses.activate
    def test_issue_get_output_status(self, runner, mock_env):
        """Should output status field."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={
                "key": "PROJ-123",
                "fields": {"status": {"name": "In Progress"}},
            },
            status=200,
        )

        result = runner.invoke(main, ["get","PROJ-123", "--output", "status"])
        assert result.exit_code == 0
        assert result.output.strip() == "In Progress"


class TestCLIIssueGetWithComments:
    """Tests for 'jira get --comments' flag."""

    @responses.activate
    def test_get_with_comments_flag(self, runner, mock_env):
        """Should include comments when --comments is used."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={
                "key": "PROJ-123",
                "fields": {"summary": "Test issue", "status": {"name": "Open"}},
            },
            status=200,
        )
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/comment",
            json={
                "comments": [
                    {"id": "1", "body": "First comment", "author": {"displayName": "User"}, "created": "2024-01-15T10:00:00.000+0000"},
                ],
                "total": 1,
            },
            status=200,
        )

        # --comments takes a count (--comments 5), not a bare flag; invoking it
        # as one exits INVALID_INPUT with "Option '--comments' requires an
        # argument". `jira describe` advertised the boolean form and was wrong.
        result = runner.invoke(main, ["--envelope", "get", "PROJ-123", "--comments", "5"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert data["data"]["key"] == "PROJ-123"
        assert data["data"]["total_comments"] == 1
        assert data["data"]["comments"][0]["body"] == "First comment"

    @responses.activate
    def test_get_without_comments(self, runner, mock_env):
        """Should not include comments by default."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"key": "PROJ-123", "fields": {"summary": "Test"}},
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "get", "PROJ-123"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert "comments" not in data["data"]


class TestCLIPrettyTrailing:
    """Tests for --pretty in trailing position."""

    @responses.activate
    def test_pretty_after_command(self, runner, mock_env):
        """Should work when --pretty comes after the command."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"key": "PROJ-123", "fields": {}},
            status=200,
        )

        result = runner.invoke(main, ["get", "PROJ-123", "--pretty"])
        assert result.exit_code == 0
        assert "\n" in result.output
        assert "  " in result.output


class TestCLIIssueComments:
    """Tests for 'jira comments' command."""

    @responses.activate
    def test_comments_default_limit(self, runner, mock_env):
        """Should use default limit of 10."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/comment",
            json={"comments": [], "total": 0},
            status=200,
        )

        result = runner.invoke(main, ["comments","PROJ-123"])

        assert result.exit_code == 0
        # Check that limit was 10 (default)
        url = responses.calls[0].request.url
        assert "maxResults=10" in url

    @responses.activate
    def test_comments_custom_limit(self, runner, mock_env):
        """Should respect --limit option."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/comment",
            json={"comments": [], "total": 0},
            status=200,
        )

        result = runner.invoke(main, ["comments","PROJ-123", "--limit", "10"])

        assert result.exit_code == 0
        url = responses.calls[0].request.url
        assert "maxResults=10" in url

    @responses.activate
    def test_comments_with_pagination_info(self, runner, mock_env):
        """Should include pagination metadata."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/comment",
            json={
                "comments": [
                    {
                        "id": "1",
                        "body": "Test",
                        "author": {"displayName": "User"},
                        "created": "2024-01-15T10:00:00.000+0000",
                    }
                ],
                "total": 10,
            },
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "comments","PROJ-123"])

        data = json.loads(result.output)
        assert data["data"]["pagination"]["total"] == 10
        assert data["data"]["pagination"]["returned"] == 1


class TestCLIIssueSearch:
    """Tests for 'jira search' command."""

    @responses.activate
    def test_search_basic(self, runner, mock_env):
        """Should search with JQL."""
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/search",
            json={"issues": [], "total": 0},
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "search","project = PROJ"])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["data"]["jql"] == "project = PROJ"

    @responses.activate
    def test_search_fields_returns_only_those(self, runner, mock_env):
        """--fields leaves no nulls, description or API links behind."""
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/search",
            json={"total": 1, "issues": [{
                "key": "PROJ-1", "id": "7", "self": "https://x/7",
                "fields": {"summary": "s", "status": {"name": "Open"},
                           "assignee": None},
            }]},
            status=200,
        )

        result = runner.invoke(main, [
            "--envelope", "search", "project = PROJ",
            "--fields", "summary,status,assignee",
        ])

        assert json.loads(result.output)["data"]["issues"] == [{
            "key": "PROJ-1", "summary": "s", "status": "Open", "assignee": None,
        }]


class TestCLIIssueComment:
    """Tests for 'jira comment' command."""

    @responses.activate
    def test_add_comment(self, runner, mock_env):
        """Should add comment to issue."""
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/comment",
            json={
                "id": "12345",
                "body": "Test comment",
                "author": {"displayName": "User"},
                "created": "2024-01-15T10:00:00.000+0000",
            },
            status=201,
        )

        result = runner.invoke(main, ["--envelope", "comment","PROJ-123", "Test comment"])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["data"]["issue_key"] == "PROJ-123"
        assert data["data"]["comment"]["body"] == "Test comment"

    @responses.activate
    def test_add_comment_with_visibility(self, runner, mock_env):
        """Should add comment with visibility restriction."""
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/comment",
            json={
                "id": "12345",
                "body": "Internal note",
                "author": {"displayName": "User"},
                "created": "2024-01-15T10:00:00.000+0000",
                "visibility": {"type": "role", "value": "Developers"},
            },
            status=201,
        )

        result = runner.invoke(
            main, ["--envelope", "comment", "PROJ-123", "Internal note", "--visibility", "role:Developers"]
        )

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["data"]["comment"]["visibility"]["type"] == "role"
        assert data["data"]["comment"]["visibility"]["value"] == "Developers"

        # Verify the request body included visibility
        request_body = json.loads(responses.calls[0].request.body)
        assert request_body["visibility"] == {"type": "role", "value": "Developers"}

    def test_add_comment_with_invalid_visibility(self, runner, mock_env):
        """Should fail with invalid visibility format."""
        result = runner.invoke(
            main, ["comment", "PROJ-123", "text", "--visibility", "invalid"]
        )

        assert result.exit_code != 0

    @responses.activate
    def test_add_comment_without_visibility(self, runner, mock_env):
        """Should not send visibility when option not provided."""
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/comment",
            json={
                "id": "12345",
                "body": "Public comment",
                "author": {"displayName": "User"},
                "created": "2024-01-15T10:00:00.000+0000",
            },
            status=201,
        )

        result = runner.invoke(main, ["comment", "PROJ-123", "Public comment"])

        assert result.exit_code == 0
        request_body = json.loads(responses.calls[0].request.body)
        assert "visibility" not in request_body


class TestCLIProjectRoles:
    """Tests for 'jira roles' command."""

    @responses.activate
    def test_list_roles(self, runner, mock_env):
        """Should list project roles."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/project/PROJ/role",
            json={
                "Administrators": "https://jira.example.com/rest/api/2/project/PROJ/role/10001",
                "Developers": "https://jira.example.com/rest/api/2/project/PROJ/role/10002",
                "Users": "https://jira.example.com/rest/api/2/project/PROJ/role/10003",
            },
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "roles", "PROJ"])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert data["data"]["project_key"] == "PROJ"
        assert data["data"]["total"] == 3
        assert "Administrators" in data["data"]["roles"]
        assert "Developers" in data["data"]["roles"]
        assert "Users" in data["data"]["roles"]
        # Should be sorted
        assert data["data"]["roles"] == sorted(data["data"]["roles"])


class TestCLIIssueTransitions:
    """Tests for 'jira transitions' command."""

    @responses.activate
    def test_list_transitions(self, runner, mock_env):
        """Should list available transitions."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/transitions",
            json={
                "transitions": [
                    {"id": "11", "name": "Start", "to": {"name": "In Progress"}},
                ],
            },
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "transitions","PROJ-123"])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert len(data["data"]["transitions"]) == 1
        assert data["data"]["transitions"][0]["name"] == "Start"


class TestCLIConfigTest:
    """Tests for 'jira config test' command."""

    @responses.activate
    def test_config_test_success(self, runner, mock_env):
        """Should test connectivity."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/serverInfo",
            json={
                "serverTitle": "Test JIRA",
                "version": "8.0.0",
                "baseUrl": "https://jira.example.com",
            },
            status=200,
        )

        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/myself",
            json={"name": "jdoe", "displayName": "J. Doe"},
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "config", "test"])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["data"]["connected"] is True
        assert data["data"]["version"] == "8.0.0"
        assert data["data"]["authenticated"] is True
        assert data["data"]["user"] == "jdoe"

    SERVER_INFO = {"serverTitle": "Test JIRA", "version": "8.0.0",
                   "baseUrl": "https://jira.example.com"}

    @responses.activate
    def test_config_test_rejected_token(self, runner, mock_env):
        """serverInfo is served anonymously, so it does not prove a token."""
        responses.add(responses.GET,
                      "https://jira.example.com/rest/api/2/serverInfo",
                      json=self.SERVER_INFO, status=200)
        responses.add(responses.GET,
                      "https://jira.example.com/rest/api/2/myself",
                      body="<html><h1>401</h1></html>", status=401,
                      content_type="text/html")

        result = runner.invoke(main, ["--envelope", "config", "test"])

        assert result.exit_code == 2, result.output
        data = json.loads(result.output)
        assert data["ok"] is False
        assert "rejected the Jira token" in data["error"]["message"]

    @responses.activate
    def test_config_test_without_token(self, runner, monkeypatch, tmp_path):
        """No token is a valid read-only setup."""
        monkeypatch.setenv("JIRA_SERVER", "https://jira.example.com")
        monkeypatch.delenv("JIRA_TOKEN", raising=False)
        monkeypatch.delenv("JIRA_TOOL_CONFIG", raising=False)
        responses.add(responses.GET,
                      "https://jira.example.com/rest/api/2/serverInfo",
                      json=self.SERVER_INFO, status=200)

        result = runner.invoke(main, [
            "--envelope", "--config", str(tmp_path / "none.json"),
            "config", "test"])

        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["data"]["connected"] is True
        assert data["data"]["authenticated"] is False
        assert len(responses.calls) == 1

    PERMISSIONS = "https://jira.example.com/rest/api/2/mypermissions"

    def _config_test_project(self, runner, *, status=200, **kwargs):
        responses.add(responses.GET,
                      "https://jira.example.com/rest/api/2/serverInfo",
                      json=self.SERVER_INFO, status=200)
        responses.add(responses.GET,
                      "https://jira.example.com/rest/api/2/myself",
                      json={"name": "jdoe"}, status=200)
        responses.add(responses.GET, self.PERMISSIONS, status=status, **kwargs)
        return runner.invoke(main, [
            "--envelope", "config", "test", "--project", "LU"])

    @responses.activate
    @pytest.mark.parametrize("allowed", [True, False])
    def test_config_test_project(self, runner, mock_env, allowed):
        """A missing permission is reported, not an error."""
        result = self._config_test_project(runner, json={"permissions": {
            "CREATE_ISSUES": {"key": "CREATE_ISSUES",
                              "havePermission": allowed}}})

        assert result.exit_code == 0, result.output
        data = json.loads(result.output)["data"]
        assert data["project"] == "LU"
        assert data["can_create"] is allowed
        url = responses.calls[-1].request.url
        assert "projectKey=LU" in url
        assert "permissions=CREATE_ISSUES" in url

    @responses.activate
    def test_config_test_unknown_project(self, runner, mock_env):
        result = self._config_test_project(
            runner, status=404, body="<html>Not Found</html>",
            content_type="text/html")

        assert result.exit_code != 0
        error = json.loads(result.output)["error"]
        assert error["code"] == "PROJECT_NOT_FOUND"
        assert "LU" in error["message"]

    @responses.activate
    def test_config_test_project_without_token(self, runner, monkeypatch, tmp_path):
        """Without a token a write is refused, so nothing is asked."""
        monkeypatch.setenv("JIRA_SERVER", "https://jira.example.com")
        monkeypatch.delenv("JIRA_TOKEN", raising=False)
        monkeypatch.delenv("JIRA_TOOL_CONFIG", raising=False)
        responses.add(responses.GET,
                      "https://jira.example.com/rest/api/2/serverInfo",
                      json=self.SERVER_INFO, status=200)

        result = runner.invoke(main, [
            "--envelope", "--config", str(tmp_path / "none.json"),
            "config", "test", "--project", "LU"])

        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["data"]["can_create"] is False
        assert len(responses.calls) == 1

    @staticmethod
    def _permissions(**granted):
        """A mypermissions reply; a value of None is a deprecated entry."""
        entries = {}
        for key, have in granted.items():
            entries[key] = {
                "key": key, "havePermission": bool(have),
                "type": "GLOBAL" if key.startswith("G_") else "PROJECT"}
            if have is None:
                entries[key]["deprecatedKey"] = True
        return {"permissions": entries}

    def _permission_replies(self, replies):
        responses.add(responses.GET,
                      "https://jira.example.com/rest/api/2/serverInfo",
                      json=self.SERVER_INFO, status=200)
        responses.add(responses.GET,
                      "https://jira.example.com/rest/api/2/myself",
                      json={"name": "jdoe"}, status=200)
        for project, reply in replies.items():
            kwargs = {"json": reply} if isinstance(reply, dict) else {"status": reply}
            responses.add(
                responses.GET, self.PERMISSIONS,
                match=[responses.matchers.query_param_matcher(
                    {"projectKey": project}, strict_match=False)], **kwargs)

    def _permission_run(self, runner, *args):
        result = runner.invoke(
            main, ["--envelope", "config", "test", "--permissions", *args])
        assert result.exit_code == 0, result.output
        return json.loads(result.output)["data"]

    @responses.activate
    def test_permissions_one_project(self, runner, mock_env):
        self._permission_replies({"LU": self._permissions(
            CREATE_ISSUES=True, BROWSE=True, DELETE_ISSUES=False,
            G_BULK=True, G_ADMIN=False, OLD_NAME=None)})

        data = self._permission_run(runner, "--project", "LU")

        assert data["can_create"] is True
        assert data["permissions"] == {
            "global": {"granted": ["G_BULK"], "denied": ["G_ADMIN"]},
            "projects": [{"keys": ["LU"],
                          "granted": ["BROWSE", "CREATE_ISSUES"],
                          "denied": ["DELETE_ISSUES"]}],
        }
        # One mypermissions call answers both.
        assert len(responses.calls) == 3

    @responses.activate
    def test_permissions_all_projects_are_grouped(self, runner, mock_env):
        responses.add(responses.GET,
                      "https://jira.example.com/rest/api/2/project",
                      json=[{"key": "LU"}, {"key": "ATM"}, {"key": "EDU"}],
                      status=200)
        same = self._permissions(BROWSE=True, EDIT=False, G_BULK=True)
        self._permission_replies({
            "LU": same, "ATM": self._permissions(BROWSE=True, EDIT=True),
            "EDU": same})

        data = self._permission_run(runner)

        assert "can_create" not in data
        assert data["permissions"]["projects"] == [
            {"keys": ["EDU", "LU"], "granted": ["BROWSE"], "denied": ["EDIT"]},
            {"keys": ["ATM"], "granted": ["BROWSE", "EDIT"], "denied": []},
        ]
        assert data["permissions"]["global"]["granted"] == ["G_BULK"]

    @responses.activate
    def test_permissions_one_unreadable_project_is_reported(self, runner, mock_env):
        responses.add(responses.GET,
                      "https://jira.example.com/rest/api/2/project",
                      json=[{"key": "LU"}, {"key": "GONE"}], status=200)
        self._permission_replies(
            {"LU": self._permissions(BROWSE=True), "GONE": 404})

        data = self._permission_run(runner)

        assert [g["keys"] for g in data["permissions"]["projects"]] == [["LU"]]
        assert list(data["permissions"]["errors"]) == ["GONE"]

    @responses.activate
    def test_permissions_without_token(self, runner, monkeypatch, tmp_path):
        monkeypatch.setenv("JIRA_SERVER", "https://jira.example.com")
        monkeypatch.delenv("JIRA_TOKEN", raising=False)
        monkeypatch.delenv("JIRA_TOOL_CONFIG", raising=False)
        responses.add(responses.GET,
                      "https://jira.example.com/rest/api/2/serverInfo",
                      json=self.SERVER_INFO, status=200)

        result = runner.invoke(main, [
            "--envelope", "--config", str(tmp_path / "none.json"),
            "config", "test", "--permissions"])

        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["data"]["permissions"] is None
        assert len(responses.calls) == 1

    @responses.activate
    def test_permissions_cloud_names_every_permission(
        self, runner, monkeypatch, tmp_path
    ):
        """Cloud refuses mypermissions without a list of permissions."""
        (tmp_path / "c.json").write_text(json.dumps({
            "server": "https://myorg.atlassian.net", "cloud_id": "site",
            "auth": {"type": "basic", "email": "u@example.com", "token": "t"}}))
        for var in ("JIRA_SERVER", "JIRA_TOKEN", "JIRA_TOOL_CONFIG",
                    "JIRA_CLOUD_ID", "JIRA_CLOUD_EMAIL", "JIRA_CLOUD_PROJECTS"):
            monkeypatch.delenv(var, raising=False)
        base = "https://myorg.atlassian.net/rest/api/3/"
        responses.add(responses.GET, base + "serverInfo", json=self.SERVER_INFO)
        responses.add(responses.GET, base + "myself", json={"displayName": "U"})
        responses.add(responses.GET, base + "project/search",
                      json={"values": [{"key": "EX"}, {"key": "DDN"}],
                            "isLast": True})
        responses.add(responses.GET, base + "permissions",
                      json={"permissions": {"BROWSE": {}, "EDIT": {}}})
        responses.add(responses.GET, base + "mypermissions",
                      json=self._permissions(BROWSE=True, EDIT=False))

        result = runner.invoke(main, [
            "--envelope", "--config", str(tmp_path / "c.json"),
            "config", "test", "--permissions"])

        assert result.exit_code == 0, result.output
        groups = json.loads(result.output)["data"]["permissions"]["projects"]
        assert groups == [{"keys": ["DDN", "EX"], "granted": ["BROWSE"],
                           "denied": ["EDIT"]}]
        urls = [c.request.url for c in responses.calls]
        assert sum("/permissions" in u and "mypermissions" not in u
                   for u in urls) == 1
        assert all("permissions=BROWSE%2CEDIT" in u
                   for u in urls if "mypermissions" in u)

    @responses.activate
    def test_config_test_scope_without_profile(self, runner, monkeypatch, tmp_path):
        """A scoped Cloud token may work without the scope to read myself."""
        (tmp_path / "c.json").write_text(json.dumps({
            "server": "https://myorg.atlassian.net", "cloud_id": "site",
            "auth": {"type": "basic", "email": "u@example.com", "token": "t"}}))
        for var in ("JIRA_SERVER", "JIRA_TOKEN", "JIRA_TOOL_CONFIG",
                    "JIRA_CLOUD_ID", "JIRA_CLOUD_EMAIL"):
            monkeypatch.delenv(var, raising=False)
        base = "https://myorg.atlassian.net/rest/api/3/"
        responses.add(responses.GET, base + "serverInfo",
                      json=self.SERVER_INFO, status=200)
        responses.add(
            responses.GET, base + "myself", status=401,
            json={"code": 401, "message": "Unauthorized; scope does not match"})

        result = runner.invoke(main, [
            "--envelope", "--config", str(tmp_path / "c.json"),
            "config", "test"])

        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["data"]["authenticated"] is None

    def test_config_missing(self, runner, monkeypatch):
        """Should error when config missing."""
        monkeypatch.delenv("JIRA_SERVER", raising=False)
        monkeypatch.delenv("JIRA_TOKEN", raising=False)

        result = runner.invoke(main, ["--envelope", "--config", "/nonexistent/path.json", "config", "test"])

        assert result.exit_code == 1  # GENERAL_ERROR
        data = json.loads(result.output)
        assert data["ok"] is False
        assert "CONFIG_ERROR" in data["error"]["code"]


class TestCLIConfigShow:
    """Tests for 'jira config show' command."""

    def test_config_show_redacts_token(self, runner, mock_env):
        """Should redact token in output."""
        result = runner.invoke(main, ["--envelope", "config", "show"])

        assert result.exit_code == 0
        data = json.loads(result.output)
        # Token should be redacted - full token never shown
        assert "test-token" not in data["data"]["token"]
        # Short tokens show as ***, longer tokens show partial with ...
        assert "..." in data["data"]["token"] or "***" in data["data"]["token"]

    def test_reports_the_default_file(self, runner, mock_env, monkeypatch):
        from jira_tool.config import DEFAULT_CONFIG_PATH

        monkeypatch.delenv("JIRA_TOOL_CONFIG", raising=False)

        result = runner.invoke(main, ["config", "show"])

        assert result.exit_code == 0
        assert json.loads(result.output)["config_path"] == str(DEFAULT_CONFIG_PATH)

    def test_reports_the_file_given_with_config(self, runner, mock_env, tmp_path):
        config_file = tmp_path / "alt.json"
        config_file.write_text(json.dumps({"server": "https://alt.example.com"}))

        result = runner.invoke(main, ["--config", str(config_file), "config", "show"])

        assert result.exit_code == 0
        assert json.loads(result.output)["config_path"] == str(config_file)

    def test_reports_the_file_jira_tool_config_names(
        self, runner, mock_env, monkeypatch, tmp_path
    ):
        config_file = tmp_path / "pointer.json"
        config_file.write_text(json.dumps({"server": "https://alt.example.com"}))
        monkeypatch.setenv("JIRA_TOOL_CONFIG", str(config_file))

        result = runner.invoke(main, ["config", "show"])

        assert result.exit_code == 0
        assert json.loads(result.output)["config_path"] == str(config_file)


class TestCLIIssueAttachments:
    """Tests for 'jira attachments' command."""

    @responses.activate
    def test_attachments_list(self, runner, mock_env):
        """Should list attachments."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={
                "key": "PROJ-123",
                "fields": {
                    "attachment": [
                        {
                            "id": "12345",
                            "filename": "test.txt",
                            "size": 1024,
                            "mimeType": "text/plain",
                            "author": {"displayName": "User"},
                            "created": "2024-01-15T10:00:00.000+0000",
                            "content": "https://jira.example.com/secure/attachment/12345/test.txt",
                        }
                    ]
                },
            },
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "attachments","PROJ-123"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert data["data"]["total"] == 1
        assert data["data"]["attachments"][0]["filename"] == "test.txt"


class TestCLIIssueLinks:
    """Tests for 'jira links' command."""

    @responses.activate
    def test_links_list(self, runner, mock_env):
        """Should list issue links."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={
                "key": "PROJ-123",
                "fields": {
                    "issuelinks": [
                        {
                            "type": {
                                "name": "Blocks",
                                "inward": "is blocked by",
                                "outward": "blocks",
                            },
                            "outwardIssue": {
                                "key": "PROJ-456",
                                "fields": {
                                    "summary": "Blocked issue",
                                    "status": {"name": "Open"},
                                },
                            },
                        },
                        {
                            "type": {
                                "name": "Relates",
                                "inward": "relates to",
                                "outward": "relates to",
                            },
                            "inwardIssue": {
                                "key": "PROJ-789",
                                "fields": {
                                    "summary": "Related issue",
                                    "status": {"name": "Closed"},
                                },
                            },
                        },
                    ]
                },
            },
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "links","PROJ-123"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert data["data"]["total"] == 2
        assert data["data"]["links"][0]["relationship"] == "blocks"
        assert data["data"]["links"][0]["issue_key"] == "PROJ-456"
        assert data["data"]["links"][1]["relationship"] == "relates to"
        assert data["data"]["links"][1]["issue_key"] == "PROJ-789"


class TestCLIIssueWorklogs:
    """Tests for 'jira worklogs' command."""

    @responses.activate
    def test_worklogs_list(self, runner, mock_env):
        """Should list worklogs."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/worklog",
            json={
                "worklogs": [
                    {
                        "id": "10001",
                        "author": {"displayName": "John Doe"},
                        "timeSpent": "2h",
                        "timeSpentSeconds": 7200,
                        "comment": "Working on feature",
                        "started": "2024-01-15T10:00:00.000+0000",
                        "created": "2024-01-15T12:00:00.000+0000",
                        "updated": "2024-01-15T12:00:00.000+0000",
                    }
                ],
                "total": 1,
            },
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "worklogs","PROJ-123"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert data["data"]["total"] == 1
        assert data["data"]["worklogs"][0]["time_spent"] == "2h"
        assert data["data"]["worklogs"][0]["author"] == "John Doe"


class TestCLIIssueWorklogAdd:
    """Tests for 'jira worklog' command."""

    @responses.activate
    def test_worklog_add(self, runner, mock_env):
        """Should add worklog."""
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/worklog",
            json={
                "id": "10002",
                "timeSpent": "1h 30m",
                "timeSpentSeconds": 5400,
                "comment": "Code review",
                "started": "2024-01-15T14:00:00.000+0000",
            },
            status=201,
        )

        result = runner.invoke(main, ["--envelope", "worklog","PROJ-123", "1h 30m", "--comment", "Code review"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert data["data"]["worklog"]["time_spent"] == "1h 30m"


class TestCLIAttachmentGet:
    """Tests for 'jira attachment get' command."""

    @responses.activate
    def test_attachment_get(self, runner, mock_env):
        """Should get attachment metadata."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/attachment/12345",
            json={
                "id": "12345",
                "filename": "test.txt",
                "size": 1024,
                "mimeType": "text/plain",
                "author": {"displayName": "User"},
                "created": "2024-01-15T10:00:00.000+0000",
                "content": "https://jira.example.com/secure/attachment/12345/test.txt",
            },
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "attachment", "get", "12345"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert data["data"]["filename"] == "test.txt"
        assert data["data"]["size_human"] == "1.0 KB"


class TestCLIAttachmentContent:
    """Tests for 'jira attachment content' command."""

    @responses.activate
    def test_attachment_content_text(self, runner, mock_env):
        """Should get text attachment content."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/attachment/12345",
            json={
                "id": "12345",
                "filename": "test.txt",
                "size": 13,
                "mimeType": "text/plain",
                "content": "https://jira.example.com/secure/attachment/12345/test.txt",
            },
            status=200,
        )
        responses.add(
            responses.GET,
            "https://jira.example.com/secure/attachment/12345/test.txt",
            body=b"Hello, World!",
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "attachment", "content", "12345"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert data["data"]["content"] == "Hello, World!"
        assert data["data"]["is_text"] is True

    @responses.activate
    def test_attachment_content_too_large(self, runner, mock_env):
        """Should error for large attachments."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/attachment/12345",
            json={
                "id": "12345",
                "filename": "large.bin",
                "size": 10 * 1024 * 1024,  # 10MB
                "content": "https://jira.example.com/secure/attachment/12345/large.bin",
            },
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "attachment", "content", "12345"])
        assert result.exit_code == 4  # INVALID_INPUT
        data = json.loads(result.output)
        assert data["ok"] is False
        assert "too large" in data["error"]["message"]


class TestNormalizeAttachment:
    """Tests for attachment normalization."""

    def test_normalize_attachment(self):
        """Should normalize attachment fields."""
        from jira_tool.cli import _normalize_attachment

        raw = {
            "id": "12345",
            "filename": "test.txt",
            "size": 1536,  # 1.5 KB
            "mimeType": "text/plain",
            "author": {"displayName": "Test User"},
            "created": "2024-01-15T10:00:00.000+0000",
            "content": "https://jira.example.com/secure/attachment/12345/test.txt",
        }

        result = _normalize_attachment(raw)

        assert result["id"] == "12345"
        assert result["filename"] == "test.txt"
        assert result["size"] == 1536
        assert result["size_human"] == "1.5 KB"
        assert result["mime_type"] == "text/plain"
        assert result["author"] == "Test User"

    def test_normalize_attachment_large_size(self):
        """Should format large sizes in MB."""
        from jira_tool.cli import _normalize_attachment

        raw = {
            "id": "1",
            "filename": "large.bin",
            "size": 5 * 1024 * 1024,  # 5MB
            "mimeType": "application/octet-stream",
            "content": "https://example.com/file",
        }

        result = _normalize_attachment(raw)
        assert result["size_human"] == "5.0 MB"

    def test_normalize_attachment_bytes_size(self):
        """Should format small sizes in bytes."""
        from jira_tool.cli import _normalize_attachment

        raw = {
            "id": "1",
            "filename": "tiny.txt",
            "size": 500,
            "mimeType": "text/plain",
            "content": "https://example.com/file",
        }

        result = _normalize_attachment(raw)
        assert result["size_human"] == "500 B"


class TestCLIIssueTransition:
    """Tests for 'jira transition' command."""

    @responses.activate
    def test_transition_success(self, runner, mock_env):
        """Should transition issue."""
        # Mock get issue before
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"key": "PROJ-123", "fields": {"status": {"name": "Open"}}},
            status=200,
        )
        # Mock transition
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/transitions",
            status=204,
        )
        # Mock get issue after
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"key": "PROJ-123", "fields": {"status": {"name": "In Progress"}}},
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "transition","PROJ-123", "11"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert data["data"]["status_before"] == "Open"
        assert data["data"]["status_after"] == "In Progress"

    @responses.activate
    def test_transition_with_comment(self, runner, mock_env):
        """Should transition with comment."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"key": "PROJ-123", "fields": {"status": {"name": "Open"}}},
            status=200,
        )
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/transitions",
            status=204,
        )
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"key": "PROJ-123", "fields": {"status": {"name": "Done"}}},
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "transition","PROJ-123", "21", "--comment", "Closing"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["data"]["comment_added"] is True

    @responses.activate
    def test_transition_by_name(self, runner, mock_env):
        """Should resolve transition name to ID (case-insensitive)."""
        # Mock get transitions
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/transitions",
            json={"transitions": [
                {"id": "11", "name": "Start Progress", "to": {"name": "In Progress"}},
                {"id": "21", "name": "Done", "to": {"name": "Done"}},
            ]},
            status=200,
        )
        # Mock get issue before
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"key": "PROJ-123", "fields": {"status": {"name": "Open"}}},
            status=200,
        )
        # Mock transition
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/transitions",
            status=204,
        )
        # Mock get issue after
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"key": "PROJ-123", "fields": {"status": {"name": "In Progress"}}},
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "transition", "PROJ-123", "start progress"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert data["data"]["status_after"] == "In Progress"

    @responses.activate
    def test_transition_by_target_status_name(self, runner, mock_env):
        """Should match target status name when transition name doesn't match."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/transitions",
            json={"transitions": [
                {"id": "11", "name": "Start Progress", "to": {"name": "In Progress"}},
            ]},
            status=200,
        )
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"key": "PROJ-123", "fields": {"status": {"name": "Open"}}},
            status=200,
        )
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/transitions",
            status=204,
        )
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"key": "PROJ-123", "fields": {"status": {"name": "In Progress"}}},
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "transition", "PROJ-123", "In Progress"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True

    @responses.activate
    def test_transition_bad_name(self, runner, mock_env):
        """Should error with helpful message for unknown transition name."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/transitions",
            json={"transitions": [
                {"id": "11", "name": "Start Progress", "to": {"name": "In Progress"}},
            ]},
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "transition", "PROJ-123", "Bogus"])
        assert result.exit_code != 0
        data = json.loads(result.output)
        assert data["ok"] is False
        assert "Bogus" in data["error"]["message"]


class TestCLIIssueCreate:
    """Tests for 'jira create' command."""

    @responses.activate
    def test_create_issue(self, runner, mock_env):
        """Should create issue."""
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue",
            json={"id": "10001", "key": "PROJ-124", "self": "https://jira.example.com/rest/api/2/issue/10001"},
            status=201,
        )

        result = runner.invoke(
            main, ["--envelope", "create","--project", "PROJ", "--type", "Bug", "--summary", "Test bug"]
        )
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert data["data"]["key"] == "PROJ-124"

    @responses.activate
    def test_create_issue_with_description(self, runner, mock_env):
        """Should create issue with description."""
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue",
            json={"id": "10001", "key": "PROJ-125", "self": "https://jira.example.com/rest/api/2/issue/10001"},
            status=201,
        )

        result = runner.invoke(
            main,
            [
                "--envelope",
                "create",
                "--project",
                "PROJ",
                "--type",
                "Task",
                "--summary",
                "New task",
                "--description",
                "Task details",
            ],
        )
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["data"]["key"] == "PROJ-125"


class TestCLIIssueUpdate:
    """Tests for 'jira update' command."""

    @responses.activate
    def test_update_issue_summary(self, runner, mock_env):
        """Should update issue summary."""
        # Mock the GET before update
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={
                "key": "PROJ-123",
                "fields": {"summary": "Old summary", "status": {"name": "Open"}},
            },
            status=200,
        )
        # Mock the PUT update
        responses.add(
            responses.PUT,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            status=204,
        )
        # Mock the GET after update
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={
                "key": "PROJ-123",
                "fields": {"summary": "New summary", "status": {"name": "Open"}},
            },
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "update","PROJ-123", "--summary", "New summary"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert data["data"]["issue_key"] == "PROJ-123"
        assert "summary" in data["data"]["updated_fields"]

    @responses.activate
    def test_update_issue_assignee(self, runner, mock_env):
        """Should update issue assignee."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/user",
            json={"name": "jdoe", "displayName": "John Doe", "active": True},
            status=200,
        )
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"key": "PROJ-123", "fields": {"assignee": None}},
            status=200,
        )
        responses.add(
            responses.PUT,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            status=204,
        )
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"key": "PROJ-123", "fields": {"assignee": {"displayName": "John Doe"}}},
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "update","PROJ-123", "--assignee", "jdoe"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert "assignee" in data["data"]["updated_fields"]
        assert data["data"]["assignee"] == "John Doe"

    def test_update_no_fields_error(self, runner, mock_env):
        """Should error when no fields specified."""
        result = runner.invoke(main, ["--envelope", "update","PROJ-123"])
        assert result.exit_code == 4  # INVALID_INPUT
        data = json.loads(result.output)
        assert data["ok"] is False
        assert "No fields specified" in data["error"]["message"]

    @responses.activate
    def test_update_issue_labels_additive(self, runner, mock_env):
        """--labels should add labels (not replace) by default."""
        # GET for current state
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"key": "PROJ-123", "fields": {"labels": ["old"]}},
            status=200,
        )
        # PUT for add_labels (update API with "add" ops)
        responses.add(
            responses.PUT,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            status=204,
        )
        # GET for updated state
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"key": "PROJ-123", "fields": {"labels": ["old", "new", "labels"]}},
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "update", "PROJ-123", "--labels", "new,labels"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert "labels" in data["data"]["updated_fields"]
        assert data["data"]["labels"] == ["old", "new", "labels"]

    @responses.activate
    def test_update_issue_replace_labels(self, runner, mock_env):
        """--replace-labels should replace all existing labels."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"key": "PROJ-123", "fields": {"labels": ["old"]}},
            status=200,
        )
        responses.add(
            responses.PUT,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            status=204,
        )
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"key": "PROJ-123", "fields": {"labels": ["new", "labels"]}},
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "update", "PROJ-123", "--replace-labels", "new,labels"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert "labels" in data["data"]["updated_fields"]
        assert data["data"]["labels"] == ["new", "labels"]


class TestCLIConfigSample:
    """Tests for 'jira config sample' command."""

    def test_config_sample(self, runner):
        """Should output sample config."""
        result = runner.invoke(main, ["--envelope", "config", "sample"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert "sample_config" in data["data"]
        assert "default_path" in data["data"]


class TestCLICommentsAllFlag:
    """Tests for 'jira issue comments --all' flag."""

    @responses.activate
    def test_comments_all_flag(self, runner, mock_env):
        """Should fetch all comments with --all flag."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/comment",
            json={
                "comments": [{"id": "1", "body": "Comment", "author": {"displayName": "User"}}],
                "total": 1,
            },
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "comments","PROJ-123", "--all"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        # --all paginates until the issue is exhausted, so no limit is applied.
        # This used to assert limit == 1000, a cap get_all_comments never had,
        # while the code echoed the unused --limit default of 10 instead.
        pagination = data["data"]["pagination"]
        assert pagination["limit"] is None
        assert pagination["fetched_all"] is True
        assert pagination["offset"] == 0
        assert pagination["returned"] == 1
        assert pagination["total"] == 1


class TestCLIConfigError:
    """Tests for ConfigError handling in CLI commands."""

    def test_missing_config_error(self, runner, monkeypatch):
        """Should return proper error for missing config."""
        # Ensure no environment variables or config file
        monkeypatch.delenv("JIRA_SERVER", raising=False)
        monkeypatch.delenv("JIRA_TOKEN", raising=False)
        result = runner.invoke(main, ["--envelope", "--config", "/nonexistent/no-such-file.json", "get", "PROJ-123"])
        assert result.exit_code == 1  # GENERAL_ERROR (ConfigError)
        data = json.loads(result.output)
        assert data["ok"] is False
        assert "CONFIG_ERROR" in data["error"]["code"]


class TestCLIAttachmentContentBinary:
    """Tests for binary attachment content handling."""

    @responses.activate
    def test_attachment_content_binary(self, runner, mock_env):
        """Should handle binary content gracefully."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/attachment/12345",
            json={
                "id": "12345",
                "filename": "image.png",
                "size": 10,
                "mimeType": "image/png",
                "content": "https://jira.example.com/secure/attachment/12345/image.png",
            },
            status=200,
        )
        responses.add(
            responses.GET,
            "https://jira.example.com/secure/attachment/12345/image.png",
            body=b"\x89PNG\r\n\x1a\n\x00\x00",  # Invalid UTF-8
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "attachment", "content", "12345"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert data["data"]["is_text"] is False
        assert data["data"]["content"] is None
        assert "Binary content" in data["data"]["note"]


class TestCLIIssueWatchers:
    """Tests for 'jira watchers' command."""

    @responses.activate
    def test_watchers_list(self, runner, mock_env):
        """Should list watchers."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/watchers",
            json={
                "watchCount": 2,
                "isWatching": True,
                "watchers": [
                    {
                        "name": "jdoe",
                        "displayName": "John Doe",
                        "emailAddress": "john@example.com",
                        "active": True,
                    },
                    {
                        "name": "jsmith",
                        "displayName": "Jane Smith",
                        "emailAddress": "jane@example.com",
                        "active": True,
                    },
                ],
            },
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "watchers","PROJ-123"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert data["data"]["count"] == 2
        assert data["data"]["is_watching"] is True
        assert len(data["data"]["watchers"]) == 2
        assert data["data"]["watchers"][0]["name"] == "jdoe"
        assert data["data"]["watchers"][0]["display_name"] == "John Doe"


class TestCLIIssueWatch:
    """Tests for 'jira watch' command."""

    @responses.activate
    def test_watch_with_user(self, runner, mock_env):
        """Should add specified user as watcher."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/user",
            json={"name": "jdoe", "displayName": "John Doe", "active": True},
            status=200,
        )
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/watchers",
            status=204,
        )

        result = runner.invoke(main, ["--envelope", "watch","PROJ-123", "--user", "jdoe"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert data["data"]["issue_key"] == "PROJ-123"
        assert data["data"]["user"] == "jdoe"
        assert data["data"]["action"] == "added"
        assert data["data"]["display_name"] == "John Doe"

    @responses.activate
    def test_watch_unknown_user_is_not_found(self, runner, mock_env):
        """An unknown username fails before the add, as USER_NOT_FOUND."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/user",
            body="<html>Not Found</html>",
            status=404,
        )
        result = runner.invoke(main, ["--envelope", "watch", "PROJ-123", "--user", "nobody"])
        assert result.exit_code == 3
        data = json.loads(result.output)
        assert data["error"]["code"] == "USER_NOT_FOUND"
        assert "nobody" in data["error"]["message"]
        assert len(responses.calls) == 1

    @responses.activate
    def test_watch_deactivated_user_is_refused(self, runner, mock_env):
        """A deactivated account draws a proxy 401 from the add; say what it is."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/user",
            json={"name": "pfarrell", "displayName": "Patrick Farrell", "active": False},
            status=200,
        )
        result = runner.invoke(main, ["--envelope", "watch", "PROJ-123", "--user", "Pfarrell"])
        assert result.exit_code == 4
        data = json.loads(result.output)
        assert data["error"]["code"] == "USER_INACTIVE"
        assert "Patrick Farrell" in data["error"]["message"]
        assert len(responses.calls) == 1

    @responses.activate
    def test_watch_current_user(self, runner, mock_env):
        """Should add current user as watcher when no --user specified."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/myself",
            json={"name": "currentuser", "displayName": "Current User"},
            status=200,
        )
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/watchers",
            status=204,
        )

        result = runner.invoke(main, ["--envelope", "watch","PROJ-123"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert data["data"]["user"] == "currentuser"


class TestCLIIssueUnwatch:
    """Tests for 'jira unwatch' command."""

    @responses.activate
    def test_unwatch_with_user(self, runner, mock_env):
        """Should remove specified user as watcher."""
        responses.add(
            responses.DELETE,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/watchers",
            status=204,
        )

        result = runner.invoke(main, ["--envelope", "unwatch","PROJ-123", "--user", "jdoe"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert data["data"]["issue_key"] == "PROJ-123"
        assert data["data"]["user"] == "jdoe"
        assert data["data"]["action"] == "removed"

    @responses.activate
    def test_unwatch_current_user(self, runner, mock_env):
        """Should remove current user as watcher when no --user specified."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/myself",
            json={"name": "currentuser", "displayName": "Current User"},
            status=200,
        )
        responses.add(
            responses.DELETE,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/watchers",
            status=204,
        )

        result = runner.invoke(main, ["--envelope", "unwatch","PROJ-123"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert data["data"]["user"] == "currentuser"


class TestCLIEditCommentVisibility:
    """Tests for 'jira edit-comment' with --visibility."""

    @responses.activate
    def test_edit_comment_with_visibility(self, runner, mock_env):
        """Should edit comment with visibility restriction."""
        responses.add(
            responses.PUT,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/comment/456",
            json={
                "id": "456",
                "body": "Updated text",
                "author": {"displayName": "User"},
                "updated": "2024-01-15T12:00:00.000+0000",
                "visibility": {"type": "role", "value": "Developers"},
            },
            status=200,
        )

        result = runner.invoke(
            main, ["--envelope", "edit-comment", "PROJ-123", "456", "Updated text", "--visibility", "role:Developers"]
        )

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["data"]["comment"]["visibility"]["type"] == "role"
        assert data["data"]["comment"]["visibility"]["value"] == "Developers"

        request_body = json.loads(responses.calls[0].request.body)
        assert request_body["visibility"] == {"type": "role", "value": "Developers"}

    @responses.activate
    def test_edit_comment_without_visibility(self, runner, mock_env):
        """Should not send visibility when option not provided."""
        responses.add(
            responses.PUT,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/comment/456",
            json={
                "id": "456",
                "body": "Updated text",
                "author": {"displayName": "User"},
                "updated": "2024-01-15T12:00:00.000+0000",
            },
            status=200,
        )

        result = runner.invoke(main, ["edit-comment", "PROJ-123", "456", "Updated text"])

        assert result.exit_code == 0
        request_body = json.loads(responses.calls[0].request.body)
        assert "visibility" not in request_body


class TestCLIAttachmentDelete:
    """Tests for 'jira attachment delete' command."""

    @responses.activate
    def test_delete_attachment(self, runner, mock_env):
        """Should delete attachment."""
        responses.add(
            responses.DELETE,
            "https://jira.example.com/rest/api/2/attachment/12345",
            status=204,
        )

        result = runner.invoke(main, ["--envelope", "attachment", "delete", "12345"])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert data["data"]["attachment_id"] == "12345"
        assert data["data"]["deleted"] is True

    @responses.activate
    def test_delete_attachment_not_found(self, runner, mock_env):
        """Should return error for non-existent attachment."""
        responses.add(
            responses.DELETE,
            "https://jira.example.com/rest/api/2/attachment/99999",
            json={"errorMessages": ["Attachment not found"]},
            status=404,
        )

        result = runner.invoke(main, ["attachment", "delete", "99999"])

        assert result.exit_code != 0


class TestCLIUserSearch:
    """Tests for 'jira users' command."""

    @responses.activate
    def test_search_users(self, runner, mock_env):
        """Should search and return users."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/user/search",
            json=[
                {"name": "jdoe", "displayName": "John Doe", "emailAddress": "jdoe@example.com", "active": True},
                {"name": "jsmith", "displayName": "Jane Smith", "emailAddress": "jsmith@example.com", "active": True},
            ],
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "users", "j"])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert data["data"]["query"] == "j"
        assert data["data"]["total"] == 2
        assert data["data"]["users"][0]["name"] == "jdoe"
        assert data["data"]["users"][0]["display_name"] == "John Doe"
        assert data["data"]["users"][0]["email"] == "jdoe@example.com"

    @responses.activate
    def test_search_users_with_limit(self, runner, mock_env):
        """Should respect --limit option."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/user/search",
            json=[],
            status=200,
        )
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/user",
            body="<html>Not Found</html>",
            status=404,
        )

        result = runner.invoke(main, ["users", "test", "--limit", "5"])

        assert result.exit_code == 0
        url = responses.calls[0].request.url
        assert "maxResults=5" in url

    @responses.activate
    def test_search_falls_back_to_exact_username(self, runner, mock_env):
        """Search finds nothing without Browse Users; the username still resolves."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/user/search",
            json=[],
            status=200,
        )
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/user",
            json={"name": "pfarrell", "displayName": "Patrick Farrell", "active": False},
            status=200,
        )
        result = runner.invoke(main, ["--envelope", "users", "pfarrell"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["data"]["total"] == 1
        assert data["data"]["users"][0]["active"] is False

    @responses.activate
    def test_search_with_no_such_username_is_empty(self, runner, mock_env):
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/user/search",
            json=[],
            status=200,
        )
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/user",
            body="<html>Not Found</html>",
            status=404,
        )
        result = runner.invoke(main, ["--envelope", "users", "nobody"])
        assert result.exit_code == 0
        assert json.loads(result.output)["data"]["total"] == 0

class TestCLIIssueTypes:
    """Tests for 'jira issue-types' command."""

    @responses.activate
    def test_list_all_issue_types(self, runner, mock_env):
        """Should list all server issue types."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issuetype",
            json=[
                {"id": "1", "name": "Bug", "subtask": False, "description": "A bug"},
                {"id": "2", "name": "Task", "subtask": False},
                {"id": "3", "name": "Sub-task", "subtask": True},
            ],
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "issue-types"])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert data["data"]["total"] == 3
        assert data["data"]["issue_types"][0]["name"] == "Bug"
        assert data["data"]["issue_types"][0]["description"] == "A bug"
        assert data["data"]["issue_types"][2]["subtask"] is True
        assert "project_key" not in data["data"]

    @responses.activate
    def test_list_project_issue_types(self, runner, mock_env):
        """Should list project-specific issue types."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/project/PROJ",
            json={
                "key": "PROJ",
                "issueTypes": [
                    {"id": "1", "name": "Bug", "subtask": False},
                    {"id": "2", "name": "Task", "subtask": False},
                ],
            },
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "issue-types", "PROJ"])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["data"]["project_key"] == "PROJ"
        assert data["data"]["total"] == 2


class TestCLIDeleteSubtask:
    """Tests for 'jira delete-subtask' command."""

    @responses.activate
    def test_delete_subtask(self, runner, mock_env):
        """Should delete a subtask."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-124",
            json={"key": "PROJ-124", "fields": {"issuetype": {"name": "Sub-task", "subtask": True}}},
            status=200,
        )
        responses.add(
            responses.DELETE,
            "https://jira.example.com/rest/api/2/issue/PROJ-124",
            status=204,
        )

        result = runner.invoke(main, ["--envelope", "delete-subtask", "PROJ-124"])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["ok"] is True
        assert data["data"]["issue_key"] == "PROJ-124"
        assert data["data"]["deleted"] is True

    @responses.activate
    def test_delete_subtask_not_found(self, runner, mock_env):
        """Should return error for non-existent subtask."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-999",
            json={"errorMessages": ["Issue Does Not Exist"]},
            status=404,
        )

        result = runner.invoke(main, ["delete-subtask", "PROJ-999"])

        assert result.exit_code != 0

    @responses.activate
    def test_delete_subtask_refuses_other_issues(self, runner, mock_env):
        """Should not delete an issue that is not a subtask."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"key": "PROJ-123", "fields": {"issuetype": {"name": "Task", "subtask": False}}},
            status=200,
        )

        result = runner.invoke(main, ["delete-subtask", "PROJ-123"])

        assert result.exit_code != 0
        assert "not a subtask" in result.output
        assert all(c.request.method != "DELETE" for c in responses.calls)


class TestCLIDefaultNoEnvelope:
    """Tests for default no-envelope output mode.

    By default (without --envelope), the CLI outputs just the data payload
    for success responses and just the error dict for error responses.
    """

    @responses.activate
    def test_success_outputs_data_directly(self, runner, mock_env):
        """Success without --envelope should output data dict at top level."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={
                "key": "PROJ-123",
                "fields": {
                    "summary": "Test issue",
                    "status": {"name": "Open"},
                },
            },
            status=200,
        )

        result = runner.invoke(main, ["get", "PROJ-123"])

        assert result.exit_code == 0
        data = json.loads(result.output)
        # Data should be at the top level — no envelope wrapper
        assert data["key"] == "PROJ-123"
        assert data["summary"] == "Test issue"
        # Envelope fields should NOT be present
        assert "ok" not in data
        assert "meta" not in data

    @responses.activate
    def test_error_outputs_error_directly(self, runner, mock_env):
        """Error without --envelope should output error dict at top level."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-999",
            json={"errorMessages": ["Issue not found"]},
            status=404,
        )

        result = runner.invoke(main, ["get", "PROJ-999"])

        assert result.exit_code == 3  # NOT_FOUND
        data = json.loads(result.output)
        # Error dict should be at the top level
        assert "ISSUE_NOT_FOUND" in data["code"]
        assert "message" in data
        # Envelope fields should NOT be present
        assert "ok" not in data
        assert "meta" not in data
        assert "error" not in data

    @responses.activate
    def test_envelope_flag_includes_wrapper(self, runner, mock_env):
        """--envelope should include the full ok/data/meta wrapper."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={
                "key": "PROJ-123",
                "fields": {
                    "summary": "Test issue",
                    "status": {"name": "Open"},
                },
            },
            status=200,
        )

        result = runner.invoke(main, ["--envelope", "get", "PROJ-123"])

        assert result.exit_code == 0
        data = json.loads(result.output)
        # Full envelope should be present
        assert data["ok"] is True
        assert "data" in data
        assert "meta" in data
        assert data["data"]["key"] == "PROJ-123"
        assert data["meta"]["tool"] == "jira"
        assert data["meta"]["command"] == "get"

    @responses.activate
    def test_envelope_flag_error_includes_wrapper(self, runner, mock_env):
        """--envelope with error should include the full ok/error/meta wrapper."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-999",
            json={"errorMessages": ["Issue not found"]},
            status=404,
        )

        result = runner.invoke(main, ["--envelope", "get", "PROJ-999"])

        assert result.exit_code == 3  # NOT_FOUND
        data = json.loads(result.output)
        assert data["ok"] is False
        assert "error" in data
        assert "meta" in data
        assert "ISSUE_NOT_FOUND" in data["error"]["code"]

    @responses.activate
    def test_search_no_envelope(self, runner, mock_env):
        """Search without --envelope should output data directly."""
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/search",
            json={"issues": [{"key": "PROJ-1", "fields": {"summary": "A"}}], "total": 1},
            status=200,
        )

        result = runner.invoke(main, ["search", "project = PROJ"])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["jql"] == "project = PROJ"
        assert "ok" not in data


class TestCLIDescribe:
    """Tests for 'jira describe'."""

    def test_versions_match_the_checkout(self, runner):
        from llm_tool_common.version import repo_version

        described = json.loads(runner.invoke(main, ["describe"]).output)
        assert described["version"] == repo_version("jira")
        assert runner.invoke(main, ["--version"]).output == (
            f"jira, version {repo_version('jira')}\n")

    def test_every_command_is_described(self, runner):
        import click

        def names(group, prefix=""):
            for name, cmd in group.commands.items():
                if isinstance(cmd, click.Group):
                    yield from names(cmd, f"{prefix}{name} ")
                else:
                    yield f"{prefix}{name}"

        described = json.loads(runner.invoke(main, ["describe"]).output)
        assert {c["name"] for c in described["commands"]} == set(names(main))

    def test_every_argument_matches_the_command(self, runner):
        import click

        def find(name):
            command = main
            for part in name.split():
                command = command.commands[part]
            return command

        described = json.loads(runner.invoke(main, ["describe"]).output)
        for entry in described["commands"]:
            params = {
                p.name if isinstance(p, click.Argument) else p.opts[0]: p
                for p in find(entry["name"]).params
            }
            arguments = {a["name"]: a for a in entry.get("arguments", [])}
            assert set(arguments) == set(params), entry["name"]
            for name, argument in arguments.items():
                param = params[name]
                where = f"{entry['name']} {name}"
                assert argument["required"] == param.required, where
                if "default" in argument:
                    default = False if getattr(param, "is_flag", False) else param.default
                    assert argument["default"] == default, where


class TestCLIErrorsWithoutAResponse:
    """Errors the commands raise themselves come out as JSON too."""

    @responses.activate
    def test_unlink_with_no_link_between_the_issues(self, runner, mock_env):
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-1",
            json={"key": "PROJ-1", "fields": {"issuelinks": []}},
        )

        result = runner.invoke(main, ["unlink", "PROJ-1", "PROJ-2"])

        assert result.exit_code == 3
        error = json.loads(result.output)
        assert error["code"] == "NOT_FOUND"
        assert "No link found between PROJ-1 and PROJ-2" in error["message"]

    @responses.activate
    def test_filter_list_by_owner_without_filter_search(self, runner, mock_env):
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/filter/search",
            json={"errorMessages": ["null for uri"]},
            status=404,
        )

        result = runner.invoke(main, ["filter", "list", "--owner", "jdoe"])

        assert result.exit_code == 3
        error = json.loads(result.output)
        assert error["code"] == "NOT_FOUND"
        assert "jira filter favourites" in error["message"]

    @responses.activate
    def test_filter_scrape_when_the_page_is_refused(self, runner, mock_env):
        responses.add(
            responses.GET,
            "https://jira.example.com/secure/ManageFilters.jspa",
            body="<html>Forbidden</html>",
            status=403,
        )

        result = runner.invoke(main, ["filter", "scrape", "--skip-verify"])

        assert result.exit_code == 2
        assert json.loads(result.stdout)["code"] == "AUTH_FAILED"

    @responses.activate
    def test_filter_scrape_needs_a_200(self, runner, mock_env):
        responses.add(
            responses.GET,
            "https://jira.example.com/secure/ManageFilters.jspa",
            status=204,
        )

        result = runner.invoke(main, ["filter", "scrape", "--skip-verify"])

        assert result.exit_code == 1
        error = json.loads(result.stdout)
        assert error["code"] == "SERVER_ERROR"
        assert error["http_status"] == 204


class TestCLIGroupUsageErrors:
    """Usage errors found before any subcommand runs."""

    @pytest.mark.parametrize(
        "args", [["--bogus", "get", "X"], ["get", "X", "--instance"]]
    )
    def test_group_option_error_is_json(self, runner, args):
        result = runner.invoke(main, args)
        assert result.exit_code == 4
        assert json.loads(result.stdout)["code"] == "INVALID_INPUT"

    def test_envelope_is_honoured(self, runner):
        result = runner.invoke(main, ["--envelope", "--bogus", "get", "X"])
        assert result.exit_code == 4
        data = json.loads(result.stdout)
        assert data["ok"] is False
        assert data["error"]["code"] == "INVALID_INPUT"

    def test_bare_command_is_json(self, runner):
        result = runner.invoke(main, [])
        assert result.exit_code == 4
        assert json.loads(result.stdout)["code"] == "INVALID_INPUT"


class TestCLICommentBodyFile:
    """jira comment --body-file reads the text from a file or stdin
    (pw-ops fb-1359914d6972: agents had to pass --body "$(cat file)")."""

    @responses.activate
    def test_body_file(self, runner, mock_env, tmp_path):
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue/PROJ-1/comment",
            json={"id": "9", "body": "x", "author": {"displayName": "U"},
                  "created": "2024-01-15T10:00:00.000+0000"},
            status=201,
        )
        f = tmp_path / "c.txt"
        f.write_text("- starts with a dash\nsecond line\n")
        result = runner.invoke(main, ["comment", "PROJ-1", "--body-file", str(f)])
        assert result.exit_code == 0, result.output
        sent = json.loads(responses.calls[0].request.body)
        assert sent["body"] == "- starts with a dash\nsecond line\n"

    @responses.activate
    def test_body_file_stdin(self, runner, mock_env):
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue/PROJ-1/comment",
            json={"id": "9", "body": "x", "author": {"displayName": "U"},
                  "created": "2024-01-15T10:00:00.000+0000"},
            status=201,
        )
        result = runner.invoke(main, ["comment", "PROJ-1", "--body-file", "-"],
                               input="from stdin\n")
        assert result.exit_code == 0, result.output
        assert json.loads(responses.calls[0].request.body)["body"] == "from stdin\n"

    def test_body_file_and_body_conflict(self, runner, mock_env, tmp_path):
        f = tmp_path / "c.txt"
        f.write_text("text")
        result = runner.invoke(main, ["comment", "PROJ-1", "--body", "x", "--body-file", str(f)])
        assert result.exit_code != 0
        assert "once" in result.output

    def test_empty_body_file(self, runner, mock_env, tmp_path):
        f = tmp_path / "c.txt"
        f.write_text("  \n")
        result = runner.invoke(main, ["comment", "PROJ-1", "--body-file", str(f)])
        assert result.exit_code != 0


class TestCLIIssueAssign:
    """Tests for 'jira assign' on Server."""

    @responses.activate
    def test_assign_deactivated_user_is_refused(self, runner, mock_env):
        """A deactivated assignee draws a bare proxy 400; say what it is."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/user",
            json={"name": "paf", "displayName": "Patrick Farrell", "active": False},
            status=200,
        )
        result = runner.invoke(main, ["--envelope", "assign", "PROJ-123", "paf"])
        assert result.exit_code == 4
        data = json.loads(result.output)
        assert data["error"]["code"] == "USER_INACTIVE"
        assert "Patrick Farrell" in data["error"]["message"]
        assert len(responses.calls) == 1

    @responses.activate
    def test_assign_unknown_user_is_not_found(self, runner, mock_env):
        """An unknown username fails before the update, as USER_NOT_FOUND."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/user",
            body="<html>Not Found</html>",
            status=404,
        )
        result = runner.invoke(main, ["--envelope", "assign", "PROJ-123", "nobody"])
        assert result.exit_code == 3
        data = json.loads(result.output)
        assert data["error"]["code"] == "USER_NOT_FOUND"
        assert len(responses.calls) == 1

    @responses.activate
    def test_assign_active_user(self, runner, mock_env):
        """An active user is assigned by the username Jira returns."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/user",
            json={"name": "jdoe", "displayName": "John Doe", "active": True},
            status=200,
        )
        issue = {"key": "PROJ-123", "fields": {"assignee": {"displayName": "John Doe"}}}
        responses.add(responses.GET,
                      "https://jira.example.com/rest/api/2/issue/PROJ-123",
                      json=issue, status=200)
        responses.add(responses.PUT,
                      "https://jira.example.com/rest/api/2/issue/PROJ-123",
                      status=204)
        responses.add(responses.GET,
                      "https://jira.example.com/rest/api/2/issue/PROJ-123",
                      json=issue, status=200)
        result = runner.invoke(main, ["--envelope", "assign", "PROJ-123", "JDoe"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["data"]["assignee"] == "John Doe"
        put = [c for c in responses.calls if c.request.method == "PUT"][0]
        assert json.loads(put.request.body)["fields"]["assignee"] == {"name": "jdoe"}


class TestCreateComponent:
    """create --component."""

    @responses.activate
    @pytest.mark.parametrize("argv,sent", [
        (["--component", "Core Lustre, tests"],
         [{"name": "Core Lustre"}, {"name": "tests"}]),
        ([], None),
    ])
    def test_create_sends_the_components(self, runner, mock_env, argv, sent):
        responses.add(
            responses.POST, "https://jira.example.com/rest/api/2/issue",
            json={"key": "PROJ-9", "id": "9", "self": "x"}, status=201,
        )
        result = runner.invoke(main, [
            "--envelope", "create", "--project", "PROJ", "--type", "Bug",
            "--summary", "crash", *argv,
        ])
        assert result.exit_code == 0, result.output
        fields = json.loads(responses.calls[0].request.body)["fields"]
        assert fields.get("components") == sent
        shown = json.loads(result.output)["data"].get("components")
        assert shown == (None if sent is None else [c["name"] for c in sent])


class TestAffectsVersion:
    """create --affects-version and the set/remove-affects-version commands."""

    @responses.activate
    def test_create_sets_versions(self, runner, mock_env):
        responses.add(
            responses.POST, "https://jira.example.com/rest/api/2/issue",
            json={"key": "LU-9", "id": "9", "self": "x"}, status=201,
        )
        result = runner.invoke(main, [
            "--envelope", "create", "--project", "LU", "--type", "Bug",
            "--summary", "crash", "--affects-version", "Lustre 2.17.0, Lustre 2.18.0",
            "--fix-version", "Lustre 2.18.0",
        ])
        assert result.exit_code == 0, result.output
        fields = json.loads(responses.calls[0].request.body)["fields"]
        assert fields["versions"] == [{"name": "Lustre 2.17.0"}, {"name": "Lustre 2.18.0"}]
        assert fields["fixVersions"] == [{"name": "Lustre 2.18.0"}]
        data = json.loads(result.output)["data"]
        assert data["affects_versions"] == ["Lustre 2.17.0", "Lustre 2.18.0"]

    @responses.activate
    def test_create_without_versions_sends_none(self, runner, mock_env):
        responses.add(
            responses.POST, "https://jira.example.com/rest/api/2/issue",
            json={"key": "LU-9", "id": "9", "self": "x"}, status=201,
        )
        result = runner.invoke(main, [
            "create", "--project", "LU", "--type", "Bug", "--summary", "crash",
        ])
        assert result.exit_code == 0, result.output
        fields = json.loads(responses.calls[0].request.body)["fields"]
        assert "versions" not in fields and "fixVersions" not in fields

    @responses.activate
    @pytest.mark.parametrize("argv,body", [
        (["set-affects-version", "LU-1", "Lustre 2.17.0"],
         {"update": {"versions": [{"add": {"name": "Lustre 2.17.0"}}]}}),
        (["set-affects-version", "LU-1", "Lustre 2.17.0", "--replace"],
         {"fields": {"versions": [{"name": "Lustre 2.17.0"}]}}),
        (["remove-affects-version", "LU-1", "Lustre 2.17.0"],
         {"update": {"versions": [{"remove": {"name": "Lustre 2.17.0"}}]}}),
    ])
    def test_commands(self, runner, mock_env, argv, body):
        responses.add(responses.PUT, "https://jira.example.com/rest/api/2/issue/LU-1", status=204)
        result = runner.invoke(main, argv)
        assert result.exit_code == 0, result.output
        assert json.loads(responses.calls[0].request.body) == body
