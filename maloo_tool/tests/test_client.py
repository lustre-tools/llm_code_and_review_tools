"""Unit tests for MalooClient methods.

All HTTP calls are mocked via unittest.mock patches on requests.Session.
"""

from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import pytest
import requests

from maloo_tool.client import (
    GerritLookupError,
    MalooClient,
    get_patchset_revisions,
)
from maloo_tool.config import MalooConfig
from maloo_tool.errors import InvalidInputError


@pytest.fixture
def config():
    """Create test config."""
    return MalooConfig(
        base_url="https://testing.example.com",
        username="testuser",
        password="testpass",
    )


@pytest.fixture
def client(config):
    """Create test client with mocked session."""
    c = MalooClient(config)
    c.session = MagicMock(spec=requests.Session)
    return c


def _mock_response(json_data=None, status_code=200, text="", content=b"",
                   headers=None, raise_for_status=None, url=None,
                   history=None):
    """Create a mock requests.Response."""
    resp = MagicMock(spec=requests.Response)
    resp.status_code = status_code
    resp.text = text
    resp.content = content
    resp.headers = headers or {}
    if url is not None:
        resp.url = url
    if history is not None:
        resp.history = history
    if json_data is not None:
        resp.json.return_value = json_data
    if raise_for_status:
        resp.raise_for_status.side_effect = raise_for_status
    else:
        resp.raise_for_status.return_value = None
    return resp


# ---------------------------------------------------------------------------
# Client initialization
# ---------------------------------------------------------------------------

class TestClientInit:
    def test_creation(self, config):
        client = MalooClient(config)
        assert client.config is config
        assert client.session.auth == ("testuser", "testpass")

    def test_base_url_trailing_slash_stripped(self):
        config = MalooConfig(
            base_url="https://testing.example.com/",
            username="u", password="p",
        )
        assert config.base_url == "https://testing.example.com"


# ---------------------------------------------------------------------------
# _get (low-level GET helper)
# ---------------------------------------------------------------------------

class TestGet:
    def test_get_returns_list_body(self, client):
        """When API returns a bare list, _get should return it directly."""
        data = [{"id": "a"}, {"id": "b"}]
        client.session.get.return_value = _mock_response(json_data=data)
        result = client._get("test_sessions", {"id": "a"})
        assert result == data
        client.session.get.assert_called_once_with(
            "https://testing.example.com/api/test_sessions",
            params={"id": "a"},
            timeout=(10.0, 60.0),
        )

    def test_get_returns_data_field(self, client):
        """When API returns {data: [...]}, _get should unwrap it."""
        data = [{"id": "x"}]
        client.session.get.return_value = _mock_response(
            json_data={"data": data, "total": 1}
        )
        result = client._get("test_sets")
        assert result == data

    def test_get_empty_data_field(self, client):
        """When API returns {data: []}, _get should return empty list."""
        client.session.get.return_value = _mock_response(
            json_data={"data": []}
        )
        result = client._get("test_sessions")
        assert result == []

    def test_get_raises_on_http_error(self, client):
        """_get should propagate HTTP errors."""
        client.session.get.return_value = _mock_response(
            status_code=401,
            raise_for_status=requests.exceptions.HTTPError("401 Unauthorized"),
        )
        with pytest.raises(requests.exceptions.HTTPError):
            client._get("test_sessions")

    def test_get_network_error(self, client):
        """_get should propagate network errors."""
        client.session.get.side_effect = requests.exceptions.ConnectionError(
            "Connection refused"
        )
        with pytest.raises(requests.exceptions.ConnectionError):
            client._get("test_sessions")

    def test_get_timeout(self, client):
        """_get should propagate timeout errors."""
        client.session.get.side_effect = requests.exceptions.Timeout(
            "Read timed out"
        )
        with pytest.raises(requests.exceptions.Timeout):
            client._get("test_sessions")


# ---------------------------------------------------------------------------
# _get_paginated
# ---------------------------------------------------------------------------

class TestGetPaginated:
    def test_single_page(self, client):
        """A page smaller than the first one ends the walk.

        This asserted that a 50-record page proved the end, on the belief that
        pages hold 200.  They hold 1500, so the test that never fired sent
        every unbounded call to the end of the table.  The size is whatever
        the first page turns out to be, and only a short or empty page after
        it means there is no more.
        """
        page = [{"id": str(i)} for i in range(50)]
        client._get = MagicMock(side_effect=[page, []])
        result = client._get_paginated("test_sessions", {})
        assert len(result) == 50
        assert client._get.call_count == 2
        assert client._get.call_args_list[1][0][1]["offset"] == 50

    def test_page_size_is_not_assumed_to_be_two_hundred(self, client):
        """The server's page is 1500; a full one is never the last."""
        page1 = [{"id": str(i)} for i in range(1500)]
        page2 = [{"id": str(i)} for i in range(1500, 1600)]
        client._get = MagicMock(side_effect=[page1, page2])
        result = client._get_paginated("code_reviews", {})
        assert len(result) == 1600
        assert client._get.call_count == 2
        # Advanced by what was returned, not by a guessed 200, or most of
        # each page is read again and the offset never reaches the end.
        assert client._get.call_args_list[1][0][1]["offset"] == 1500

    def test_a_repeated_page_ends_the_walk(self, client):
        """bug_links with related=true ignores offset: every request returns
        the same three rows, and each looked like a full page of three."""
        page = [{"id": "a"}, {"id": "b"}, {"id": "c"}]
        client._get = MagicMock(return_value=page)
        assert client._get_paginated("bug_links", {"related": "true"}) == page
        assert client._get.call_count == 2

    def test_empty_page_ends_the_walk(self, client):
        client._get = MagicMock(side_effect=[[{"id": "1"}] * 10, []])
        assert len(client._get_paginated("test_sessions", {})) == 10

    def test_multiple_pages(self, client):
        """Should fetch multiple pages until a short page."""
        page1 = [{"id": str(i)} for i in range(200)]
        page2 = [{"id": str(i)} for i in range(200, 350)]
        client._get = MagicMock(side_effect=[page1, page2])
        result = client._get_paginated("test_sessions", {})
        assert len(result) == 350
        assert client._get.call_count == 2
        # Verify offsets were passed (params dict is copied, check via call args)
        first_call_params = client._get.call_args_list[0][0][1]
        second_call_params = client._get.call_args_list[1][0][1]
        assert first_call_params.get("offset") is not None
        assert second_call_params.get("offset") is not None
        # Second call should have offset 200 (after first page of 200)
        assert second_call_params["offset"] == 200

    def test_max_records_limits_results(self, client):
        """max_records should truncate results."""
        page = [{"id": str(i)} for i in range(200)]
        client._get = MagicMock(return_value=page)
        result = client._get_paginated("test_sessions", {}, max_records=50)
        assert len(result) == 50

    def test_max_records_stops_early(self, client):
        """When max_records reached, don't fetch next page."""
        page = [{"id": str(i)} for i in range(200)]
        client._get = MagicMock(return_value=page)
        result = client._get_paginated("test_sessions", {}, max_records=200)
        assert len(result) == 200
        # Should still only make 1 call since first page filled max_records
        assert client._get.call_count == 1

    def test_zero_max_records_means_no_limit(self, client):
        """max_records=0 should fetch all pages."""
        page1 = [{"id": str(i)} for i in range(200)]
        page2 = [{"id": str(i)} for i in range(200, 250)]
        client._get = MagicMock(side_effect=[page1, page2])
        result = client._get_paginated("test_sessions", {}, max_records=0)
        assert len(result) == 250

    def test_preserves_existing_params(self, client):
        """Should not clobber caller-supplied params."""
        client._get = MagicMock(return_value=[])
        client._get_paginated("test_sessions", {"trigger_job": "lustre-master"})
        params = client._get.call_args[0][1]
        assert params["trigger_job"] == "lustre-master"
        assert params["offset"] == 0

    def test_does_not_mutate_original_params(self, client):
        """Should not mutate the original params dict."""
        original = {"trigger_job": "lustre-master"}
        client._get = MagicMock(return_value=[])
        client._get_paginated("test_sessions", original)
        assert "offset" not in original


# ---------------------------------------------------------------------------
# get_session
# ---------------------------------------------------------------------------

class TestGetSession:
    def test_found(self, client):
        session_data = {"id": "abc-123", "test_group": "full"}
        client._get = MagicMock(return_value=[session_data])
        result = client.get_session("abc-123")
        assert result == session_data
        client._get.assert_called_once_with(
            "test_sessions", {"id": "abc-123"}
        )

    def test_not_found(self, client):
        client._get = MagicMock(return_value=[])
        result = client.get_session("nonexistent")
        assert result is None


# ---------------------------------------------------------------------------
# get_sessions
# ---------------------------------------------------------------------------

class TestGetSessions:
    def test_delegates_to_paginated(self, client):
        """get_sessions should delegate to _get_paginated."""
        client._get_paginated = MagicMock(return_value=[{"id": "s1"}])
        params = {"trigger_job": "lustre-master"}
        result = client.get_sessions(params, max_records=10)
        client._get_paginated.assert_called_once_with(
            "test_sessions", params, 10
        )
        assert result == [{"id": "s1"}]


# ---------------------------------------------------------------------------
# find_sessions_by_commit
# ---------------------------------------------------------------------------

class TestFindSessionsByCommit:
    def test_queries_the_commit_column(self, client):
        """A revision is a real column; a change number is not.

        code_reviews carries commit_id and test_session_id, and the project,
        branch and patch number sit inside its ``data`` blob.  The API ignores
        an unknown parameter rather than rejecting it, so the old query by
        review_id matched every row in the table.
        """
        reviews = [
            {"test_session_id": "s1"},
            {"test_session_id": "s2"},
        ]
        client._get_paginated = MagicMock(return_value=reviews)
        client.get_session = MagicMock(
            side_effect=[{"id": "s1"}, {"id": "s2"}]
        )

        result = client.find_sessions_by_commit("A" * 40)
        assert len(result) == 2
        client._get_paginated.assert_called_once_with(
            "code_reviews", {"commit_id": "a" * 40}
        )

    def test_deduplicates_and_orders_sessions(self, client):
        reviews = [{"test_session_id": "s1"}, {"test_session_id": "s1"}]
        client._get_paginated = MagicMock(return_value=reviews)
        client.get_session = MagicMock(return_value={"id": "s1"})

        result = client.find_sessions_by_commit("b" * 40)
        assert len(result) == 1
        client.get_session.assert_called_once_with("s1")

    def test_rows_without_a_session_are_skipped(self, client):
        client._get_paginated = MagicMock(
            return_value=[{"test_session_id": ""}, {}]
        )
        client.get_session = MagicMock()
        assert client.find_sessions_by_commit("c" * 40) == []
        client.get_session.assert_not_called()

    def test_an_empty_commit_is_refused(self, client):
        client._get_paginated = MagicMock()
        with pytest.raises(ValueError):
            client.find_sessions_by_commit("")
        client._get_paginated.assert_not_called()


