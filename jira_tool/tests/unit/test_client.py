"""Unit tests for JIRA client."""

import json
from unittest.mock import Mock, patch

import pytest
import requests
import responses

from jira_tool.client import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_RETRY_BACKOFF,
    DEFAULT_RETRY_MAX_DELAY,
    JiraClient,
)
from jira_tool.config import JiraConfig
from jira_tool.errors import (
    AuthError,
    ErrorCode,
    InvalidInputError,
    JiraToolError,
    NetworkError,
    NotFoundError,
)


@pytest.fixture
def config():
    """Create test config."""
    return JiraConfig(
        server="https://jira.example.com",
        token="test-token",
    )


@pytest.fixture
def client(config):
    """Create test client."""
    return JiraClient(config)


class TestClientInit:
    """Tests for JiraClient initialization."""

    def test_client_creation(self, config):
        """Should create client with config."""
        client = JiraClient(config)
        assert client.config == config

    def test_client_default_timeout(self, config):
        """Should have default timeout."""
        client = JiraClient(config)
        assert client.timeout == 30

    def test_client_custom_timeout(self, config):
        """Should accept custom timeout."""
        client = JiraClient(config, timeout=60)
        assert client.timeout == 60

    def test_client_auth_header(self, config):
        """Should set Bearer auth header."""
        client = JiraClient(config)
        assert "Authorization" in client._session.headers
        assert client._session.headers["Authorization"] == "Bearer test-token"

    def test_client_basic_auth_header(self):
        """Should set Basic auth header for JIRA Cloud."""
        import base64
        cloud_config = JiraConfig(
            server="https://myorg.atlassian.net",
            token="api-token",
            auth_type="basic",
            email="user@example.com",
        )
        client = JiraClient(cloud_config)
        expected = base64.b64encode(b"user@example.com:api-token").decode()
        assert client._session.headers["Authorization"] == f"Basic {expected}"


class TestBuildUrl:
    """Tests for URL building."""

    def test_build_url(self, client):
        """Should build correct URL."""
        url = client._build_url("issue/PROJ-123")
        assert url == "https://jira.example.com/rest/api/2/issue/PROJ-123"

    def test_build_url_strips_leading_slash(self, client):
        """Should handle leading slash."""
        url = client._build_url("/issue/PROJ-123")
        assert url == "https://jira.example.com/rest/api/2/issue/PROJ-123"


class TestCloudApiRoot:
    """Scoped Cloud API tokens go through the api.atlassian.com gateway."""

    @staticmethod
    def _cloud(**kwargs):
        kwargs.setdefault("token", "api-token")
        return JiraClient(JiraConfig(
            server="https://myorg.atlassian.net",
            auth_type="basic", email="user@example.com", **kwargs))

    def test_configured_cloud_id_uses_gateway(self):
        client = self._cloud(cloud_id="abc-123")
        with patch.object(client._session, "get") as probe:
            url = client._build_url("issue/NTAP-10")
        probe.assert_not_called()
        assert url == ("https://api.atlassian.com/ex/jira/abc-123"
                       "/rest/api/3/issue/NTAP-10")

    def test_site_cloud_id_forces_site_url(self):
        client = self._cloud(cloud_id="site")
        assert client._build_url("issue/X-1") == (
            "https://myorg.atlassian.net/rest/api/3/issue/X-1")

    def test_classic_token_stays_on_site(self):
        client = self._cloud()
        with patch.object(client._session, "get",
                          return_value=Mock(status_code=200)):
            url = client._build_url("issue/X-1")
        assert url == "https://myorg.atlassian.net/rest/api/3/issue/X-1"

    def test_scoped_token_looks_up_cloud_id_once(self):
        client = self._cloud()
        info = Mock(status_code=200)
        info.json.return_value = {"cloudId": "abc-123"}
        with patch.object(client._session, "get",
                          return_value=Mock(status_code=401)) as probe, \
                patch("jira_tool.client.requests.get",
                      return_value=info) as lookup:
            client._build_url("issue/X-1")
            url = client._build_url("issue/X-2")
        assert probe.call_count == 1 and lookup.call_count == 1
        assert lookup.call_args[0][0] == (
            "https://myorg.atlassian.net/_edge/tenant_info")
        assert url == ("https://api.atlassian.com/ex/jira/abc-123"
                       "/rest/api/3/issue/X-2")

    def test_verdict_is_remembered_across_clients(self):
        info = Mock(status_code=200)
        info.json.return_value = {"cloudId": "abc-123"}
        with patch("jira_tool.client.requests.get", return_value=info):
            first = self._cloud()
            with patch.object(first._session, "get",
                              return_value=Mock(status_code=401)):
                first._build_url("issue/X-1")
        second = self._cloud()
        with patch.object(second._session, "get") as probe:
            url = second._build_url("issue/X-1")
        probe.assert_not_called()
        assert url.startswith("https://api.atlassian.com/ex/jira/abc-123/")
        # Another token is another answer.
        third = self._cloud(token="other-token")
        with patch.object(third._session, "get",
                          return_value=Mock(status_code=200, ok=True)) as probe:
            third._build_url("issue/X-1")
        probe.assert_called_once()

    def test_failed_lookup_falls_back_to_site(self):
        client = self._cloud()
        with patch.object(client._session, "get",
                          return_value=Mock(status_code=401)), \
                patch("jira_tool.client.requests.get",
                      side_effect=requests.exceptions.ConnectionError):
            url = client._build_url("issue/X-1")
        assert url == "https://myorg.atlassian.net/rest/api/3/issue/X-1"

    def test_bearer_on_server_never_probes(self, client):
        with patch.object(client._session, "get") as probe:
            client._build_url("issue/X-1")
        probe.assert_not_called()


class TestGetIssue:
    """Tests for get_issue method."""

    @responses.activate
    def test_get_issue_success(self, client):
        """Should return issue data on success."""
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

        result = client.get_issue("PROJ-123")
        assert result["key"] == "PROJ-123"
        assert result["fields"]["summary"] == "Test issue"

    @responses.activate
    def test_get_issue_with_fields(self, client):
        """Should pass fields parameter."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"key": "PROJ-123", "fields": {}},
            status=200,
        )

        client.get_issue("PROJ-123", fields=["summary", "status"])

        assert "fields=summary%2Cstatus" in responses.calls[0].request.url

    @responses.activate
    def test_get_issue_not_found(self, client):
        """Should raise NotFoundError for 404."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-999",
            json={"errorMessages": ["Issue does not exist"]},
            status=404,
        )

        with pytest.raises(NotFoundError) as exc_info:
            client.get_issue("PROJ-999")
        assert "Issue does not exist" in str(exc_info.value)

    @responses.activate
    def test_get_issue_auth_failure(self, client):
        """Should raise AuthError for 401."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"errorMessages": ["Authentication failed"]},
            status=401,
        )

        with pytest.raises(AuthError):
            client.get_issue("PROJ-123")

    @responses.activate
    def test_get_issue_forbidden(self, client):
        """Should raise AuthError for 403."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"errorMessages": ["Permission denied"]},
            status=403,
        )

        with pytest.raises(AuthError):
            client.get_issue("PROJ-123")


