"""GERRIT_USER and GERRIT_PASS go only to the server they were set for.

The configured server is the origin (scheme, host, port) of GERRIT_URL.
A client for any other origin reads anonymously.  Credentials that the
caller passes go where the caller sends them.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from gerrit_cli import client as client_module
from gerrit_cli.client import GerritCommentsClient

DETAIL = {"_number": 5, "project": "p", "status": "NEW"}


class _Recorder(HTTPServer):
    """A loopback Gerrit that records each request's Authorization."""

    def __init__(self, redirect_to=None):
        self.seen = []
        self.redirect_to = redirect_to
        super().__init__(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}"


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.seen.append((self.path,
                                 self.headers.get("Authorization")))
        if self.server.redirect_to:
            self.send_response(302)
            self.send_header("Location",
                             self.server.redirect_to + "/changes/5")
            self.end_headers()
            return
        body = (")]}'\n" + json.dumps(DETAIL)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@pytest.fixture
def servers(monkeypatch, tmp_path):
    started = []

    def start(redirect_to=None):
        server = _Recorder(redirect_to)
        started.append(server)
        return server

    # requests adds a .netrc login for a redirect target; keep the
    # developer's out of the test.
    netrc = tmp_path / "netrc"
    netrc.touch()
    monkeypatch.setenv("NETRC", str(netrc))
    yield start
    for server in started:
        server.shutdown()
        server.server_close()


def _read(client):
    return client.rest.get("/changes/5")


def test_configured_origin_gets_the_credential(servers, monkeypatch):
    own = servers()
    monkeypatch.setenv("GERRIT_URL", own.url + "/")
    _read(GerritCommentsClient(url=own.url))
    assert own.seen[0][1] is not None
    assert own.seen[0][1].startswith("Basic ")


def test_other_origin_gets_no_credential(servers, monkeypatch):
    own, other = servers(), servers()
    monkeypatch.setenv("GERRIT_URL", own.url)
    client = GerritCommentsClient(url=other.url)
    _read(client)
    assert other.seen == [("/changes/5", None)]
    assert not client.authenticated


def test_redirect_to_another_origin_drops_the_credential(servers,
                                                        monkeypatch):
    other = servers()
    own = servers(redirect_to=other.url)
    monkeypatch.setenv("GERRIT_URL", own.url)
    _read(GerritCommentsClient(url=own.url))
    assert own.seen[0][1] is not None
    assert other.seen and all(auth is None for _, auth in other.seen)


@pytest.mark.parametrize("url", [
    "https://gerrit.example.evil.test",
    "https://evil.test/gerrit.example",
    "https://gerrit.example@evil.test",
    "https://user:pw@gerrit.example",
    "https://gerrit.example:8443",
    "http://gerrit.example",
    "https://gerrit.example:notaport",
    "ftp://gerrit.example",
    "https:///changes",
])
def test_no_credential_for_a_lookalike(monkeypatch, url):
    monkeypatch.setenv("GERRIT_URL", "https://gerrit.example")
    client = GerritCommentsClient(url=url)
    assert not client.authenticated
    assert client.username is None and client.password is None


@pytest.mark.parametrize("url", [
    "https://gerrit.example",
    "https://GERRIT.Example/",
    "https://gerrit.example:443/c/p/+/5",
    "https://gerrit.example/other/path",
])
def test_same_origin_keeps_the_credential(monkeypatch, url):
    monkeypatch.setenv("GERRIT_URL", "https://gerrit.example/gerrit")
    assert GerritCommentsClient(url=url).authenticated


def test_explicit_credentials_go_where_the_caller_says(monkeypatch):
    monkeypatch.setenv("GERRIT_URL", "https://gerrit.example")
    client = GerritCommentsClient(url="https://other.example",
                                  username="u", password="p")
    assert client.authenticated
    assert client.rest.kwargs["auth"] is not None


def test_explicit_user_takes_no_env_password_to_another_origin(
        monkeypatch):
    monkeypatch.setenv("GERRIT_URL", "https://gerrit.example")
    client = GerritCommentsClient(url="https://other.example", username="u")
    assert not client.authenticated


def test_without_gerrit_url_the_default_server_gets_the_credential(
        monkeypatch):
    monkeypatch.delenv("GERRIT_URL")
    default = client_module.DEFAULT_CREDENTIAL_URL
    assert GerritCommentsClient(url=default).authenticated
    assert not GerritCommentsClient(url="https://other.example").authenticated