def _session(sid, build=10, job="lustre-reviews"):
    return {"id": sid, "trigger_job": job, "trigger_build": build,
            "test_group": "review-ldiskfs"}


class FakeSessionApi:
    """Answers _get like the API: one session by id, or a build's list."""

    def __init__(self, sessions, listed=None, list_error=None):
        self.sessions = {s["id"]: s for s in sessions}
        self.listed = listed
        self.list_error = list_error
        self.calls = []

    def __call__(self, endpoint, params=None, **kwargs):
        assert endpoint == "test_sessions"
        self.calls.append(dict(params))
        assert "review_no" not in params
        if "id" in params:
            s = self.sessions.get(params["id"])
            return [s] if s else []
        if self.list_error:
            raise self.list_error
        if self.listed is not None:
            return [self.sessions[i] for i in self.listed]
        return [s for s in self.sessions.values()
                if (s["trigger_job"], s["trigger_build"])
                == (params["trigger_job"], params["trigger_build"])]

    def by_id(self):
        return [c["id"] for c in self.calls if "id" in c]

    def list_reads(self):
        return sum("id" not in c for c in self.calls)


class TestFindSessionsByBuild:
    """The sessions of a commit come from the build's session list, read
    once, and only a session missing from it is read on its own."""

    def find(self, client, api, ids):
        client._get_paginated = MagicMock(
            return_value=[{"test_session_id": i} for i in ids])
        client._get = api
        return client.find_sessions_by_commit("d" * 40)

    def test_one_list_read_for_the_build(self, client):
        sessions = [_session(f"s{i}") for i in range(1, 6)]
        other = _session("s9")  # same build, another commit
        api = FakeSessionApi(sessions + [other])
        found = self.find(client, api, ["s3", "s1", "s2", "s5", "s4"])
        assert found == sessions
        assert api.by_id() == ["s1"]
        assert {"trigger_job": "lustre-reviews",
                "trigger_build": 10} in api.calls
        assert len(api.calls) == 2

    def test_a_session_missing_from_the_list_is_read_alone(self, client):
        sessions = [_session(f"s{i}") for i in range(1, 4)]
        api = FakeSessionApi(sessions, listed=["s1", "s2"])
        assert self.find(client, api, ["s1", "s2", "s3"]) == sessions
        assert api.by_id() == ["s1", "s3"]
        assert api.list_reads() == 1

    def test_a_failed_list_read_falls_back(self, client):
        sessions = [_session(f"s{i}") for i in range(1, 4)]
        api = FakeSessionApi(sessions,
                             list_error=requests.ConnectionError("x"))
        assert self.find(client, api, ["s1", "s2", "s3"]) == sessions
        assert api.by_id() == ["s1", "s2", "s3"]
        assert api.list_reads() == 1

    def test_a_session_without_a_build_is_read_alone(self, client):
        sessions = [{"id": "s1"}, {"id": "s2"}]
        api = FakeSessionApi([])
        api.sessions = {s["id"]: s for s in sessions}
        assert self.find(client, api, ["s1", "s2"]) == sessions
        assert api.by_id() == ["s1", "s2"]

    def test_a_failed_list_read_costs_one_request(self, client):
        """The list read is best effort: no retry, a short timeout."""
        def get(url, params=None, timeout=None):
            if "id" in params:
                return _mock_response(json_data=[_session(params["id"])])
            raise requests.ConnectionError("dropped")

        client.session.get.side_effect = get
        client._get_paginated = MagicMock(
            return_value=[{"test_session_id": i} for i in ("s1", "s2")])
        with patch("maloo_tool.client.time.sleep"):
            found = client.find_sessions_by_commit("d" * 40)
        assert [s["id"] for s in found] == ["s1", "s2"]
        lists = [c for c in client.session.get.call_args_list
                 if "id" not in c.kwargs["params"]]
        assert len(lists) == 1
        assert lists[0].kwargs["timeout"][1] <= 10

    def test_two_builds_read_two_lists(self, client):
        sessions = [_session("s1", 10), _session("s2", 10),
                    _session("s3", 11), _session("s4", 11)]
        api = FakeSessionApi(sessions)
        assert self.find(client, api, ["s1", "s2", "s3", "s4"]) == sessions
        assert api.by_id() == ["s1", "s3"]
        assert api.list_reads() == 2


# ---------------------------------------------------------------------------
# get_patchset_revisions
# ---------------------------------------------------------------------------

CHANGE_JSON = (
    ")]}'\n"
    '{"current_revision": "bbbb", "revisions": '
    '{"aaaa": {"_number": 1}, "bbbb": {"_number": 2}}}'
)


class TestGetPatchsetRevisions:
    """Resolves a change's patchsets to revision SHAs via Gerrit's own
    REST API, so callers don't have to look them up by hand."""

    @pytest.fixture(autouse=True)
    def _no_gerrit_login(self, monkeypatch):
        monkeypatch.setattr("maloo_tool.client._gerrit_auth", lambda: None)

    def _fake_get(self, monkeypatch, response, captured=None):
        def fake_get(url, params, auth, timeout):
            if captured is not None:
                captured.update(url=url, params=params, auth=auth)
            if isinstance(response, Exception):
                raise response
            return response
        monkeypatch.setattr("maloo_tool.client.requests.get", fake_get)

    def test_maps_every_patchset_and_the_current_one(self, monkeypatch):
        captured = {}
        self._fake_get(monkeypatch, Mock(status_code=200, text=CHANGE_JSON),
                       captured)
        assert get_patchset_revisions(64266) == ({1: "aaaa", 2: "bbbb"}, 2)
        assert captured["url"].endswith("/changes/64266")
        assert "/a/" not in captured["url"]
        assert captured["params"] == {"o": "ALL_REVISIONS"}

    def test_authenticates_when_a_login_is_configured(self, monkeypatch):
        """A change in a non-public project 404s to an anonymous read."""
        captured = {}
        monkeypatch.setattr("maloo_tool.client._gerrit_auth",
                            lambda: ("user", "pass"))
        self._fake_get(monkeypatch, Mock(status_code=200, text=CHANGE_JSON),
                       captured)
        get_patchset_revisions(69882)
        assert "/a/changes/69882" in captured["url"]
        assert captured["auth"] == ("user", "pass")

    def test_http_error_says_why(self, monkeypatch):
        self._fake_get(monkeypatch, Mock(status_code=404, text="Not Found"))
        with pytest.raises(GerritLookupError, match="HTTP 404.*no Gerrit login"):
            get_patchset_revisions(999999999)

    def test_network_error_says_why(self, monkeypatch):
        self._fake_get(monkeypatch, requests.exceptions.ConnectionError("boom"))
        with pytest.raises(GerritLookupError, match="boom"):
            get_patchset_revisions(64266)

    def test_malformed_reply_says_why(self, monkeypatch):
        self._fake_get(monkeypatch, Mock(status_code=200, text="{}"))
        with pytest.raises(GerritLookupError, match="no revisions"):
            get_patchset_revisions(64266)


# ---------------------------------------------------------------------------
# get_test_sets / get_test_set
# ---------------------------------------------------------------------------

class TestTestSets:
    def test_get_test_sets(self, client):
        client._get_paginated = MagicMock(return_value=[{"id": "ts1"}])
        result = client.get_test_sets("session-123")
        client._get_paginated.assert_called_once_with(
            "test_sets", {"test_session_id": "session-123"}
        )
        assert result == [{"id": "ts1"}]

    def test_get_test_set_found(self, client):
        client._get = MagicMock(return_value=[{"id": "ts1", "status": "FAIL"}])
        result = client.get_test_set("ts1")
        assert result == {"id": "ts1", "status": "FAIL"}

    def test_get_test_set_not_found(self, client):
        client._get = MagicMock(return_value=[])
        result = client.get_test_set("nonexistent")
        assert result is None


# ---------------------------------------------------------------------------
# get_subtests
# ---------------------------------------------------------------------------

class TestGetSubtests:
    def test_by_test_set(self, client):
        client._get_paginated = MagicMock(return_value=[])
        client.get_subtests(test_set_id="ts1")
        client._get_paginated.assert_called_once_with(
            "sub_tests", {"test_set_id": "ts1"}
        )

    def test_by_session(self, client):
        client._get_paginated = MagicMock(return_value=[])
        client.get_subtests(session_id="s1")
        client._get_paginated.assert_called_once_with(
            "sub_tests", {"test_session_id": "s1"}
        )

    def test_both_params(self, client):
        client._get_paginated = MagicMock(return_value=[])
        client.get_subtests(test_set_id="ts1", session_id="s1")
        params = client._get_paginated.call_args[0][1]
        assert params["test_set_id"] == "ts1"
        assert params["test_session_id"] == "s1"

    def test_no_params(self, client):
        """Should work with no filter params (though unlikely in practice)."""
        client._get_paginated = MagicMock(return_value=[])
        client.get_subtests()
        client._get_paginated.assert_called_once_with("sub_tests", {})


# ---------------------------------------------------------------------------
# Script name resolution
# ---------------------------------------------------------------------------

class TestScriptResolution:
    def test_get_test_set_script_found(self, client):
        client._get = MagicMock(return_value=[{"id": "sc1", "name": "sanity"}])
        result = client.get_test_set_script("sc1")
        assert result == {"id": "sc1", "name": "sanity"}

    def test_get_test_set_script_not_found(self, client):
        client._get = MagicMock(return_value=[])
        result = client.get_test_set_script("nonexistent")
        assert result is None

    def test_get_sub_test_script_found(self, client):
        client._get = MagicMock(return_value=[{"id": "st1", "name": "test_39b"}])
        result = client.get_sub_test_script("st1")
        assert result == {"id": "st1", "name": "test_39b"}

    def test_get_sub_test_script_not_found(self, client):
        client._get = MagicMock(return_value=[])
        result = client.get_sub_test_script("nonexistent")
        assert result is None

    def test_find_test_set_script_id(self, client):
        client._get = MagicMock(return_value=[{"id": "sc1", "name": "sanity"}])
        result = client.find_test_set_script_id("sanity")
        assert result == "sc1"

    def test_find_test_set_script_id_not_found(self, client):
        client._get = MagicMock(return_value=[])
        result = client.find_test_set_script_id("nonexistent")
        assert result is None


# ---------------------------------------------------------------------------
# Batch name resolution
# ---------------------------------------------------------------------------