class TestSearchIssues:
    """Tests for search_issues method."""

    @responses.activate
    def test_search_success(self, client):
        """Should return search results."""
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/search",
            json={
                "issues": [
                    {"key": "PROJ-1"},
                    {"key": "PROJ-2"},
                ],
                "total": 2,
                "startAt": 0,
                "maxResults": 50,
            },
            status=200,
        )

        result = client.search_issues("project = PROJ")
        assert len(result["issues"]) == 2
        assert result["total"] == 2

    @responses.activate
    def test_search_with_pagination(self, client):
        """Should pass pagination parameters."""
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/search",
            json={"issues": [], "total": 100, "startAt": 20, "maxResults": 10},
            status=200,
        )

        client.search_issues("project = PROJ", start_at=20, max_results=10)

        request_body = responses.calls[0].request.body
        assert b'"startAt": 20' in request_body
        assert b'"maxResults": 10' in request_body

    @responses.activate
    def test_search_max_results_capped(self, client):
        """Should cap max_results at 1000."""
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/search",
            json={"issues": [], "total": 0},
            status=200,
        )

        client.search_issues("project = PROJ", max_results=5000)

        request_body = responses.calls[0].request.body
        assert b'"maxResults": 1000' in request_body

    @responses.activate
    def test_search_invalid_jql(self, client):
        """Should raise InvalidInputError for bad JQL."""
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/search",
            json={"errorMessages": ["Error in JQL syntax"]},
            status=400,
        )

        with pytest.raises(InvalidInputError):
            client.search_issues("invalid jql ((")


class TestGetComments:
    """Tests for get_comments method."""

    @responses.activate
    def test_get_comments_success(self, client):
        """Should return comments."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/comment",
            json={
                "comments": [
                    {"id": "1", "body": "First comment"},
                    {"id": "2", "body": "Second comment"},
                ],
                "total": 2,
            },
            status=200,
        )

        result = client.get_comments("PROJ-123")
        assert len(result["comments"]) == 2
        assert result["total"] == 2

    @responses.activate
    def test_get_comments_with_pagination(self, client):
        """Should pass pagination params."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/comment",
            json={"comments": [], "total": 10},
            status=200,
        )

        client.get_comments("PROJ-123", start_at=5, max_results=3)

        url = responses.calls[0].request.url
        assert "startAt=5" in url
        assert "maxResults=3" in url


class TestAddComment:
    """Tests for add_comment method."""

    @responses.activate
    def test_add_comment_success(self, client):
        """Should create and return comment."""
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/comment",
            json={
                "id": "12345",
                "body": "New comment",
                "author": {"displayName": "Test User"},
            },
            status=201,
        )

        result = client.add_comment("PROJ-123", "New comment")
        assert result["id"] == "12345"
        assert result["body"] == "New comment"

    @responses.activate
    def test_add_comment_request_body(self, client):
        """Should send correct request body."""
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/comment",
            json={"id": "1"},
            status=201,
        )

        client.add_comment("PROJ-123", "Test body")

        request_body = responses.calls[0].request.body
        assert b'"body": "Test body"' in request_body


class TestAddCommentVisibility:
    """Tests for add_comment with visibility."""

    @responses.activate
    def test_add_comment_with_role_visibility(self, client):
        """Should include visibility in request body."""
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/comment",
            json={
                "id": "12345",
                "body": "Restricted comment",
                "visibility": {"type": "role", "value": "Developers"},
            },
            status=201,
        )

        result = client.add_comment(
            "PROJ-123",
            "Restricted comment",
            visibility={"type": "role", "value": "Developers"},
        )
        assert result["id"] == "12345"
        assert result["visibility"]["type"] == "role"
        assert result["visibility"]["value"] == "Developers"

        request_body = json.loads(responses.calls[0].request.body)
        assert request_body["visibility"] == {"type": "role", "value": "Developers"}

    @responses.activate
    def test_add_comment_with_group_visibility(self, client):
        """Should include group visibility in request body."""
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/comment",
            json={"id": "12345", "body": "Group restricted"},
            status=201,
        )

        client.add_comment(
            "PROJ-123",
            "Group restricted",
            visibility={"type": "group", "value": "jira-users"},
        )

        request_body = json.loads(responses.calls[0].request.body)
        assert request_body["visibility"] == {"type": "group", "value": "jira-users"}

    @responses.activate
    def test_add_comment_without_visibility(self, client):
        """Should not include visibility key when not provided."""
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/comment",
            json={"id": "1"},
            status=201,
        )

        client.add_comment("PROJ-123", "Public comment")

        request_body = json.loads(responses.calls[0].request.body)
        assert "visibility" not in request_body


class TestGetProjectRoles:
    """Tests for get_project_roles method."""

    @responses.activate
    def test_get_project_roles_success(self, client):
        """Should return role name to URL mapping."""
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

        result = client.get_project_roles("PROJ")
        assert "Administrators" in result
        assert "Developers" in result
        assert "Users" in result


class TestEditCommentVisibility:
    """Tests for edit_comment with visibility."""

    @responses.activate
    def test_edit_comment_with_visibility(self, client):
        """Should include visibility in request body."""
        responses.add(
            responses.PUT,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/comment/456",
            json={
                "id": "456",
                "body": "Updated",
                "visibility": {"type": "role", "value": "Developers"},
            },
            status=200,
        )

        result = client.edit_comment(
            "PROJ-123", "456", "Updated",
            visibility={"type": "role", "value": "Developers"},
        )
        assert result["visibility"]["type"] == "role"

        request_body = json.loads(responses.calls[0].request.body)
        assert request_body["visibility"] == {"type": "role", "value": "Developers"}

    @responses.activate
    def test_edit_comment_without_visibility(self, client):
        """Should not include visibility when not provided."""
        responses.add(
            responses.PUT,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/comment/456",
            json={"id": "456", "body": "Updated"},
            status=200,
        )

        client.edit_comment("PROJ-123", "456", "Updated")

        request_body = json.loads(responses.calls[0].request.body)
        assert "visibility" not in request_body


class TestDeleteAttachment:
    """Tests for delete_attachment method."""

    @responses.activate
    def test_delete_attachment_success(self, client):
        """Should delete attachment."""
        responses.add(
            responses.DELETE,
            "https://jira.example.com/rest/api/2/attachment/12345",
            status=204,
        )

        client.delete_attachment("12345")
        assert len(responses.calls) == 1


