"""The backport check sends the Gerrit login only to GERRIT_URL.

A Lustre-change: trailer is text in a commit message, and it can name
any host.  GERRIT_USER and GERRIT_PASS were set for GERRIT_URL only.
"""

import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from lreview import backport

SHA = "a" * 40
OTHER_SHA = "b" * 40


def _detail(sha):
    return {
        "project": "fs/lustre-release", "status": "MERGED",
        "change_id": "I" + "1" * 40, "subject": "upstream fix",
        "current_revision": sha,
        "revisions": {sha: {"_number": 2, "ref": "refs/changes/05/5/2"}},
    }


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.seen.append(self.headers.get("Authorization"))
        body = (")]}'\n" + json.dumps(_detail(self.server.sha))).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@pytest.fixture
def gerrit(tmp_path, monkeypatch):
    """Start loopback Gerrits; each records the Authorization it gets."""
    monkeypatch.setenv("GERRIT_USER", "someone")
    monkeypatch.setenv("GERRIT_PASS", "secret")
    netrc = tmp_path / "netrc"
    netrc.touch()
    monkeypatch.setenv("NETRC", str(netrc))
    monkeypatch.setattr(backport, "_UNREACHABLE", set())
    started = []

    def start(sha):
        server = HTTPServer(("127.0.0.1", 0), _Handler)
        server.seen, server.sha = [], sha
        server.url = f"http://127.0.0.1:{server.server_address[1]}"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        started.append(server)
        return server

    yield start
    for server in started:
        server.shutdown()
        server.server_close()


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path


def test_trailer_on_another_server_gets_no_login(gerrit, repo,
                                                 monkeypatch):
    monkeypatch.setenv("GERRIT_URL", "https://gerrit.example")
    trailer = gerrit(SHA)

    facts = backport.gerrit_facts(
        f"{trailer.url}/c/fs/lustre-release/+/5", repo)

    assert facts.sha == SHA
    assert trailer.seen and trailer.seen == [None] * len(trailer.seen)


def test_login_goes_to_gerrit_url_and_not_to_the_trailer(gerrit, repo,
                                                         monkeypatch):
    """GERRIT_URL is asked first, with the login.  It answers another
    change, so the trailer's server is asked next, without it."""
    configured = gerrit(OTHER_SHA)
    trailer = gerrit(SHA)
    monkeypatch.setenv("GERRIT_URL", configured.url)

    facts = backport.gerrit_facts(
        f"{trailer.url}/c/fs/lustre-release/+/5", repo, commit=SHA)

    assert facts.sha == SHA
    assert configured.seen and all(
        auth and auth.startswith("Basic ") for auth in configured.seen)
    assert trailer.seen and trailer.seen == [None] * len(trailer.seen)