class TestBatchNameResolution:
    def test_resolve_test_set_names(self, client):
        test_sets = [
            {"id": "ts1", "test_set_script_id": "sc1"},
            {"id": "ts2", "test_set_script_id": "sc2"},
        ]
        script_map = {
            "sc1": {"id": "sc1", "name": "sanity"},
            "sc2": {"id": "sc2", "name": "replay-vbr"},
        }
        client.get_test_set_script = MagicMock(
            side_effect=lambda sid: script_map[sid]
        )
        names = client.resolve_test_set_names(test_sets)
        assert names == {"sc1": "sanity", "sc2": "replay-vbr"}

    def test_resolve_test_set_names_missing_script(self, client):
        """Sets without test_set_script_id should be skipped."""
        test_sets = [
            {"id": "ts1"},  # no test_set_script_id
            {"id": "ts2", "test_set_script_id": "sc2"},
        ]
        client.get_test_set_script = MagicMock(
            return_value={"id": "sc2", "name": "sanity"}
        )
        names = client.resolve_test_set_names(test_sets)
        assert names == {"sc2": "sanity"}
        client.get_test_set_script.assert_called_once()

    def test_resolve_test_set_names_deduplicates(self, client):
        """Same script_id should only be looked up once."""
        test_sets = [
            {"id": "ts1", "test_set_script_id": "sc1"},
            {"id": "ts2", "test_set_script_id": "sc1"},
        ]
        client.get_test_set_script = MagicMock(
            return_value={"id": "sc1", "name": "sanity"}
        )
        names = client.resolve_test_set_names(test_sets)
        assert names == {"sc1": "sanity"}
        client.get_test_set_script.assert_called_once()

    def test_resolve_subtest_names(self, client):
        subtests = [
            {"sub_test_script_id": "st1"},
            {"sub_test_script_id": "st2"},
        ]
        # Use a function for side_effect since set iteration order is non-deterministic
        script_map = {
            "st1": {"id": "st1", "name": "test_1a"},
            "st2": {"id": "st2", "name": "test_1b"},
        }
        client.get_sub_test_script = MagicMock(
            side_effect=lambda sid: script_map[sid]
        )
        names = client.resolve_subtest_names(subtests)
        assert names == {"st1": "test_1a", "st2": "test_1b"}

    def test_resolve_subtest_names_script_not_found(self, client):
        """When get_sub_test_script returns None, skip it."""
        subtests = [{"sub_test_script_id": "st1"}]
        client.get_sub_test_script = MagicMock(return_value=None)
        names = client.resolve_subtest_names(subtests)
        assert names == {}


# ---------------------------------------------------------------------------
# Bug links
# ---------------------------------------------------------------------------

class TestBugLinks:
    def test_get_bug_links(self, client):
        links = [{"bug_upstream_id": "LU-12345", "buggable_id": "ts1"}]
        client._get_paginated = MagicMock(return_value=links)
        result = client.get_bug_links("ts1")
        assert result == links
        client._get_paginated.assert_called_once_with(
            "bug_links", {"buggable_id": "ts1"}
        )

    def test_get_bug_links_with_type(self, client):
        client._get_paginated = MagicMock(return_value=[])
        client.get_bug_links("ts1", buggable_type="TestSet")
        params = client._get_paginated.call_args[0][1]
        assert params["buggable_type"] == "TestSet"

    def test_get_bug_links_related(self, client):
        client._get_paginated = MagicMock(return_value=[])
        client.get_bug_links("ts1", related=True)
        params = client._get_paginated.call_args[0][1]
        assert params["related"] == "true"

    def test_get_session_review(self, client):
        client._get = MagicMock(return_value=[{
            "test_session_id": "s1",
            "commit_id": "f4d6f2",
            "data": '{"branch":"master","patch_no":3,'
                    '"project":"fs/lustre-release","review_no":"69111"}',
        }])
        assert client.get_session_review("s1") == {
            "change": 69111, "patchset": 3, "commit": "f4d6f2",
            "project": "fs/lustre-release", "branch": "master",
        }
        assert client._get.call_args[0] == (
            "code_reviews", {"test_session_id": "s1"})

    def test_get_session_review_none(self, client):
        client._get = MagicMock(return_value=[])
        assert client.get_session_review("s1") is None

    def test_create_bug_link_success(self, client):
        client.session.post.return_value = _mock_response(text="OK")
        result = client.create_bug_link(
            buggable_class="TestSet",
            buggable_id="ts1",
            bug_upstream_id="LU-12345",
        )
        assert result == "OK"
        client.session.post.assert_called_once()
        call_kwargs = client.session.post.call_args
        assert call_kwargs[1]["params"]["buggable_class"] == "TestSet"
        assert call_kwargs[1]["params"]["bug_upstream_id"] == "LU-12345"
        assert call_kwargs[1]["params"]["bug_state"] == "accepted"

    def test_create_bug_link_custom_state(self, client):
        client.session.post.return_value = _mock_response(text="OK")
        client.create_bug_link(
            buggable_class="SubTest",
            buggable_id="st1",
            bug_upstream_id="LU-99999",
            bug_state="pending",
        )
        params = client.session.post.call_args[1]["params"]
        assert params["bug_state"] == "pending"
        assert params["buggable_class"] == "SubTest"

    def test_create_bug_link_error_response(self, client):
        """Should return error text without raising."""
        client.session.post.return_value = _mock_response(
            text="ERROR: duplicate link"
        )
        result = client.create_bug_link(
            buggable_class="TestSet",
            buggable_id="ts1",
            bug_upstream_id="LU-12345",
        )
        assert result == "ERROR: duplicate link"

    def test_create_bug_link_http_error(self, client):
        client.session.post.return_value = _mock_response(
            status_code=500,
            raise_for_status=requests.exceptions.HTTPError("500"),
        )
        with pytest.raises(requests.exceptions.HTTPError):
            client.create_bug_link(
                buggable_class="TestSet",
                buggable_id="ts1",
                bug_upstream_id="LU-12345",
            )


# ---------------------------------------------------------------------------
# get_test_queues
# ---------------------------------------------------------------------------

class TestGetTestQueues:
    def test_delegates_to_paginated(self, client):
        client._get_paginated = MagicMock(return_value=[{"id": "q1"}])
        params = {"review_id": "abc123"}
        result = client.get_test_queues(params, max_records=5)
        client._get_paginated.assert_called_once_with(
            "test_queues", params, 5
        )
        assert result == [{"id": "q1"}]


# ---------------------------------------------------------------------------
# Web login
# ---------------------------------------------------------------------------

class TestWebLogin:
    def test_web_login_extracts_csrf(self, client):
        """_web_login should extract CSRF token and POST credentials."""
        signin_html = (
            '<form action="/sessions">'
            '<input name="authenticity_token" value="csrf-tok-123" />'
            '</form>'
        )
        get_resp = _mock_response(text=signin_html)
        post_resp = _mock_response(text="logged in", status_code=302)

        # client.session needs a cookies attribute for the update call
        client.session.cookies = MagicMock()

        # Need a real Session for web login (it creates a new one)
        with patch("maloo_tool.client.requests.Session") as MockSession:
            web_session = MagicMock()
            MockSession.return_value = web_session
            web_session.get.return_value = get_resp
            web_session.post.return_value = post_resp
            # Reset cached web session
            client._web_session = None

            result = client._web_login()

            web_session.get.assert_called_once()
            web_session.post.assert_called_once()
            post_data = web_session.post.call_args[1]["data"]
            assert post_data["authenticity_token"] == "csrf-tok-123"
            assert post_data["email"] == "testuser"
            assert post_data["password"] == "testpass"

    def test_web_login_caches_session(self, client):
        """Second call should reuse the cached session."""
        cached = MagicMock()
        client._web_session = cached
        result = client._web_login()
        assert result is cached

    def test_web_login_no_csrf_raises(self, client):
        """Should raise RuntimeError if CSRF token not found."""
        with patch("maloo_tool.client.requests.Session") as MockSession:
            web_session = MagicMock()
            MockSession.return_value = web_session
            web_session.get.return_value = _mock_response(text="<html>no token</html>")
            client._web_session = None

            with pytest.raises(RuntimeError, match="CSRF token"):
                client._web_login()

    def test_web_login_custom_form_action(self, client):
        """Should use the form action URL from the HTML."""
        signin_html = (
            '<form action="/custom/login">'
            '<input name="authenticity_token" value="tok" />'
            '</form>'
        )
        client.session.cookies = MagicMock()
        with patch("maloo_tool.client.requests.Session") as MockSession:
            web_session = MagicMock()
            MockSession.return_value = web_session
            web_session.get.return_value = _mock_response(text=signin_html)
            web_session.post.return_value = _mock_response(text="ok", status_code=302)
            client._web_session = None

            client._web_login()
            post_url = web_session.post.call_args[0][0]
            assert post_url == "https://testing.example.com/custom/login"


# ---------------------------------------------------------------------------
# _get_csrf_token
# ---------------------------------------------------------------------------

class TestGetCsrfToken:
    def test_from_hidden_input(self, client):
        html = '<input name="authenticity_token" value="hidden-tok" />'
        web = MagicMock()
        web.get.return_value = _mock_response(text=html)
        token = client._get_csrf_token(web, "session-123")
        assert token == "hidden-tok"

    def test_from_meta_tag(self, client):
        html = '<meta name="csrf-token" content="meta-tok" />'
        web = MagicMock()
        web.get.return_value = _mock_response(text=html)
        token = client._get_csrf_token(web, "session-123")
        assert token == "meta-tok"

    def test_no_token_raises(self, client):
        web = MagicMock()
        web.get.return_value = _mock_response(text="<html>nothing</html>")
        with pytest.raises(RuntimeError, match="CSRF token"):
            client._get_csrf_token(web, "session-123")


# ---------------------------------------------------------------------------
# download_logs
# ---------------------------------------------------------------------------

class TestDownloadLogs:
    def test_success(self, client):
        """Should return raw bytes from download."""
        log_bytes = b"PK\x03\x04fake-zip-content"
        client._web_login = MagicMock()
        client.session.get.return_value = _mock_response(
            content=log_bytes,
            headers={"Content-Type": "application/zip"},
        )
        result = client.download_logs("ts1")
        assert result == log_bytes
        url_called = client.session.get.call_args[0][0]
        assert "/test_sets/ts1/download_logs" in url_called

    def test_html_response_raises(self, client):
        """Should raise if response is HTML (auth failure)."""
        client._web_login = MagicMock()
        client.session.get.return_value = _mock_response(
            content=b"<html>login page</html>",
            headers={"Content-Type": "text/html; charset=utf-8"},
        )
        with pytest.raises(RuntimeError, match="auth"):
            client.download_logs("ts1")

    def test_http_error(self, client):
        """Should propagate HTTP errors."""
        client._web_login = MagicMock()
        client.session.get.return_value = _mock_response(
            status_code=404,
            raise_for_status=requests.exceptions.HTTPError("404"),
        )
        with pytest.raises(requests.exceptions.HTTPError):
            client.download_logs("ts1")


# ---------------------------------------------------------------------------
# web-session renewal on a stale sign-in cookie
# ---------------------------------------------------------------------------