class TestSearchUsers:
    """Tests for search_users method."""

    @responses.activate
    def test_search_users_success(self, client):
        """Should return matching users."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/user/search",
            json=[
                {"name": "jdoe", "displayName": "John Doe", "emailAddress": "jdoe@example.com", "active": True},
                {"name": "jsmith", "displayName": "Jane Smith", "emailAddress": "jsmith@example.com", "active": True},
            ],
            status=200,
        )

        result = client.search_users("j")
        assert len(result) == 2
        assert result[0]["name"] == "jdoe"

        url = responses.calls[0].request.url
        assert "username=j" in url
        assert "maxResults=10" in url

    @responses.activate
    def test_search_users_with_limit(self, client):
        """Should pass custom limit."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/user/search",
            json=[],
            status=200,
        )

        client.search_users("test", max_results=5)

        url = responses.calls[0].request.url
        assert "maxResults=5" in url


class TestGetIssueTypes:
    """Tests for get_issue_types method."""

    @responses.activate
    def test_get_all_issue_types(self, client):
        """Should return all server issue types."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issuetype",
            json=[
                {"id": "1", "name": "Bug", "subtask": False},
                {"id": "2", "name": "Task", "subtask": False},
                {"id": "3", "name": "Sub-task", "subtask": True},
            ],
            status=200,
        )

        result = client.get_issue_types()
        assert len(result) == 3
        assert result[0]["name"] == "Bug"

    @responses.activate
    def test_get_project_issue_types(self, client):
        """Should return project-specific issue types."""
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

        result = client.get_issue_types("PROJ")
        assert len(result) == 2

        url = responses.calls[0].request.url
        assert "expand=issueTypes" in url


class TestDeleteIssue:
    """Tests for delete_issue method."""

    @responses.activate
    def test_delete_issue_success(self, client):
        """Should delete issue."""
        responses.add(
            responses.DELETE,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            status=204,
        )

        client.delete_issue("PROJ-123")
        assert len(responses.calls) == 1

    @responses.activate
    def test_delete_issue_with_subtasks(self, client):
        """Should pass deleteSubtasks param."""
        responses.add(
            responses.DELETE,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            status=204,
        )

        client.delete_issue("PROJ-123", delete_subtasks=True)

        url = responses.calls[0].request.url
        assert "deleteSubtasks=true" in url


class TestGetTransitions:
    """Tests for get_transitions method."""

    @responses.activate
    def test_get_transitions_success(self, client):
        """Should return available transitions."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/transitions",
            json={
                "transitions": [
                    {"id": "11", "name": "Start Progress", "to": {"name": "In Progress"}},
                    {"id": "21", "name": "Resolve", "to": {"name": "Resolved"}},
                ],
            },
            status=200,
        )

        result = client.get_transitions("PROJ-123")
        assert len(result["transitions"]) == 2


class TestDoTransition:
    """Tests for do_transition method."""

    @responses.activate
    def test_transition_success(self, client):
        """Should perform transition."""
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/transitions",
            status=204,
        )

        result = client.do_transition("PROJ-123", "11")
        assert result == {}

    @responses.activate
    def test_transition_with_comment(self, client):
        """Should include comment in transition."""
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/transitions",
            status=204,
        )

        client.do_transition("PROJ-123", "11", comment="Transitioning")

        request_body = responses.calls[0].request.body
        assert b'"comment"' in request_body
        assert b'"Transitioning"' in request_body


class TestCreateIssue:
    """Tests for create_issue method."""

    @responses.activate
    def test_create_issue_success(self, client):
        """Should create and return issue."""
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue",
            json={
                "id": "10001",
                "key": "PROJ-124",
                "self": "https://jira.example.com/rest/api/2/issue/10001",
            },
            status=201,
        )

        result = client.create_issue(
            project_key="PROJ",
            issue_type="Bug",
            summary="Test bug",
            description="Bug description",
        )

        assert result["key"] == "PROJ-124"

    @responses.activate
    def test_create_issue_request_body(self, client):
        """Should send correct request body."""
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue",
            json={"id": "1", "key": "PROJ-1"},
            status=201,
        )

        client.create_issue(
            project_key="PROJ",
            issue_type="Task",
            summary="New task",
        )

        request_body = responses.calls[0].request.body
        assert b'"project": {"key": "PROJ"}' in request_body
        assert b'"issuetype": {"name": "Task"}' in request_body
        assert b'"summary": "New task"' in request_body


class TestNetworkErrors:
    """Tests for network error handling."""

    @responses.activate
    def test_timeout_error(self, client):
        """Should raise NetworkError on timeout."""
        import requests.exceptions

        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            body=requests.exceptions.Timeout("Connection timed out"),
        )

        with pytest.raises(NetworkError) as exc_info:
            client.get_issue("PROJ-123")
        assert exc_info.value.code == ErrorCode.TIMEOUT

    @responses.activate
    def test_connection_error(self, client):
        """Should raise NetworkError on connection failure."""
        import requests.exceptions

        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            body=requests.exceptions.ConnectionError("Connection refused"),
        )

        with pytest.raises(NetworkError) as exc_info:
            client.get_issue("PROJ-123")
        assert exc_info.value.code == ErrorCode.CONNECTION_ERROR


class TestServerErrors:
    """Tests for server error handling."""

    @responses.activate
    def test_500_error(self, client):
        """Should raise JiraToolError for 500."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"errorMessages": ["Internal server error"]},
            status=500,
        )

        with pytest.raises(JiraToolError) as exc_info:
            client.get_issue("PROJ-123")
        assert exc_info.value.code == ErrorCode.SERVER_ERROR
        assert exc_info.value.http_status == 500

    @responses.activate
    def test_rate_limited(self, client):
        """Should raise specific error for 429."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            status=429,
        )

        with pytest.raises(JiraToolError) as exc_info:
            client.get_issue("PROJ-123")
        assert exc_info.value.code == ErrorCode.RATE_LIMITED


class TestGetServerInfo:
    """Tests for get_server_info method."""

    @responses.activate
    def test_server_info_success(self, client):
        """Should return server info."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/serverInfo",
            json={
                "baseUrl": "https://jira.example.com",
                "version": "8.0.0",
                "serverTitle": "Example JIRA",
            },
            status=200,
        )

        result = client.get_server_info()
        assert result["version"] == "8.0.0"
        assert result["serverTitle"] == "Example JIRA"


class TestGetAttachment:
    """Tests for get_attachment method."""

    @responses.activate
    def test_get_attachment_success(self, client):
        """Should return attachment metadata."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/attachment/12345",
            json={
                "id": "12345",
                "filename": "test.txt",
                "size": 1024,
                "mimeType": "text/plain",
                "content": "https://jira.example.com/secure/attachment/12345/test.txt",
                "author": {"displayName": "Test User"},
                "created": "2024-01-15T10:00:00.000+0000",
            },
            status=200,
        )

        result = client.get_attachment("12345")
        assert result["id"] == "12345"
        assert result["filename"] == "test.txt"
        assert result["size"] == 1024

    @responses.activate
    def test_get_attachment_not_found(self, client):
        """Should raise NotFoundError for missing attachment."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/attachment/99999",
            json={"errorMessages": ["Attachment not found"]},
            status=404,
        )

        with pytest.raises(NotFoundError):
            client.get_attachment("99999")


class TestGetAttachmentContent:
    """Tests for get_attachment_content method."""

    @responses.activate
    def test_get_content_success(self, client):
        """Should download attachment content."""
        # Mock metadata endpoint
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
        # Mock content download
        responses.add(
            responses.GET,
            "https://jira.example.com/secure/attachment/12345/test.txt",
            body=b"Hello, World!",
            status=200,
        )

        content, metadata = client.get_attachment_content("12345")
        assert content == b"Hello, World!"
        assert metadata["filename"] == "test.txt"

    @responses.activate
    def test_get_content_too_large(self, client):
        """Should raise error when attachment exceeds max size."""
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

        with pytest.raises(InvalidInputError) as exc_info:
            client.get_attachment_content("12345", max_size=1024 * 1024)  # 1MB limit
        assert "too large" in str(exc_info.value)

    @responses.activate
    def test_get_content_no_limit(self, client):
        """Should allow downloading large files with max_size=0."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/attachment/12345",
            json={
                "id": "12345",
                "filename": "large.bin",
                "size": 10 * 1024 * 1024,
                "content": "https://jira.example.com/secure/attachment/12345/large.bin",
            },
            status=200,
        )
        responses.add(
            responses.GET,
            "https://jira.example.com/secure/attachment/12345/large.bin",
            body=b"x" * 100,  # Just return some content
            status=200,
        )

        content, metadata = client.get_attachment_content("12345", max_size=0)
        assert len(content) == 100