class TestWebSessionRenewal:
    """A long-lived client's web cookie expires with no warning; the
    download paths must detect the sign-in response, renew the session
    and retry once (regression: pr-2026-11-17, Maloo fetches via
    rainshadow failing until restart)."""

    def test_looks_like_signin_detects_final_url(self):
        resp = _mock_response(url="https://testing.example.com/signin")
        assert MalooClient._looks_like_signin(resp) is True

    def test_looks_like_signin_detects_redirect_history(self):
        prev = Mock(headers={"Location": "https://testing.example.com/signin"})
        resp = _mock_response(
            url="https://testing.example.com/test_sets/1", history=[prev]
        )
        assert MalooClient._looks_like_signin(resp) is True

    def test_looks_like_signin_false_for_a_normal_page(self):
        resp = _mock_response(
            url="https://testing.example.com/test_sets/1", history=[]
        )
        assert MalooClient._looks_like_signin(resp) is False

    def test_download_logs_renews_on_stale_html(self, client):
        """A binary download that comes back as HTML means the cookie
        went stale: renew and retry, then return the real archive."""
        client._web_login = MagicMock()
        stale = _mock_response(
            content=b"<html>sign in</html>",
            headers={"Content-Type": "text/html; charset=utf-8"},
        )
        good = _mock_response(
            content=b"PK\x03\x04real-zip",
            headers={"Content-Type": "application/zip"},
        )
        client.session.get.side_effect = [stale, good]
        assert client.download_logs("ts1") == b"PK\x03\x04real-zip"
        assert client.session.get.call_count == 2
        assert client._web_login.call_count == 2

    def test_download_logs_gives_up_after_one_renew(self, client):
        """Still HTML after a single renewal: surface the clear error,
        do not loop."""
        client._web_login = MagicMock()
        stale = _mock_response(
            content=b"<html></html>",
            headers={"Content-Type": "text/html"},
        )
        client.session.get.return_value = stale
        with pytest.raises(RuntimeError, match="auth"):
            client.download_logs("ts1")
        assert client.session.get.call_count == 2
        assert client._web_login.call_count == 2

    def test_download_logs_healthy_does_not_renew(self, client):
        client._web_login = MagicMock()
        client.session.get.return_value = _mock_response(
            content=b"PK\x03\x04zip",
            headers={"Content-Type": "application/zip"},
        )
        assert client.download_logs("ts1") == b"PK\x03\x04zip"
        assert client.session.get.call_count == 1
        assert client._web_login.call_count == 1

    def test_list_test_logs_renews_on_signin_redirect(self, client):
        """list_test_logs serves HTML, so only a sign-in redirect (not
        any HTML body) is treated as stale."""
        client._web_login = MagicMock()
        web = client._web_login.return_value
        stale = _mock_response(
            text="<html>sign in form</html>",
            headers={"Content-Type": "text/html"},
            url="https://testing.example.com/signin",
        )
        page = _mock_response(
            text=('<p>debug_log</p> [ <a '
                  'href="/test_logs/aaaa-bbbb/download"'),
            headers={"Content-Type": "text/html"},
            url="https://testing.example.com/test_sets/ts1",
        )
        web.get.side_effect = [stale, page]
        assert client.list_test_logs("ts1") == [
            {"name": "debug_log", "id": "aaaa-bbbb"}
        ]
        assert web.get.call_count == 2
        assert client._web_login.call_count == 2

    def test_list_session_logs_reads_the_session_page(self, client):
        """The session page lists its "Session logs" as the test set
        page lists its logs (fixture: a real page, cut down)."""
        page_html = (Path(__file__).parent / "fixtures"
                     / "session_logs.html").read_text()
        client._web_login = MagicMock()
        web = client._web_login.return_value
        web.get.return_value = _mock_response(
            text=page_html,
            headers={"Content-Type": "text/html"},
            url="https://testing.example.com/test_sessions/s1",
        )
        assert client.list_session_logs("s1") == [
            {"name": "autotest_auster.log",
             "id": "e58b3081-4dd5-4457-886e-e870dd4f7a30"},
            {"name": "autotest_execution.log",
             "id": "d267c5b4-898e-4973-9718-6730ebb2638a"},
        ]
        assert web.get.call_args.args[0] == (
            "https://testing.example.com/test_sessions/s1")

    def test_download_test_log_renews_on_signin_redirect(self, client):
        client._web_login = MagicMock()
        web = client._web_login.return_value
        stale = _mock_response(
            content=b"<html>sign in</html>",
            headers={"Content-Type": "text/html"},
            url="https://testing.example.com/signin",
        )
        good = _mock_response(content=b"raw-log-bytes")
        web.get.side_effect = [stale, good]
        assert client.download_test_log("log1") == b"raw-log-bytes"
        assert web.get.call_count == 2
        assert client._web_login.call_count == 2

    def test_reset_web_session_clears_merged_cookies(self, config):
        c = MalooClient(config)
        web = requests.Session()
        web.cookies.set(
            "_maloo_session", "abc",
            domain="testing.example.com", path="/",
        )
        c._web_session = web
        c.session.cookies.update(web.cookies)
        c._reset_web_session()
        assert c._web_session is None
        assert "_maloo_session" not in c.session.cookies


# ---------------------------------------------------------------------------
# retest
# ---------------------------------------------------------------------------

class TestRetest:
    def test_success_flash(self, client):
        """Should return flash success message."""
        client._web_login = MagicMock(return_value=MagicMock())
        client._get_csrf_token = MagicMock(return_value="csrf-tok")

        web = client._web_login.return_value
        web.post.return_value = _mock_response(
            text='<div class="flash success">Retest queued successfully</div>'
        )

        result = client.retest("sid-123", option="single", bug_id="LU-19487")
        assert result == "Retest queued successfully"

        post_data = web.post.call_args[1]["data"]
        assert post_data["authenticity_token"] == "csrf-tok"
        assert post_data["retest_option"] == "single"
        assert post_data["bug_id"] == "LU-19487"

    def test_error_flash_raises(self, client):
        """Should raise RuntimeError on error flash."""
        client._web_login = MagicMock(return_value=MagicMock())
        client._get_csrf_token = MagicMock(return_value="csrf-tok")

        web = client._web_login.return_value
        web.post.return_value = _mock_response(
            text='<div class="flash error">Bug ID is required</div>'
        )

        with pytest.raises(RuntimeError, match="Bug ID is required"):
            client.retest("sid-123")

    def test_no_flash_returns_status(self, client):
        """When no flash message found, return HTTP status."""
        client._web_login = MagicMock(return_value=MagicMock())
        client._get_csrf_token = MagicMock(return_value="csrf-tok")

        web = client._web_login.return_value
        resp = _mock_response(text="<html>some page</html>")
        resp.status_code = 200
        web.post.return_value = resp

        result = client.retest("sid-123")
        assert result == "HTTP 200"

    def test_all_option(self, client):
        """Should pass 'all' as retest_option."""
        client._web_login = MagicMock(return_value=MagicMock())
        client._get_csrf_token = MagicMock(return_value="csrf-tok")
        web = client._web_login.return_value
        web.post.return_value = _mock_response(
            text='<div class="flash success">Queued</div>'
        )

        client.retest("sid-123", option="all", bug_id="LU-100")
        post_data = web.post.call_args[1]["data"]
        assert post_data["retest_option"] == "all"


# ---------------------------------------------------------------------------
# prioritize
# ---------------------------------------------------------------------------

QUEUE_PAGE = """<html><head>
<meta name="csrf-param" content="authenticity_token" />
<meta name="csrf-token" content="queue-tok" />
</head><body><table>
<tr><th>Job</th><th>Idx</th></tr>
<tr class="Testing can_hide"> <td class="clickable job">lustre-reviews</td>
 <td class="clickable action abandon" data="lustre-reviews#134303#25">25</td></tr>
<tr class="Queued can_hide"> <td class="clickable job">lustre-reviews</td>
 <td class="clickable action abandon" data="lustre-reviews#134303#24">24</td></tr>
<tr class="Waiting can_hide"> <td class="clickable job">lustre-reviews</td>
 <td class="clickable action priority abandon" data="lustre-reviews#134303#41">41</td></tr>
<tr class="Waiting can_hide"> <td class="clickable job">lustre-reviews</td>
 <td class="clickable action priority abandon" data="lustre-reviews#134303#42">42</td></tr>
</table></body></html>"""


class TestParseQueueRows:
    def test_rows_and_actions(self):
        rows = MalooClient.parse_queue_rows(QUEUE_PAGE)
        assert [r["idx"] for r in rows] == [25, 24, 41, 42]
        assert rows[0] == {
            "key": "lustre-reviews#134303#25", "job": "lustre-reviews",
            "buildno": 134303, "idx": 25, "status": "Testing",
            "actions": ["abandon"],
        }
        assert rows[2]["actions"] == ["abandon", "priority"]
        assert rows[2]["status"] == "Waiting"

    def test_row_without_idx(self):
        page = ('<tr class="Waiting"><td class="clickable action priority" '
                'data="lustre-reviews#134303#">x</td></tr>')
        rows = MalooClient.parse_queue_rows(page)
        assert rows[0]["idx"] is None
        assert rows[0]["actions"] == ["priority"]