class TestResponseParsing:
    """Tests for response parsing edge cases."""

    @responses.activate
    def test_invalid_json_response(self, client):
        """Should handle invalid JSON in error response."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            body="Not valid JSON",
            status=400,
        )

        with pytest.raises(InvalidInputError):
            client.get_issue("PROJ-123")

    @responses.activate
    def test_field_level_jira_errors(self, client):
        """Should extract field-level errors from JIRA response."""
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue",
            json={
                "errors": {
                    "summary": "Summary is required",
                    "project": "Project does not exist",
                },
                "errorMessages": [],
            },
            status=400,
        )

        with pytest.raises(InvalidInputError) as exc_info:
            client.create_issue("BADPROJ", "Bug", "")
        assert "summary: Summary is required" in str(exc_info.value)

    @responses.activate
    def test_unexpected_http_status(self, client):
        """Should handle unexpected HTTP status codes."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"message": "I'm a teapot"},
            status=418,  # Unusual status code
        )

        with pytest.raises(JiraToolError) as exc_info:
            client.get_issue("PROJ-123")
        assert exc_info.value.code == ErrorCode.SERVER_ERROR
        assert exc_info.value.http_status == 418

    @responses.activate
    def test_empty_response_body(self, client):
        """Should handle empty error response body."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            body="",
            status=401,
        )

        with pytest.raises(AuthError):
            client.get_issue("PROJ-123")


class TestNotFoundCodes:
    """A 404 names the resource that is missing."""

    @pytest.mark.parametrize(
        "call, method, path, code",
        [
            (lambda c: c.get_issue("PROJ-9"), "GET", "issue/PROJ-9",
             ErrorCode.ISSUE_NOT_FOUND),
            (lambda c: c.get_comments("PROJ-9"), "GET", "issue/PROJ-9/comment",
             ErrorCode.ISSUE_NOT_FOUND),
            (lambda c: c.add_watcher("PROJ-9", "jdoe"), "POST",
             "issue/PROJ-9/watchers", ErrorCode.ISSUE_NOT_FOUND),
            (lambda c: c.delete_comment("PROJ-1", "777"), "DELETE",
             "issue/PROJ-1/comment/777", ErrorCode.NOT_FOUND),
            (lambda c: c.get_filter("99999"), "GET", "filter/99999",
             ErrorCode.NOT_FOUND),
            (lambda c: c.get_attachment("99999"), "GET", "attachment/99999",
             ErrorCode.NOT_FOUND),
            (lambda c: c.delete_link("4242"), "DELETE", "issueLink/4242",
             ErrorCode.NOT_FOUND),
            (lambda c: c.get_project_components("NOPE"), "GET",
             "project/NOPE/components", ErrorCode.PROJECT_NOT_FOUND),
            (lambda c: c.get_project_versions("NOPE"), "GET",
             "project/NOPE/versions", ErrorCode.PROJECT_NOT_FOUND),
            (lambda c: c.get_project_roles("NOPE"), "GET",
             "project/NOPE/role", ErrorCode.PROJECT_NOT_FOUND),
            (lambda c: c.get_issue_types("NOPE"), "GET", "project/NOPE",
             ErrorCode.PROJECT_NOT_FOUND),
            (lambda c: c.get_user("nobody"), "GET", "user",
             ErrorCode.USER_NOT_FOUND),
        ],
    )
    @responses.activate
    def test_code_matches_resource(self, client, call, method, path, code):
        responses.add(
            getattr(responses, method),
            f"https://jira.example.com/rest/api/2/{path}",
            json={"errorMessages": ["gone"]},
            status=404,
        )

        with pytest.raises(NotFoundError) as exc_info:
            call(client)
        assert exc_info.value.code == code

    @responses.activate
    def test_upload_to_missing_issue(self, client, tmp_path):
        upload = tmp_path / "log.txt"
        upload.write_text("x")
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue/PROJ-9/attachments",
            json={"errorMessages": ["Issue Does Not Exist"]},
            status=404,
        )

        with pytest.raises(NotFoundError) as exc_info:
            client.upload_attachment("PROJ-9", str(upload))
        assert exc_info.value.code == ErrorCode.ISSUE_NOT_FOUND


class TestGetWatchers:
    """Tests for get_watchers method."""

    @responses.activate
    def test_get_watchers_success(self, client):
        """Should return watchers."""
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/watchers",
            json={
                "watchCount": 2,
                "isWatching": True,
                "watchers": [
                    {"name": "jdoe", "displayName": "John Doe", "active": True},
                    {"name": "jsmith", "displayName": "Jane Smith", "active": True},
                ],
            },
            status=200,
        )

        result = client.get_watchers("PROJ-123")
        assert result["watchCount"] == 2
        assert result["isWatching"] is True
        assert len(result["watchers"]) == 2


class TestAddWatcher:
    """Tests for add_watcher method."""

    @responses.activate
    def test_add_watcher_success(self, client):
        """Should add watcher."""
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/watchers",
            status=204,
        )

        result = client.add_watcher("PROJ-123", "jdoe")
        assert result == {}

    @responses.activate
    def test_add_watcher_request_body(self, client):
        """Should send username as JSON string."""
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/watchers",
            status=204,
        )

        client.add_watcher("PROJ-123", "jdoe")

        request_body = responses.calls[0].request.body
        assert request_body == '"jdoe"'


class TestRemoveWatcher:
    """Tests for remove_watcher method."""

    @responses.activate
    def test_remove_watcher_success(self, client):
        """Should remove watcher."""
        responses.add(
            responses.DELETE,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/watchers",
            status=204,
        )

        result = client.remove_watcher("PROJ-123", "jdoe")
        assert result == {}

    @responses.activate
    def test_remove_watcher_params(self, client):
        """Should pass username as query parameter."""
        responses.add(
            responses.DELETE,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/watchers",
            status=204,
        )

        client.remove_watcher("PROJ-123", "jdoe")

        url = responses.calls[0].request.url
        assert "username=jdoe" in url


class TestRetryConfiguration:
    """Tests for retry configuration."""

    def test_default_retry_settings(self, config):
        """Should have default retry settings."""
        client = JiraClient(config)
        assert client.max_retries == DEFAULT_MAX_RETRIES
        assert client.retry_backoff == DEFAULT_RETRY_BACKOFF
        assert client.retry_max_delay == DEFAULT_RETRY_MAX_DELAY

    def test_custom_retry_settings(self, config):
        """Should accept custom retry settings."""
        client = JiraClient(
            config,
            max_retries=5,
            retry_backoff=2.0,
            retry_max_delay=60.0,
        )
        assert client.max_retries == 5
        assert client.retry_backoff == 2.0
        assert client.retry_max_delay == 60.0

    def test_disable_retries(self, config):
        """Should allow disabling retries."""
        client = JiraClient(config, max_retries=0)
        assert client.max_retries == 0


class TestRetryOnTransientErrors:
    """Tests for retry behavior on transient errors."""

    @responses.activate
    @patch("time.sleep")
    def test_retry_on_500_then_success(self, mock_sleep, config):
        """Should retry on 500 and succeed."""
        client = JiraClient(config, max_retries=2, retry_backoff=0.1)

        # First call fails with 500
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"errorMessages": ["Internal error"]},
            status=500,
        )
        # Second call succeeds
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"key": "PROJ-123"},
            status=200,
        )

        result = client.get_issue("PROJ-123")
        assert result["key"] == "PROJ-123"
        assert len(responses.calls) == 2
        assert mock_sleep.called

    @responses.activate
    @patch("time.sleep")
    def test_retry_on_429_rate_limit(self, mock_sleep, config):
        """Should retry on rate limiting."""
        client = JiraClient(config, max_retries=2, retry_backoff=0.1)

        # First call fails with rate limit
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            status=429,
        )
        # Second call succeeds
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"key": "PROJ-123"},
            status=200,
        )

        result = client.get_issue("PROJ-123")
        assert result["key"] == "PROJ-123"
        assert len(responses.calls) == 2

    @responses.activate
    @patch("time.sleep")
    def test_retry_on_timeout(self, mock_sleep, config):
        """Should retry on timeout."""
        import requests.exceptions

        client = JiraClient(config, max_retries=2, retry_backoff=0.1)

        # First call times out
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            body=requests.exceptions.Timeout("Timeout"),
        )
        # Second call succeeds
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"key": "PROJ-123"},
            status=200,
        )

        result = client.get_issue("PROJ-123")
        assert result["key"] == "PROJ-123"
        assert len(responses.calls) == 2

    @responses.activate
    @patch("time.sleep")
    def test_retry_on_connection_error(self, mock_sleep, config):
        """Should retry on connection error."""
        import requests.exceptions

        client = JiraClient(config, max_retries=2, retry_backoff=0.1)

        # First call fails with connection error
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            body=requests.exceptions.ConnectionError("Connection refused"),
        )
        # Second call succeeds
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            json={"key": "PROJ-123"},
            status=200,
        )

        result = client.get_issue("PROJ-123")
        assert result["key"] == "PROJ-123"
        assert len(responses.calls) == 2

    @responses.activate
    @patch("time.sleep")
    def test_exhausted_retries_raises(self, mock_sleep, config):
        """Should raise after exhausting retries."""
        client = JiraClient(config, max_retries=2, retry_backoff=0.1)

        # All calls fail with 500
        for _ in range(3):  # Initial + 2 retries
            responses.add(
                responses.GET,
                "https://jira.example.com/rest/api/2/issue/PROJ-123",
                json={"errorMessages": ["Internal error"]},
                status=500,
            )

        with pytest.raises(JiraToolError) as exc_info:
            client.get_issue("PROJ-123")
        assert exc_info.value.code == ErrorCode.SERVER_ERROR
        assert len(responses.calls) == 3  # Initial + 2 retries


class TestRetryOnlyWhatCannotDuplicate:
    """A POST that creates something is resent only if it never arrived."""

    COMMENT = "https://jira.example.com/rest/api/2/issue/PROJ-1/comment"

    @staticmethod
    def _refused():
        from urllib3.exceptions import MaxRetryError, NewConnectionError

        return requests.exceptions.ConnectionError(
            MaxRetryError(None, "/", reason=NewConnectionError(None, "refused"))
        )

    @pytest.mark.parametrize(
        "failure, code",
        [
            ({"body": requests.exceptions.ReadTimeout("read timed out")},
             ErrorCode.TIMEOUT),
            ({"body": requests.exceptions.ConnectionError(
                "('Connection aborted.', RemoteDisconnected())")},
             ErrorCode.CONNECTION_ERROR),
            ({"status": 502}, ErrorCode.SERVER_ERROR),
        ],
    )
    @responses.activate
    @patch("time.sleep")
    def test_comment_is_sent_once_when_it_may_have_landed(
        self, mock_sleep, config, failure, code
    ):
        client = JiraClient(config, max_retries=2)
        responses.add(responses.POST, self.COMMENT, **failure)
        responses.add(responses.POST, self.COMMENT, json={"id": "1"}, status=201)

        with pytest.raises(JiraToolError) as exc_info:
            client.add_comment("PROJ-1", "hello")
        assert exc_info.value.code == code
        assert len(responses.calls) == 1
        assert not mock_sleep.called

    @pytest.mark.parametrize(
        "failure",
        [
            {"status": 429},
            {"body": requests.exceptions.ConnectTimeout("connect timed out")},
            {"body": "refused"},
        ],
    )
    @responses.activate
    @patch("time.sleep")
    def test_comment_is_resent_when_it_never_landed(self, mock_sleep, config, failure):
        client = JiraClient(config, max_retries=2)
        if failure.get("body") == "refused":
            failure = {"body": self._refused()}
        responses.add(responses.POST, self.COMMENT, **failure)
        responses.add(responses.POST, self.COMMENT, json={"id": "1"}, status=201)

        assert client.add_comment("PROJ-1", "hello") == {"id": "1"}
        assert len(responses.calls) == 2

    @responses.activate
    @patch("time.sleep")
    def test_search_post_is_still_retried(self, mock_sleep, config):
        client = JiraClient(config, max_retries=2)
        url = "https://jira.example.com/rest/api/2/search"
        responses.add(responses.POST, url, status=502)
        responses.add(responses.POST, url, json={"issues": [], "total": 0})

        client.search_issues("project = PROJ")
        assert len(responses.calls) == 2

    @responses.activate
    @patch("time.sleep")
    def test_put_is_still_retried(self, mock_sleep, config):
        client = JiraClient(config, max_retries=2)
        url = "https://jira.example.com/rest/api/2/issue/PROJ-1"
        responses.add(responses.PUT, url, status=502)
        responses.add(responses.PUT, url, status=204)

        client.update_issue("PROJ-1", summary="new")
        assert len(responses.calls) == 2

    @responses.activate
    @patch("time.sleep")
    def test_watcher_post_is_sent_once_after_a_5xx(self, mock_sleep, config):
        client = JiraClient(config, max_retries=2)
        url = "https://jira.example.com/rest/api/2/issue/PROJ-1/watchers"
        responses.add(responses.POST, url, status=500)
        responses.add(responses.POST, url, status=204)

        with pytest.raises(JiraToolError) as exc_info:
            client.add_watcher("PROJ-1", "jdoe")
        assert exc_info.value.code == ErrorCode.SERVER_ERROR
        assert len(responses.calls) == 1

    @responses.activate
    @patch("time.sleep")
    def test_upload_is_sent_once_after_a_5xx(self, mock_sleep, config, tmp_path):
        client = JiraClient(config, max_retries=2)
        upload = tmp_path / "log.txt"
        upload.write_text("x")
        url = "https://jira.example.com/rest/api/2/issue/PROJ-1/attachments"
        responses.add(responses.POST, url, status=504)
        responses.add(responses.POST, url, json=[{"id": "9"}])

        with pytest.raises(JiraToolError) as exc_info:
            client.upload_attachment("PROJ-1", str(upload))
        assert exc_info.value.code == ErrorCode.SERVER_ERROR
        assert len(responses.calls) == 1

    @responses.activate
    @patch("time.sleep")
    def test_upload_is_resent_after_a_429(self, mock_sleep, config, tmp_path):
        client = JiraClient(config, max_retries=2)
        upload = tmp_path / "log.txt"
        upload.write_text("x")
        url = "https://jira.example.com/rest/api/2/issue/PROJ-1/attachments"
        responses.add(responses.POST, url, status=429)
        responses.add(responses.POST, url, json=[{"id": "9"}])

        assert client.upload_attachment("PROJ-1", str(upload)) == [{"id": "9"}]
        assert len(responses.calls) == 2


class TestNoRetryOnPermanentErrors:
    """Tests that permanent errors are not retried."""

    @responses.activate
    def test_no_retry_on_401(self, config):
        """Should not retry on auth failure."""
        client = JiraClient(config, max_retries=3)

        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            status=401,
        )

        with pytest.raises(AuthError):
            client.get_issue("PROJ-123")
        assert len(responses.calls) == 1  # No retries

    @responses.activate
    def test_no_retry_on_403(self, config):
        """Should not retry on forbidden."""
        client = JiraClient(config, max_retries=3)

        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            status=403,
        )

        with pytest.raises(AuthError):
            client.get_issue("PROJ-123")
        assert len(responses.calls) == 1

    @responses.activate
    def test_no_retry_on_404(self, config):
        """Should not retry on not found."""
        client = JiraClient(config, max_retries=3)

        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/issue/PROJ-123",
            status=404,
        )

        with pytest.raises(NotFoundError):
            client.get_issue("PROJ-123")
        assert len(responses.calls) == 1

    @responses.activate
    def test_no_retry_on_400(self, config):
        """Should not retry on bad request."""
        client = JiraClient(config, max_retries=3)

        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/search",
            json={"errorMessages": ["Bad JQL"]},
            status=400,
        )

        with pytest.raises(InvalidInputError):
            client.search_issues("bad jql")
        assert len(responses.calls) == 1


class TestRetryBackoff:
    """Tests for retry backoff calculation."""

    def test_exponential_backoff(self, config):
        """Should use exponential backoff."""
        client = JiraClient(config, retry_backoff=1.0, retry_max_delay=100.0)

        # With jitter disabled (mocked), delays should be approximately:
        # attempt 0: 1.0 * 2^0 = 1.0
        # attempt 1: 1.0 * 2^1 = 2.0
        # attempt 2: 1.0 * 2^2 = 4.0
        with patch("random.random", return_value=0.5):  # No jitter (centered)
            delay0 = client._calculate_retry_delay(0)
            delay1 = client._calculate_retry_delay(1)
            delay2 = client._calculate_retry_delay(2)

        assert 0.75 <= delay0 <= 1.25  # ~1.0 with some jitter tolerance
        assert 1.5 <= delay1 <= 2.5  # ~2.0
        assert 3.0 <= delay2 <= 5.0  # ~4.0

    def test_max_delay_cap(self, config):
        """Should cap delay at max_delay."""
        client = JiraClient(config, retry_backoff=10.0, retry_max_delay=5.0)

        # Even with high backoff, should be capped
        delay = client._calculate_retry_delay(10)  # Would be 10 * 2^10 = 10240
        assert delay <= 5.0


class TestRetryAfter:
    """The server's Retry-After sets the wait before the next attempt."""

    ISSUE = "https://jira.example.com/rest/api/2/issue/PROJ-1"

    def _slept(self, config, first, **client_args):
        client = JiraClient(config, max_retries=1, **client_args)
        responses.add(responses.GET, self.ISSUE, **first)
        responses.add(responses.GET, self.ISSUE, json={"key": "PROJ-1"})
        with patch("time.sleep") as mock_sleep:
            client.get_issue("PROJ-1")
        return [c.args[0] for c in mock_sleep.call_args_list]

    @responses.activate
    def test_seconds_on_429(self, config):
        assert self._slept(config, {"status": 429, "headers": {"Retry-After": "7"}}) == [7]

    @responses.activate
    def test_seconds_on_503(self, config):
        assert self._slept(config, {"status": 503, "headers": {"Retry-After": "5"}}) == [5]

    @responses.activate
    def test_capped_at_the_max_delay(self, config):
        slept = self._slept(
            config, {"status": 429, "headers": {"Retry-After": "120"}}, retry_max_delay=30.0
        )
        assert slept == [30.0]

    @responses.activate
    def test_http_date(self, config):
        from datetime import datetime, timedelta, timezone
        from email.utils import format_datetime

        when = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=10), usegmt=True)
        [slept] = self._slept(config, {"status": 429, "headers": {"Retry-After": when}})
        assert 8 <= slept <= 10

    @pytest.mark.parametrize("value", ["soon", "-5", ""])
    @responses.activate
    def test_unusable_value_falls_back_to_backoff(self, config, value):
        [slept] = self._slept(
            config, {"status": 429, "headers": {"Retry-After": value}}, retry_backoff=1.0
        )
        assert 0.75 <= slept <= 1.25

    @responses.activate
    def test_not_used_for_a_500(self, config):
        [slept] = self._slept(
            config, {"status": 500, "headers": {"Retry-After": "20"}}, retry_backoff=1.0
        )
        assert 0.75 <= slept <= 1.25

    @responses.activate
    def test_a_later_network_error_uses_the_backoff(self, config):
        client = JiraClient(config, max_retries=2, retry_backoff=1.0)
        responses.add(responses.GET, self.ISSUE, status=429, headers={"Retry-After": "20"})
        responses.add(
            responses.GET, self.ISSUE, body=requests.exceptions.ConnectionError("reset")
        )
        responses.add(responses.GET, self.ISSUE, json={"key": "PROJ-1"})
        with patch("time.sleep") as mock_sleep:
            client.get_issue("PROJ-1")
        first, second = (c.args[0] for c in mock_sleep.call_args_list)
        assert first == 20
        assert 1.5 <= second <= 2.5

    @responses.activate
    def test_attachment_download(self, config):
        client = JiraClient(config, max_retries=1)
        content = "https://jira.example.com/secure/attachment/1/a.txt"
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/attachment/1",
            json={"id": "1", "size": 1, "content": content},
        )
        responses.add(responses.GET, content, status=429, headers={"Retry-After": "4"})
        responses.add(responses.GET, content, body=b"x")
        with patch("time.sleep") as mock_sleep:
            client.get_attachment_content("1")
        mock_sleep.assert_called_once_with(4)

    @responses.activate
    def test_upload(self, config, tmp_path):
        client = JiraClient(config, max_retries=1)
        upload = tmp_path / "log.txt"
        upload.write_text("x")
        url = "https://jira.example.com/rest/api/2/issue/PROJ-1/attachments"
        responses.add(responses.POST, url, status=429, headers={"Retry-After": "3"})
        responses.add(responses.POST, url, json=[{"id": "9"}])
        with patch("time.sleep") as mock_sleep:
            client.upload_attachment("PROJ-1", str(upload))
        mock_sleep.assert_called_once_with(3)


class TestRetryWithAttachments:
    """Tests for retry with attachment operations."""

    @responses.activate
    @patch("time.sleep")
    def test_attachment_download_retry(self, mock_sleep, config):
        """Should retry attachment download on transient errors."""
        client = JiraClient(config, max_retries=2, retry_backoff=0.1)

        # Metadata call succeeds
        responses.add(
            responses.GET,
            "https://jira.example.com/rest/api/2/attachment/123",
            json={
                "id": "123",
                "filename": "test.txt",
                "size": 10,
                "content": "https://jira.example.com/secure/attachment/123/test.txt",
            },
            status=200,
        )
        # First download fails with 500
        responses.add(
            responses.GET,
            "https://jira.example.com/secure/attachment/123/test.txt",
            status=500,
        )
        # Second download succeeds
        responses.add(
            responses.GET,
            "https://jira.example.com/secure/attachment/123/test.txt",
            body=b"test content",
            status=200,
        )

        content, metadata = client.get_attachment_content("123")
        assert content == b"test content"
        assert len(responses.calls) == 3  # metadata + 2 download attempts

    @responses.activate
    @patch("time.sleep")
    def test_add_watcher_retry(self, mock_sleep, config):
        """Should retry add_watcher on transient errors."""
        client = JiraClient(config, max_retries=2, retry_backoff=0.1)

        # First call is rate limited
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/watchers",
            status=429,
        )
        # Second call succeeds
        responses.add(
            responses.POST,
            "https://jira.example.com/rest/api/2/issue/PROJ-123/watchers",
            status=204,
        )

        result = client.add_watcher("PROJ-123", "jdoe")
        assert result == {}
        assert len(responses.calls) == 2