class TestPrioritize:
    @pytest.fixture
    def web(self, client):
        web = MagicMock()
        client._web_login = MagicMock(return_value=web)
        web.get.return_value = _mock_response(text=QUEUE_PAGE)
        web.post.return_value = _mock_response(text=" ok ")
        return web

    def test_reads_the_build_queue_page(self, client, web):
        client.prioritize("lustre-reviews", 134303, idx=41, dry_run=True)
        args, kwargs = web.get.call_args
        assert args[0] == "https://testing.example.com/test_queue"
        assert kwargs["params"] == {"jobs": "lustre-reviews",
                                    "builds": 134303,
                                    "commit": "Apply Filter"}

    def test_session(self, client, web):
        result = client.prioritize("lustre-reviews", 134303, idx=41)
        args, kwargs = web.post.call_args
        assert args[0] == "https://testing.example.com/test_queue/actionable"
        assert kwargs["data"] == {
            "kind": "idx", "session": "lustre-reviews#134303#41",
            "call": "prioritize", "authenticity_token": "queue-tok",
        }
        assert kwargs["headers"]["X-CSRF-Token"] == "queue-tok"
        assert result["sent"] is True
        assert result["scope"] == "session"
        assert result["response"] == "ok"
        assert result["statuses"] == {"Testing": 1, "Queued": 1, "Waiting": 2}

    def test_whole_build_uses_a_prioritizable_row(self, client, web):
        result = client.prioritize("lustre-reviews", 134303)
        data = web.post.call_args[1]["data"]
        assert data["kind"] == "all"
        assert data["session"] == "lustre-reviews#134303#41"
        assert result["scope"] == "build"
        assert result["prioritizable"] == 2

    def test_dry_run_sends_nothing(self, client, web):
        result = client.prioritize("lustre-reviews", 134303, idx=42,
                                   dry_run=True)
        web.post.assert_not_called()
        assert result["sent"] is False
        assert result["request"] == {
            "path": "/test_queue/actionable",
            "data": {"kind": "idx", "session": "lustre-reviews#134303#42",
                     "call": "prioritize"},
        }

    def test_not_offered_sends_nothing(self, client, web):
        from maloo_tool.errors import ToolError
        with pytest.raises(ToolError) as exc:
            client.prioritize("lustre-reviews", 134303, idx=25)
        assert exc.value.code == "PRIORITIZE_NOT_OFFERED"
        assert "Testing" in exc.value.message
        web.post.assert_not_called()

    def test_unknown_idx(self, client, web):
        from maloo_tool.errors import NotFoundError
        with pytest.raises(NotFoundError) as exc:
            client.prioritize("lustre-reviews", 134303, idx=999)
        assert exc.value.code == "QUEUE_ENTRY_NOT_FOUND"
        web.post.assert_not_called()

    def test_other_build_rows_ignored(self, client, web):
        from maloo_tool.errors import NotFoundError
        with pytest.raises(NotFoundError):
            client.prioritize("lustre-reviews", 99999)
        web.post.assert_not_called()

    def test_build_with_nothing_offered(self, client, web):
        from maloo_tool.errors import ToolError
        web.get.return_value = _mock_response(
            text=QUEUE_PAGE.replace("action priority abandon",
                                    "action abandon"))
        with pytest.raises(ToolError) as exc:
            client.prioritize("lustre-reviews", 134303)
        assert exc.value.code == "PRIORITIZE_NOT_OFFERED"
        assert "lack the prioritize permission" in exc.value.message
        web.post.assert_not_called()

    def test_missing_csrf_token(self, client, web):
        web.get.return_value = _mock_response(
            text=QUEUE_PAGE.replace('name="csrf-token"', 'name="other"'))
        with pytest.raises(RuntimeError, match="CSRF"):
            client.prioritize("lustre-reviews", 134303, idx=41)
        web.post.assert_not_called()

    def test_http_error_raises(self, client, web):
        web.post.return_value = _mock_response(
            status_code=422,
            raise_for_status=requests.exceptions.HTTPError("422"))
        with pytest.raises(requests.exceptions.HTTPError):
            client.prioritize("lustre-reviews", 134303, idx=41)


class TestAbandon:
    @pytest.fixture
    def web(self, client):
        web = MagicMock()
        client._web_login = MagicMock(return_value=web)
        web.get.return_value = _mock_response(text=QUEUE_PAGE)
        web.post.return_value = _mock_response(text="")
        return web

    def test_running_session(self, client, web):
        result = client.abandon("lustre-reviews", 134303, idx=25)
        args, kwargs = web.post.call_args
        assert args[0] == "https://testing.example.com/test_queue/actionable"
        assert kwargs["data"] == {
            "kind": "idx", "session": "lustre-reviews#134303#25",
            "call": "abandon", "authenticity_token": "queue-tok",
        }
        assert result["sent"] is True
        assert result["abandonable"] == 4

    def test_whole_build(self, client, web):
        result = client.abandon("lustre-reviews", 134303)
        data = web.post.call_args[1]["data"]
        assert data == {"kind": "all", "session": "lustre-reviews#134303#25",
                        "call": "abandon",
                        "authenticity_token": "queue-tok"}
        assert result["scope"] == "build"

    def test_dry_run_sends_nothing(self, client, web):
        result = client.abandon("lustre-reviews", 134303, dry_run=True)
        web.post.assert_not_called()
        assert result["request"]["data"]["call"] == "abandon"

    def test_not_offered_sends_nothing(self, client, web):
        from maloo_tool.errors import ToolError
        web.get.return_value = _mock_response(
            text=QUEUE_PAGE.replace(" abandon\"", "\""))
        with pytest.raises(ToolError) as exc:
            client.abandon("lustre-reviews", 134303, idx=41)
        assert exc.value.code == "ABANDON_NOT_OFFERED"
        assert "lack the abandon permission" in exc.value.message
        web.post.assert_not_called()


# ---------------------------------------------------------------------------
# request_tests
# ---------------------------------------------------------------------------

RELATED_PAGE = """<html><head>
<meta name="csrf-param" content="authenticity_token" />
<meta name="csrf-token" content="related-tok" />
</head><body></body></html>"""

TP_LINE = ("Test-Parameters: testgroup=review-dne-selinux-ssk-part-2 "
           "testlist=sanity-sec")


class TestTpRequestLines:
    def test_prefix_added_and_kept(self):
        lines = MalooClient.tp_request_lines(
            ["testlist=sanity", "test-parameters:  testlist=sanityn"])
        assert lines == ["Test-Parameters: testlist=sanity",
                         "Test-Parameters: testlist=sanityn"]

    def test_entry_with_several_lines(self):
        lines = MalooClient.tp_request_lines(
            ["Test-Parameters: testlist=sanity\n\n  testlist=sanityn  \n"])
        assert lines == ["Test-Parameters: testlist=sanity",
                         "Test-Parameters: testlist=sanityn"]

    def test_optional_adds_signofftest_false(self):
        lines = MalooClient.tp_request_lines(
            ["testlist=sanity", "testlist=sanityn signofftest=true"],
            optional=True)
        assert lines == [
            "Test-Parameters: testlist=sanity signofftest=false",
            "Test-Parameters: testlist=sanityn signofftest=true",
        ]

    @pytest.mark.parametrize("attr", [
        "optional", "trivial", "forjanitoronly", "forbuildonly",
        "fortestonly", "ignore", "Optional",
    ])
    def test_refused_attributes(self, attr):
        from maloo_tool.errors import InvalidInputError
        with pytest.raises(InvalidInputError) as exc:
            MalooClient.tp_request_lines([f"{attr} testlist=sanity"])
        assert exc.value.exit_code == 4
        assert attr in exc.value.message

    @pytest.mark.parametrize("params", [[], ["", "  \n"], ["Test-Parameters:"]])
    def test_no_line(self, params):
        from maloo_tool.errors import InvalidInputError
        with pytest.raises(InvalidInputError, match="No Test-Parameters"):
            MalooClient.tp_request_lines(params)


class TestRequestTests:
    @pytest.fixture
    def web(self, client):
        web = MagicMock()
        client._web_login = MagicMock(return_value=web)
        web.get.return_value = _mock_response(text=RELATED_PAGE)
        web.post.return_value = _mock_response(
            text="Build 134964 Test-Parameter retest successful")
        return web

    def test_posts_what_the_page_posts(self, client, web):
        result = client.request_tests("lustre-reviews", 134964,
                                      [TP_LINE, "Test-Parameters: x=1"])
        assert web.get.call_args[0][0] == (
            "https://testing.example.com/test_sessions/related")
        args, kwargs = web.post.call_args
        assert args[0] == (
            "https://testing.example.com/test_sessions/related_retest")
        assert kwargs["data"] == {
            "job": "lustre-reviews", "build": 134964,
            "name": "Test-Parameter", "tp": f"{TP_LINE}\nTest-Parameters: x=1",
        }
        assert kwargs["headers"]["X-CSRF-Token"] == "related-tok"
        assert result["sent"] is True
        assert result["response"] == (
            "Build 134964 Test-Parameter retest successful")

    def test_dry_run_sends_nothing(self, client, web):
        result = client.request_tests("lustre-reviews", 134964, [TP_LINE],
                                      dry_run=True)
        client._web_login.assert_not_called()
        web.post.assert_not_called()
        assert result["sent"] is False
        assert result["request"]["path"] == "/test_sessions/related_retest"
        assert result["request"]["data"]["tp"] == TP_LINE

    def test_refused_carries_maloos_reason(self, client, web):
        from maloo_tool.errors import ToolError
        web.post.return_value = _mock_response(
            status_code=406,
            text="Looks like lustre-reviews build 1 isn't ready in Jenkins. "
                 "Contact Maloo admin if it is")
        with pytest.raises(ToolError) as exc:
            client.request_tests("lustre-reviews", 1, [TP_LINE])
        assert exc.value.code == "TEST_REQUEST_FAILED"
        assert "isn't ready in Jenkins" in exc.value.message
        assert exc.value.http_status == 406

    def test_missing_csrf_token(self, client, web):
        web.get.return_value = _mock_response(text="<html></html>")
        with pytest.raises(RuntimeError, match="CSRF"):
            client.request_tests("lustre-reviews", 134964, [TP_LINE])
        web.post.assert_not_called()

    def test_server_error_raises(self, client, web):
        web.post.return_value = _mock_response(
            status_code=500,
            raise_for_status=requests.exceptions.HTTPError("500"))
        with pytest.raises(requests.exceptions.HTTPError):
            client.request_tests("lustre-reviews", 134964, [TP_LINE])


# ---------------------------------------------------------------------------
# raise_bug
# ---------------------------------------------------------------------------

SUBTEST_FORM = (
    '<textarea name="summary">sanity test_1: &lt;&lt;add short description '
    'here&gt;&gt;</textarea>'
    '<textarea name="description">Run: https://x/test_sets/1\n'
    'test_1 failed with the following error:\nboom &amp; bang\n\n'
    '&lt;&lt;Please provide additional information about the failure '
    'here&gt;&gt;\n</textarea>'
)
ATTRS_FORM = (
    '<script>const JIRA_ATTRS = {"PROJ":{"versions":{'
    '"2.0.0":{"released":false,"archived":false},'
    '"1.0.0":{"released":true,"archived":false}},'
    '"components":{"Core":{},"QA":{}}}};\n</script>'
    '<select name="project" id="project"><option value="" label=" ">'
    '</option><option value="PROJ">PROJ</option>'
    '<option value="LU">LU</option></select>'
) + SUBTEST_FORM
GOOD = {"summary": "sanity test_1: boom", "description": "Triage notes."}
ATTRS_GOOD = {**GOOD, "project": "PROJ", "version": "2.0.0",
           "component": "Core"}