APACHE_400 = (
    '<!DOCTYPE HTML PUBLIC "-//IETF//DTD HTML 2.0//EN">\n<html><head>\n'
    "<title>400 400</title>\n</head><body>\n<h1>400</h1>\n"
    "<p>Your browser sent a request that this server could not understand."
    "<br />\n</p>\n</body></html>\n"
)


class TestHtmlErrorPages:
    """A front end that answers with its own HTML error page in place of
    Jira's JSON error is reported by status and server, not quoted."""

    @responses.activate
    def test_html_400_is_not_quoted(self, client):
        responses.add(
            responses.GET, "https://jira.example.com/rest/api/2/issue/PROJ-1",
            body=APACHE_400, status=400, content_type="text/html",
        )
        with pytest.raises(InvalidInputError) as exc_info:
            client.get_issue("PROJ-1")
        message = exc_info.value.message
        assert "<" not in message
        assert "HTTP 400 from https://jira.example.com" in message

    @responses.activate
    def test_html_without_content_type_is_recognised(self, client):
        responses.add(
            responses.GET, "https://jira.example.com/rest/api/2/issue/PROJ-1",
            body=APACHE_400, status=400, content_type="text/plain",
        )
        with pytest.raises(InvalidInputError) as exc_info:
            client.get_issue("PROJ-1")
        assert "DOCTYPE" not in exc_info.value.message

    @responses.activate
    def test_html_server_error_is_not_quoted(self, config):
        client = JiraClient(config, max_retries=0)
        responses.add(
            responses.GET, "https://jira.example.com/rest/api/2/issue/PROJ-1",
            body="<html><body><h1>502 Bad Gateway</h1></body></html>",
            status=502, content_type="text/html",
        )
        with pytest.raises(JiraToolError) as exc_info:
            client.get_issue("PROJ-1")
        assert "<h1>" not in exc_info.value.message
        assert "HTTP 502 from https://jira.example.com" in exc_info.value.message


class TestSearchRejected:
    SEARCH = "https://jira.example.com/rest/api/2/search"
    PROJECT = "https://jira.example.com/rest/api/2/project/"

    @responses.activate
    def test_html_400_names_the_missing_project(self, client):
        responses.add(responses.POST, self.SEARCH, body=APACHE_400,
                      status=400, content_type="text/html")
        responses.add(responses.GET, self.PROJECT + "EX",
                      json={"errorMessages": ["No project"]}, status=404)
        with pytest.raises(InvalidInputError) as exc_info:
            client.search_issues('project = EX AND text ~ "conf-sanity"')
        err = exc_info.value
        assert err.code == ErrorCode.INVALID_JQL
        assert err.exit_code == 4
        assert err.message == (
            "JQL rejected by https://jira.example.com (HTTP 400): project EX "
            "does not exist there, or this account cannot see it"
        )
        assert err.details["missing_projects"] == ["EX"]

    @responses.activate
    def test_only_the_missing_projects_are_named(self, client):
        responses.add(responses.POST, self.SEARCH, body=APACHE_400,
                      status=400, content_type="text/html")
        responses.add(responses.GET, self.PROJECT + "LU",
                      json={"key": "LU"}, status=200)
        responses.add(responses.GET, self.PROJECT + "EX", status=404)
        responses.add(responses.GET, self.PROJECT + "ZZ", status=404)
        with pytest.raises(InvalidInputError) as exc_info:
            client.search_issues("Project IN (LU, \"EX\", ZZ) ORDER BY key")
        assert exc_info.value.details["missing_projects"] == ["EX", "ZZ"]
        assert "projects EX, ZZ do not exist" in exc_info.value.message

    @responses.activate
    def test_html_400_with_known_projects_says_the_server_gave_no_reason(
        self, client
    ):
        responses.add(responses.POST, self.SEARCH, body=APACHE_400,
                      status=400, content_type="text/html")
        responses.add(responses.GET, self.PROJECT + "LU",
                      json={"key": "LU"}, status=200)
        with pytest.raises(InvalidInputError) as exc_info:
            client.search_issues("project = LU AND nosuchfield = 1")
        message = exc_info.value.message
        assert message.startswith("JQL rejected by https://jira.example.com")
        assert "did not say why" in message

    @responses.activate
    def test_jira_reason_is_kept_and_nothing_else_is_asked(self, client):
        responses.add(
            responses.POST, self.SEARCH,
            json={"errorMessages": [
                "The value 'EX' does not exist for the field 'project'."
            ]},
            status=400,
        )
        with pytest.raises(InvalidInputError) as exc_info:
            client.search_issues("project = EX")
        assert exc_info.value.code == ErrorCode.INVALID_JQL
        assert exc_info.value.message == (
            "JQL rejected by https://jira.example.com (HTTP 400): "
            "The value 'EX' does not exist for the field 'project'."
        )
        assert len(responses.calls) == 1


class TestSearchRejectedCli:
    def test_search_400_is_reported_as_json(self, monkeypatch, tmp_path):
        from click.testing import CliRunner

        from jira_tool.cli import main

        monkeypatch.setenv("JIRA_SERVER", "https://jira.example.com")
        monkeypatch.setenv("JIRA_TOKEN", "t")
        monkeypatch.delenv("JIRA_CLOUD_PROJECTS", raising=False)
        monkeypatch.delenv("JIRA_TOOL_CONFIG", raising=False)
        with responses.RequestsMock() as rsps:
            rsps.add(responses.POST, TestSearchRejected.SEARCH,
                     body=APACHE_400, status=400, content_type="text/html")
            rsps.add(responses.GET, TestSearchRejected.PROJECT + "EX",
                     status=404)
            result = CliRunner().invoke(main, [
                "--config", str(tmp_path / "none.json"), "search", "project = EX",
            ])
        assert result.exit_code == 4, result.output
        out = json.loads(result.output)
        assert out["code"] == "INVALID_JQL"
        assert "project EX does not exist" in out["message"]
        assert "DOCTYPE" not in result.output


class TestRejectedToken:
    """Jira answers a request with a bad token as anonymous, so reads work
    and a write fails with a 400 that gives no reason."""

    API = "https://jira.example.com/rest/api/2/"

    def _create_400(self, **kwargs):
        kwargs = kwargs or {"body": APACHE_400, "content_type": "text/html"}
        responses.add(responses.POST, self.API + "issue", status=400, **kwargs)

    def _create(self, client):
        return client.create_issue("LU", "Improvement", "summary")

    @responses.activate
    def test_create_400_names_the_rejected_token(self, client):
        self._create_400()
        responses.add(responses.GET, self.API + "myself", body=APACHE_400,
                      status=401, content_type="text/html")
        with pytest.raises(AuthError) as exc_info:
            self._create(client)
        assert "https://jira.example.com rejected the Jira token" in (
            exc_info.value.message)
        assert exc_info.value.http_status == 401
        # The create is not sent again.
        assert [c.request.method for c in responses.calls] == ["POST", "GET"]

    @responses.activate
    def test_create_400_with_a_good_token_is_unchanged(self, client):
        self._create_400()
        responses.add(responses.GET, self.API + "myself",
                      json={"name": "me"}, status=200)
        with pytest.raises(InvalidInputError) as exc_info:
            self._create(client)
        assert "HTTP 400 from https://jira.example.com" in (
            exc_info.value.message)

    @responses.activate
    @pytest.mark.parametrize("status", [403, 404, 500])
    def test_an_inconclusive_check_keeps_the_400(self, config, status):
        client = JiraClient(config, max_retries=0)
        self._create_400()
        responses.add(responses.GET, self.API + "myself", status=status)
        with pytest.raises(InvalidInputError) as exc_info:
            self._create(client)
        assert exc_info.value.http_status == 400

    @responses.activate
    def test_jira_reason_is_kept_and_nothing_else_is_asked(self, client):
        self._create_400(json={"errors": {"issuetype": "is required"}})
        with pytest.raises(InvalidInputError) as exc_info:
            self._create(client)
        assert "issuetype: is required" in exc_info.value.message
        assert len(responses.calls) == 1

    @responses.activate
    def test_a_read_400_does_not_check_the_token(self, client):
        responses.add(responses.GET, self.API + "issue/LU-1", body=APACHE_400,
                      status=400, content_type="text/html")
        with pytest.raises(InvalidInputError):
            client.get_issue("LU-1")
        assert len(responses.calls) == 1

    @responses.activate
    def test_cloud_write_400_does_not_check_the_token(self):
        client = JiraClient(JiraConfig(
            server="https://myorg.atlassian.net", token="t",
            auth_type="basic", email="u@example.com", cloud_id="site"))
        responses.add(responses.POST,
                      "https://myorg.atlassian.net/rest/api/3/issue",
                      body=APACHE_400, status=400, content_type="text/html")
        with pytest.raises(InvalidInputError):
            self._create(client)
        assert len(responses.calls) == 1


class TestAffectsVersions:
    """The affects versions are the issue's "versions" field."""

    @responses.activate
    @pytest.mark.parametrize("method,body", [
        ("set_affects_versions", {"fields": {"versions": [{"name": "Lustre 2.17.0"}]}}),
        ("add_affects_versions", {"update": {"versions": [{"add": {"name": "Lustre 2.17.0"}}]}}),
        ("remove_affects_versions", {"update": {"versions": [{"remove": {"name": "Lustre 2.17.0"}}]}}),
    ])
    def test_body(self, client, method, body):
        responses.add(responses.PUT, "https://jira.example.com/rest/api/2/issue/LU-1", status=204)
        getattr(client, method)("LU-1", ["Lustre 2.17.0"])
        assert json.loads(responses.calls[0].request.body) == body