class TestRaiseBug:
    def _setup_raise_bug(self, client, form_html, result_html="",
                         before=(), after=("LU-99999",)):
        """Helper to set up raise_bug mocks.

        BEFORE and AFTER are the tickets linked to the target before
        and after the submit.
        """
        client._web_login = MagicMock(return_value=MagicMock())
        web = client._web_login.return_value
        web.get.side_effect = [
            _mock_response(text=form_html),   # GET form
            _mock_response(text=result_html),  # GET submit
        ]
        client.get_bug_links = MagicMock(side_effect=[
            [{"jira": t} for t in before],
            [{"jira": t} for t in after],
        ])
        return web

    def _params(self, web):
        return web.get.call_args_list[1][1]["params"]

    def test_success_with_ticket(self, client):
        result_html = (
            '<a href="https://jira.whamcloud.com/browse/LU-99999">LU-99999</a>')
        web = self._setup_raise_bug(client, SUBTEST_FORM, result_html)
        result = client.raise_bug(buggable_id="st1", **GOOD)
        assert result["ticket"] == "LU-99999"
        assert result["url"] == "https://jira.whamcloud.com/browse/LU-99999"
        assert self._params(web)["summary"] == "sanity test_1: boom"

    def test_description_replaces_placeholder(self, client):
        web = self._setup_raise_bug(client, SUBTEST_FORM)
        client.raise_bug(buggable_id="st1", **GOOD)
        desc = self._params(web)["description"]
        assert desc.startswith("Run: https://x/test_sets/1")
        assert "boom & bang" in desc
        assert desc.endswith("Triage notes.")
        assert "<<" not in desc

    def test_submits_autoassociate_footer(self, client):
        form = (
            '<input type="hidden" name="buggable_id" value="st1" />'
            '<input type="hidden" name="autoassociate" id="autoassociate" '
            'value="\n\nVVVVVVV DO NOT REMOVE LINES BELOW, Added by Maloo '
            'for auto-association VVVVVVV\nsanity test_1 - 0 &lt; 6" '
            'autocomplete="off" />'
        ) + SUBTEST_FORM
        web = self._setup_raise_bug(client, form)
        client.raise_bug(buggable_id="st1", **GOOD)
        params = self._params(web)
        assert params["autoassociate"].endswith(
            "auto-association VVVVVVV\nsanity test_1 - 0 < 6")
        assert params["buggable_id"] == "st1"

    def test_description_appended_without_placeholder(self, client):
        form = '<textarea name="description">Default</textarea>'
        web = self._setup_raise_bug(client, form)
        client.raise_bug(buggable_id="ts1", **GOOD)
        assert self._params(web)["description"] == "Default\n\nTriage notes."

    def test_description_alone_without_default(self, client):
        web = self._setup_raise_bug(client, "<html>no textarea</html>")
        client.raise_bug(buggable_id="ts1", **GOOD)
        assert self._params(web)["description"] == "Triage notes."

    def test_reports_new_link_not_other_tickets_on_page(self, client):
        """The test set page also shows the Gerrit change's ticket."""
        result_html = (
            '<a href="https://jira.whamcloud.com/browse/LU-17902">'
            'jira:LU-17902</a>'
            '<a class="valid" href="https://jira.example.com/browse/'
            'PROJ-7">PROJ-7</a>'
            '<a href="https://jira.whamcloud.com/browse/LU-1">LU-1</a>'
        )
        self._setup_raise_bug(
            client, ATTRS_FORM, result_html,
            before=["LU-1"], after=["LU-1", "PROJ-7"])
        result = client.raise_bug(buggable_id="ts1", **ATTRS_GOOD)
        assert result["ticket"] == "PROJ-7"
        assert result["url"] == "https://jira.example.com/browse/PROJ-7"

    def test_no_new_link_raises(self, client):
        self._setup_raise_bug(client, SUBTEST_FORM, before=["LU-1"],
                              after=["LU-1"])
        with pytest.raises(RuntimeError, match="no new bug link"):
            client.raise_bug(buggable_id="st1", **GOOD)

    def test_error_flash_raises(self, client):
        result_html = '<div class="flash error">JIRA connection failed</div>'
        self._setup_raise_bug(client, SUBTEST_FORM, result_html)
        with pytest.raises(RuntimeError, match="JIRA connection failed"):
            client.raise_bug(buggable_id="st1", **GOOD)

    def test_attrs_project_sends_component_and_version(self, client):
        web = self._setup_raise_bug(client, ATTRS_FORM)
        client.raise_bug(buggable_id="st1", **ATTRS_GOOD)
        params = self._params(web)
        assert params["component"] == "Core"
        assert params["version"] == "2.0.0"

    def test_every_missing_value_named_at_once(self, client):
        """An agent must not fix one value only to hit the next."""
        web = self._setup_raise_bug(client, ATTRS_FORM)
        with pytest.raises(InvalidInputError) as exc:
            client.raise_bug(buggable_id="st1", project="PROJ")
        msg = exc.value.message
        for opt in ("--summary", "--description", "--version", "--component"):
            assert opt in msg
        assert "sanity test_1: <@@@@@@ FAIL message>" in msg
        assert "2.0.0" in msg and "Core" in msg
        assert web.get.call_count == 1

    @pytest.mark.parametrize("kwargs, match", [
        ({"version": ""}, "--version is required"),
        ({"component": ""}, "--component is required"),
        ({"version": "9.9"}, "'9.9' is not a PROJ version"),
        ({"component": "Bogus"}, "'Bogus' is not a PROJ component"),
        ({"summary": " "}, "--summary is required"),
    ])
    def test_attrs_bad_value_refused_before_submit(self, client, kwargs, match):
        web = self._setup_raise_bug(client, ATTRS_FORM)
        with pytest.raises(InvalidInputError, match=match):
            client.raise_bug(buggable_id="st1", **{**ATTRS_GOOD, **kwargs})
        assert web.get.call_count == 1

    def test_lu_sends_no_attrs_and_refuses_them(self, client):
        web = self._setup_raise_bug(client, ATTRS_FORM)
        client.raise_bug(buggable_id="st1", project="LU", **GOOD)
        params = self._params(web)
        assert "version" not in params and "component" not in params
        self._setup_raise_bug(client, ATTRS_FORM)
        with pytest.raises(InvalidInputError, match="not taken by project LU"):
            client.raise_bug(buggable_id="st1", project="LU", version="x",
                             **GOOD)

    def test_test_set_summary_example(self, client):
        form = '<textarea name="summary">sanity: &lt;&lt;x&gt;&gt;</textarea>'
        self._setup_raise_bug(client, form)
        with pytest.raises(InvalidInputError,
                           match="'sanity test_<n>: <@@@@@@ FAIL message>'"):
            client.raise_bug(buggable_id="ts1", description="d")

    def test_unknown_project_refused(self, client):
        self._setup_raise_bug(client, ATTRS_FORM)
        with pytest.raises(InvalidInputError, match="Choices: PROJ, LU"):
            client.raise_bug(buggable_id="st1", project="NOPE", **GOOD)


# ---------------------------------------------------------------------------
# get_test_history
# ---------------------------------------------------------------------------

class TestGetTestHistory:
    def test_basic_history(self, client):
        """Should find matching subtests across sessions."""
        sessions = [
            {"id": "s1", "submission": "2026-01-10T00:00:00Z", "test_host": "h1", "test_name": "test1"},
        ]
        test_sets = [{"id": "ts1", "test_set_script_id": "sc1"}]
        subtests = [
            {"sub_test_script_id": "st1", "status": "FAIL", "error": "err", "duration": 30},
            {"sub_test_script_id": "st2", "status": "PASS", "error": "", "duration": 10},
        ]

        script_map = {
            "st1": {"id": "st1", "name": "test_39b"},
            "st2": {"id": "st2", "name": "test_40a"},
        }

        client.get_sessions = MagicMock(return_value=sessions)
        client.get_test_sets = MagicMock(return_value=test_sets)
        client.get_test_set_script = MagicMock(return_value={"id": "sc1", "name": "sanity"})
        client.get_subtests = MagicMock(return_value=subtests)
        client.get_sub_test_script = MagicMock(
            side_effect=lambda sid: script_map[sid]
        )

        history, resolved, stats = client.get_test_history(
            test_name="test_39b",
            trigger_job="lustre-master",
            from_date="2026-01-01",
            to_date="2026-01-31",
        )
        assert len(history) == 1
        assert history[0]["status"] == "FAIL"
        assert history[0]["suite"] == "sanity"
        assert resolved == "sanity"

    def test_suite_filter(self, client):
        """A named suite is found via its test sets, not by scanning
        the branch's newest sessions (which may contain none of it)."""
        rows = [
            {"id": "ts1", "test_session_id": "s1",
             "test_set_script_id": "sc1", "submission": "2026-01-10"},
            {"id": "ts2", "test_session_id": "s2",
             "test_set_script_id": "sc1", "submission": "2026-01-09"},
        ]
        client._get = MagicMock(return_value=rows)
        client.find_test_set_script_id = MagicMock(return_value="sc1")
        client.get_sessions = MagicMock(return_value=[])
        client.get_session = MagicMock(side_effect=lambda sid: {
            "id": sid, "submission": "2026-01-10", "test_host": "h1",
            "test_name": "t", "trigger_job": "lustre-master",
        })
        client.get_subtests = MagicMock(return_value=[
            {"sub_test_script_id": "st1", "status": "FAIL",
             "error": "boom", "duration": 5},
        ])
        client.get_sub_test_script = MagicMock(
            return_value={"id": "st1", "name": "test_18e"})

        history, resolved, stats = client.get_test_history(
            test_name="test_18e",
            trigger_job="lustre-master",
            from_date="2026-01-01",
            to_date="2026-01-31",
            suite="sanity-lfsck",
        )
        # went at test_sets directly rather than walking sessions
        client.get_sessions.assert_not_called()
        assert client._get.call_args[0][0] == "test_sets"
        assert client._get.call_args[0][1]["test_set_script_id"] == "sc1"
        assert len(history) == 2
        assert resolved == "sanity-lfsck"
        assert stats["sessions_with_suite"] == 2

    def test_suite_filter_skips_other_branches(self, client):
        """A test set from another branch must not count."""
        rows = [
            {"id": "ts1", "test_session_id": "s1",
             "test_set_script_id": "sc1", "submission": "2026-01-10"},
            {"id": "ts2", "test_session_id": "s2",
             "test_set_script_id": "sc1", "submission": "2026-01-09"},
        ]
        branches = {"s1": "lustre-master", "s2": "lustre-reviews"}
        client._get = MagicMock(return_value=rows)
        client.find_test_set_script_id = MagicMock(return_value="sc1")
        client.get_session = MagicMock(side_effect=lambda sid: {
            "id": sid, "submission": "2026-01-10", "test_host": "h",
            "test_name": "t", "trigger_job": branches[sid],
        })
        client.get_subtests = MagicMock(return_value=[
            {"sub_test_script_id": "st1", "status": "PASS",
             "error": "", "duration": 5},
        ])
        client.get_sub_test_script = MagicMock(
            return_value={"id": "st1", "name": "test_18e"})

        history, _, stats = client.get_test_history(
            test_name="test_18e",
            trigger_job="lustre-master",
            from_date="2026-01-01",
            to_date="2026-01-31",
            suite="sanity-lfsck",
        )
        assert stats["sessions_with_suite"] == 1
        assert len(history) == 1
        assert history[0]["session_id"] == "s1"

    def test_empty_sessions(self, client):
        """No sessions means empty history."""
        client.get_sessions = MagicMock(return_value=[])
        history, resolved, stats = client.get_test_history(
            test_name="test_1a",
            trigger_job="lustre-master",
            from_date="2026-01-01",
            to_date="2026-01-31",
        )
        assert history == []
        assert resolved is None

    def test_history_sorted_by_submission(self, client):
        """Results should be sorted by submission date."""
        sessions = [
            {"id": "s1", "submission": "2026-01-15", "test_host": "h1", "test_name": "t"},
            {"id": "s2", "submission": "2026-01-10", "test_host": "h1", "test_name": "t"},
        ]
        # Each session gets its own test_sets call
        ts_s1 = [{"id": "ts1a", "test_set_script_id": "sc1"}]
        ts_s2 = [{"id": "ts2a", "test_set_script_id": "sc1"}]

        client.get_sessions = MagicMock(return_value=sessions)
        client.get_test_sets = MagicMock(side_effect=[ts_s1, ts_s2])
        client.get_test_set_script = MagicMock(return_value={"id": "sc1", "name": "sanity"})
        client.get_subtests = MagicMock(return_value=[
            {"sub_test_script_id": "st1", "status": "FAIL", "error": "", "duration": 5},
        ])
        client.get_sub_test_script = MagicMock(return_value={"id": "st1", "name": "test_1a"})

        history, _, stats = client.get_test_history(
            test_name="test_1a",
            trigger_job="lustre-master",
            from_date="2026-01-01",
            to_date="2026-01-31",
        )
        assert len(history) == 2
        assert history[0]["submission"] == "2026-01-10"
        assert history[1]["submission"] == "2026-01-15"


# ---------------------------------------------------------------------------
# get_top_failures
# ---------------------------------------------------------------------------

class TestGetTopFailures:
    def test_aggregates_failures(self, client):
        """Should aggregate failures by (suite, test_name)."""
        sessions = [
            {"id": "s1"},
            {"id": "s2"},
        ]
        # Each session has one failed test set
        ts1 = [{"id": "ts1", "test_set_script_id": "sc1", "status": "FAIL"}]
        ts2 = [{"id": "ts2", "test_set_script_id": "sc1", "status": "FAIL"}]

        subtests1 = [
            {"sub_test_script_id": "st1", "status": "FAIL", "error": "err1", "order": 1},
        ]
        subtests2 = [
            {"sub_test_script_id": "st1", "status": "FAIL", "error": "err2", "order": 1},
        ]

        client.get_sessions = MagicMock(return_value=sessions)
        client.get_test_sets = MagicMock(side_effect=[ts1, ts2])
        client.resolve_test_set_names = MagicMock(return_value={"sc1": "sanity"})
        client.get_subtests = MagicMock(side_effect=[subtests1, subtests2])
        client.get_sub_test_script = MagicMock(return_value={"id": "st1", "name": "test_39b"})

        failures, examined, total = client.get_top_failures(
            trigger_job="lustre-master",
            from_date="2026-01-01",
            to_date="2026-01-31",
        )
        assert examined == 2
        assert total == 2
        assert len(failures) == 1
        assert failures[0]["test_name"] == "test_39b"
        assert failures[0]["suite"] == "sanity"
        assert failures[0]["count"] == 2
        assert failures[0]["session_count"] == 2

    def test_empty_sessions(self, client):
        client.get_sessions = MagicMock(return_value=[])
        failures, examined, total = client.get_top_failures(
            trigger_job="lustre-master",
            from_date="2026-01-01",
            to_date="2026-01-31",
        )
        assert failures == []
        assert examined == 0
        assert total == 0

    def test_sorted_by_count_descending(self, client):
        """Failures should be sorted by count descending."""
        sessions = [{"id": "s1"}]
        test_sets = [
            {"id": "ts1", "test_set_script_id": "sc1", "status": "FAIL"},
        ]
        subtests = [
            {"sub_test_script_id": "st1", "status": "FAIL", "error": "", "order": 1},
            {"sub_test_script_id": "st1", "status": "FAIL", "error": "", "order": 2},
            {"sub_test_script_id": "st2", "status": "FAIL", "error": "", "order": 3},
        ]

        script_map = {
            "st1": {"id": "st1", "name": "test_39b"},
            "st2": {"id": "st2", "name": "test_1a"},
        }

        client.get_sessions = MagicMock(return_value=sessions)
        client.get_test_sets = MagicMock(return_value=test_sets)
        client.resolve_test_set_names = MagicMock(return_value={"sc1": "sanity"})
        client.get_subtests = MagicMock(return_value=subtests)
        client.get_sub_test_script = MagicMock(
            side_effect=lambda sid: script_map[sid]
        )

        failures, _, _ = client.get_top_failures(
            trigger_job="lustre-master",
            from_date="2026-01-01",
            to_date="2026-01-31",
        )
        assert failures[0]["test_name"] == "test_39b"
        assert failures[0]["count"] == 2
        assert failures[1]["test_name"] == "test_1a"
        assert failures[1]["count"] == 1

    def test_skips_passing_subtests(self, client):
        """Only FAIL/CRASH/ABORT/TIMEOUT subtests should be aggregated."""
        sessions = [{"id": "s1"}]
        test_sets = [{"id": "ts1", "test_set_script_id": "sc1", "status": "FAIL"}]
        subtests = [
            {"sub_test_script_id": "st1", "status": "PASS", "error": "", "order": 1},
            {"sub_test_script_id": "st2", "status": "SKIP", "error": "", "order": 2},
            {"sub_test_script_id": "st3", "status": "FAIL", "error": "err", "order": 3},
        ]

        script_map = {
            "st1": {"id": "st1", "name": "test_1a"},
            "st2": {"id": "st2", "name": "test_1b"},
            "st3": {"id": "st3", "name": "test_1c"},
        }

        client.get_sessions = MagicMock(return_value=sessions)
        client.get_test_sets = MagicMock(return_value=test_sets)
        client.resolve_test_set_names = MagicMock(return_value={"sc1": "sanity"})
        client.get_subtests = MagicMock(return_value=subtests)
        client.get_sub_test_script = MagicMock(
            side_effect=lambda sid: script_map[sid]
        )

        failures, _, _ = client.get_top_failures(
            trigger_job="lustre-master",
            from_date="2026-01-01",
            to_date="2026-01-31",
        )
        assert len(failures) == 1
        assert failures[0]["test_name"] == "test_1c"


# ---------------------------------------------------------------------------
# Accepting a pending bug link (web UI)
# ---------------------------------------------------------------------------

BUG_PAGE = (
    __import__("pathlib").Path(__file__).parent
    / "fixtures" / "subtest_bug_list.html"
).read_text()
SUBTEST = "ac9e298f-e265-48b9-9921-4246e6c1eddb"
BUG_REF = "7df84e35-d5cd-4763-8b1a-663fc1e043dc"


class TestReviewBugLink:
    @pytest.fixture
    def web(self, client):
        """The signed-in web session, answering the page then the review."""
        web = MagicMock(spec=requests.Session)
        client._web_session = web

        def get(url, **kwargs):
            resp = _mock_response(text=BUG_PAGE if "/sub_tests/" in url else "")
            resp.url = url
            return resp

        web.get.side_effect = get
        return web

    def test_follows_the_accept_link_for_the_ticket(self, client, web):
        ref = client.review_bug_link("SubTest", SUBTEST, "lu-20523")
        assert ref == BUG_REF
        page, review = web.get.call_args_list
        assert page.args[0] == f"https://testing.example.com/sub_tests/{SUBTEST}"
        assert review.args[0] == (
            "https://testing.example.com/buggable_links/validate"
            f"?bug_reference_id={BUG_REF}&buggable_id={SUBTEST}"
            "&valid=Accepted"
        )
        assert review.kwargs["headers"] == {"X-Requested-With": "XMLHttpRequest"}

    def test_a_test_set_is_read_from_its_own_page(self, client, web):
        with pytest.raises(LookupError):
            client.review_bug_link("TestSet", SUBTEST, "LU-20523")
        assert web.get.call_args.args[0].endswith(f"/test_sets/{SUBTEST}")

    def test_a_reviewed_link_has_nothing_to_follow(self, client, web):
        with pytest.raises(LookupError, match="already"):
            client.review_bug_link("SubTest", SUBTEST, "LU-11111")
        assert web.get.call_count == 1

    def test_a_link_on_another_buggable_is_not_followed(self, client, web):
        other = "dddddddd-dddd-dddd-dddd-dddddddddddd"
        with pytest.raises(LookupError):
            client.review_bug_link("SubTest", other, "LU-20523")
        assert web.get.call_count == 1

    def test_a_signin_redirect_is_an_auth_failure(self, client, web):
        def get(url, **kwargs):
            resp = _mock_response(text="<title>Maloo - Sign in</title>")
            resp.url = "https://testing.example.com/signin"
            return resp

        web.get.side_effect = get
        with pytest.raises(PermissionError):
            client.review_bug_link("SubTest", SUBTEST, "LU-20523")


# ---------------------------------------------------------------------------
# test-history default path: failed runs of one test over a date range
# ---------------------------------------------------------------------------

class TestFindSubTestScriptIds:
    def test_all_ids_of_a_name(self, client):
        client._get = MagicMock(return_value=[
            {"id": "sc1", "name": "test_9z", "test_set_script_id": "su1"},
            {"id": "sc2", "name": "test_9z", "test_set_script_id": "su1"},
        ])
        assert client.find_sub_test_script_ids("test_9z", "su1") == [
            "sc1", "sc2"]
        endpoint, params = client._get.call_args[0]
        assert endpoint == "sub_test_scripts"
        assert params["name"] == "test_9z"

    def test_other_names_are_dropped(self, client):
        client._get = MagicMock(return_value=[
            {"id": "sc1", "name": "test_9z", "test_set_script_id": "su1"},
            {"id": "sc2", "name": "test_9zz", "test_set_script_id": "su1"},
        ])
        assert client.find_sub_test_script_ids("test_9z", "su1") == ["sc1"]

    def test_only_scripts_of_the_suite(self, client):
        client._get = MagicMock(return_value=[
            {"id": "sc1", "name": "test_9z", "test_set_script_id": "su1"},
            {"id": "sc2", "name": "test_9z", "test_set_script_id": "su2"},
        ])
        assert client.find_sub_test_script_ids("test_9z", "su1") == ["sc1"]

    def test_name_only_in_other_suites(self, client):
        client._get = MagicMock(return_value=[
            {"id": "sc2", "name": "test_9z", "test_set_script_id": "su2"},
        ])
        assert client.find_sub_test_script_ids("test_9z", "su1") == []

    def test_unknown_name(self, client):
        client._get = MagicMock(return_value=[])
        assert client.find_sub_test_script_ids("test_none", "su1") == []


class TestGetFailedSubtests:
    """Rows come from sub_tests; each is tied to a suite by its test set."""

    SESSIONS = {"ts1": "s1", "ts2": "s2", "ts3": "s3", "ts4": "s4"}
    JOBS = {"s1": "job-x", "s2": "job-y", "s3": "job-x", "s4": "job-x"}

    def _row(self, rid, ts, created, status="FAIL", script="sc1"):
        return {
            "id": rid, "test_set_id": ts, "test_session_id":
            self.SESSIONS[ts], "created_at": created, "status": status,
            "sub_test_script_id": script, "error": f"err {rid}",
        }

    def _wire(self, client, rows_by_key):
        """rows_by_key: (script, status) -> rows.  Records every request."""
        calls = []

        def fake_get(endpoint, params=None):
            calls.append((endpoint, dict(params or {})))
            if endpoint == "sub_tests":
                if params.get("offset"):
                    return []
                return list(rows_by_key.get(
                    (params["sub_test_script_id"], params["status"]), []))
            raise AssertionError(f"unexpected {endpoint}")

        client._get = MagicMock(side_effect=fake_get)
        client.get_test_set = MagicMock()
        client.get_session = MagicMock(side_effect=lambda i: {
            "id": i, "trigger_job": self.JOBS[i],
            "submission": f"2026-11-0{i[1]}T00:00:00.000Z",
            "test_name": f"name-{i}",
        })
        client.get_session_review = MagicMock(return_value=None)
        client.get_bug_links = MagicMock(return_value=[])
        return calls

    def _run(self, client, **kw):
        args = dict(script_ids=["sc1"], statuses=["FAIL"],
                    from_date="2026-10-14", to_date="2026-11-13")
        args.update(kw)
        return client.get_failed_subtests(**args)

    def test_request_parameters(self, client):
        calls = self._wire(client, {})
        self._run(client, script_ids=["sc1", "sc2"],
                  statuses=["FAIL", "CRASH"])
        subs = [p for e, p in calls if e == "sub_tests"]
        assert sorted((p["sub_test_script_id"], p["status"]) for p in subs) \
            == [("sc1", "CRASH"), ("sc1", "FAIL"),
                ("sc2", "CRASH"), ("sc2", "FAIL")]
        for p in subs:
            assert p["from"] == "2026-10-14"
            assert p["to"] == "2026-11-13"

    def test_every_request_has_a_status(self, client):
        calls = self._wire(client, {})
        self._run(client, statuses=["FAIL", "TIMEOUT", "CRASH"])
        subs = [p for e, p in calls if e == "sub_tests"]
        assert len(subs) == 3
        assert all(p.get("status") for p in subs)

    def test_reads_every_page(self, client):
        rows = [self._row(f"r{i}", "ts1", f"2026-11-01T00:00:{i:02d}")
                for i in range(5)]
        calls = []

        def fake_get(endpoint, params=None):
            calls.append(dict(params))
            return rows[params["offset"]:params["offset"] + 3]

        client._get = MagicMock(side_effect=fake_get)
        client.get_session = MagicMock(return_value={"trigger_job": "j"})
        client.get_session_review = MagicMock(return_value=None)
        client.get_bug_links = MagicMock(return_value=[])
        total, entries, _all = self._run(client, limit=10)
        assert total == 5
        assert [c["offset"] for c in calls] == [0, 3]

    def test_newest_first(self, client):
        self._wire(client, {("sc1", "FAIL"): [
            self._row("r1", "ts1", "2026-11-01T00:00:00Z"),
            self._row("r3", "ts3", "2026-11-05T00:00:00Z"),
            self._row("r2", "ts2", "2026-11-03T00:00:00Z"),
        ]})
        total, entries, _all = self._run(client)
        assert total == 3
        assert [e["subtest"]["id"] for e in entries] == ["r3", "r2", "r1"]

    def test_no_test_set_read(self, client):
        calls = self._wire(client, {("sc1", "FAIL"): [
            self._row("r1", "ts1", "2026-11-01T00:00:00Z")]})
        self._run(client)
        assert {e for e, _ in calls} == {"sub_tests"}
        client.get_test_set.assert_not_called()

    def test_no_session_read_without_job_beyond_limit(self, client):
        self._wire(client, {("sc1", "FAIL"): [
            self._row("r1", "ts1", "2026-11-01T00:00:00Z"),
            self._row("r2", "ts2", "2026-11-03T00:00:00Z"),
            self._row("r4", "ts4", "2026-11-04T00:00:00Z"),
        ]})
        self._run(client, limit=1)
        assert client.get_session.call_count == 1

    def test_job_filter(self, client):
        self._wire(client, {("sc1", "FAIL"): [
            self._row("r1", "ts1", "2026-11-01T00:00:00Z"),
            self._row("r2", "ts2", "2026-11-03T00:00:00Z"),
        ]})
        total, entries, _all = self._run(client, job="job-x")
        assert total == 1
        assert entries[0]["subtest"]["id"] == "r1"
        assert entries[0]["session"]["trigger_job"] == "job-x"

    def test_all_jobs_total_is_before_the_job_filter(self, client):
        self._wire(client, {("sc1", "FAIL"): [
            self._row("r1", "ts1", "2026-11-01T00:00:00Z"),
            self._row("r2", "ts2", "2026-11-03T00:00:00Z"),
        ]})
        total, entries, all_jobs = self._run(client, job="job-x")
        assert (total, all_jobs) == (1, 2)

    def test_limit_keeps_total(self, client):
        self._wire(client, {("sc1", "FAIL"): [
            self._row("r1", "ts1", "2026-11-01T00:00:00Z"),
            self._row("r2", "ts2", "2026-11-03T00:00:00Z"),
            self._row("r4", "ts4", "2026-11-04T00:00:00Z"),
        ]})
        total, entries, _all = self._run(client, limit=2)
        assert total == 3
        assert [e["subtest"]["id"] for e in entries] == ["r4", "r2"]
        # review and bug links are read for the shown rows only
        assert client.get_session_review.call_count == 2
        assert client.get_bug_links.call_count == 2

    def test_caches_session(self, client):
        self._wire(client, {
            ("sc1", "FAIL"): [
                self._row("r1", "ts1", "2026-11-01T00:00:00Z"),
                self._row("r2", "ts1", "2026-11-02T00:00:00Z"),
            ],
            ("sc1", "CRASH"): [
                self._row("r5", "ts1", "2026-11-03T00:00:00Z", "CRASH"),
            ],
        })
        self._run(client, statuses=["FAIL", "CRASH"], job="job-x")
        assert client.get_session.call_count == 1
        assert client.get_session_review.call_count == 1

    def test_same_row_from_two_scripts_counts_once(self, client):
        row = self._row("r1", "ts1", "2026-11-01T00:00:00Z")
        self._wire(client, {("sc1", "FAIL"): [row], ("sc2", "FAIL"): [row]})
        total, entries, _all = self._run(client, script_ids=["sc1", "sc2"])
        assert total == 1

    def test_review_and_bugs(self, client):
        self._wire(client, {("sc1", "FAIL"): [
            self._row("r1", "ts1", "2026-11-01T00:00:00Z")]})
        client.get_session_review.return_value = {"change": 7}
        client.get_bug_links.return_value = [{"jira": "LU-12345"}]
        _, [entry], _all = self._run(client)
        assert entry["review"] == {"change": 7}
        assert entry["bug_links"] == [{"jira": "LU-12345"}]
        client.get_bug_links.assert_called_once_with("r1")

    def test_no_failure(self, client):
        self._wire(client, {})
        assert self._run(client) == (0, [], 0)


class TestCountSuiteRuns:
    """The runs of a suite: test_sets, newest first, 3 pages at most."""

    def _rows(self, n, newest="2026-11-13T12:00:00.000Z", step_s=60):
        from datetime import datetime, timedelta
        top = datetime.fromisoformat(newest.replace("Z", "+00:00"))
        return [
            {"id": f"t{i}", "submission":
             (top - timedelta(seconds=i * step_s)).strftime(
                 "%Y-%m-%dT%H:%M:%S.000Z")}
            for i in range(n)
        ]

    def _pages(self, client, rows, page):
        calls = []

        def fake_get(endpoint, params=None, **kw):
            calls.append((endpoint, dict(params), kw))
            off = params["offset"]
            return rows[off:off + page]

        client._get = MagicMock(side_effect=fake_get)
        return calls

    def test_exact_after_an_empty_page(self, client):
        # The page size is learned from the first page, so a page that
        # holds every row is followed by one empty read.
        calls = self._pages(client, self._rows(5), page=10)
        out = client.count_suite_runs("su1", "2026-10-14", "2026-11-13", 30)
        assert out == {"runs": 5, "exact": True, "seen": True}
        assert len(calls) == 2
        endpoint, params, kw = calls[0]
        assert endpoint == "test_sets"
        assert params == {"test_set_script_id": "su1", "from": "2026-10-14",
                          "to": "2026-11-13", "offset": 0}
        assert kw == {"attempts": 1, "read_timeout": 30.0}

    def test_exact_with_two_pages(self, client):
        calls = self._pages(client, self._rows(13), page=10)
        out = client.count_suite_runs("su1", "a", "b", 30)
        assert out == {"runs": 13, "exact": True, "seen": True}
        assert [p["offset"] for _, p, _ in calls] == [0, 10]

    def test_exact_when_the_next_page_is_empty(self, client):
        calls = self._pages(client, self._rows(20), page=10)
        out = client.count_suite_runs("su1", "a", "b", 30)
        assert out == {"runs": 20, "exact": True, "seen": True}
        assert [p["offset"] for _, p, _ in calls] == [0, 10, 20]

    def test_no_row(self, client):
        self._pages(client, [], page=10)
        assert client.count_suite_runs("su1", "a", "b", 30) == {
            "runs": 0, "exact": True, "seen": False}

    def test_estimate_after_three_full_pages(self, client):
        # 30 full rows, one every 2 hours: newest 2026-11-13T12:00,
        # oldest 58 hours earlier: span 58/24 days.  30 / (58/24) * 14
        # = 173.79, which rounds to 174.
        rows = self._rows(31, step_s=7200)
        calls = self._pages(client, rows, page=10)
        out = client.count_suite_runs("su1", "a", "b", 14)
        assert len(calls) == 3
        assert out == {"runs": 174, "exact": False, "seen": True}

    def test_estimate_span_is_at_least_an_hour(self, client):
        rows = [{"id": f"t{i}", "submission": "2026-11-13T12:00:00.000Z"}
                for i in range(30)]
        self._pages(client, rows + rows[:1], page=10)
        out = client.count_suite_runs("su1", "a", "b", 1)
        assert out["runs"] == 30 * 24 and out["exact"] is False

    def test_failed_read_is_none(self, client):
        client._get = MagicMock(
            side_effect=requests.exceptions.ReadTimeout("slow"))
        assert client.count_suite_runs("su1", "a", "b", 30) is None

    def test_never_asks_sub_tests(self, client):
        calls = self._pages(client, self._rows(5), page=10)
        client.count_suite_runs("su1", "a", "b", 30)
        assert {e for e, _, _ in calls} == {"test_sets"}
