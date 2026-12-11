"""pw-cli against a fake Patch Watcher: no network."""

import json
from unittest.mock import patch

import pytest
import requests
from click.testing import CliRunner

from pw_cli import cli


PW = "https://patchwatcher.mulberrytree.us"
GERRIT = "https://review.whamcloud.com"
TOKEN = "pwt_" + "t" * 48
BEARER = f"Bearer {TOKEN}"


class FakeResponse:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload
        self.text = "" if payload is None else ")]}'\n" + json.dumps(payload)

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("GERRIT_USER", "alice")
    monkeypatch.setenv("GERRIT_PASS", "secret")
    monkeypatch.setenv("GERRIT_CLI_ENV_FILE", str(tmp_path / "gerrit.env"))
    (tmp_path / "gerrit.env").write_text("")
    monkeypatch.delenv(cli.URL_ENV, raising=False)
    monkeypatch.delenv(cli.TOKEN_ENV, raising=False)
    monkeypatch.delenv("GERRIT_URL", raising=False)
    tokens = tmp_path / "pw-cli" / "tokens.json"
    monkeypatch.setenv(cli.TOKENS_ENV, str(tokens))
    tokens.parent.mkdir()
    tokens.write_text(json.dumps({PW: {"alice": {"token": TOKEN}}}))
    return tokens


def run(*args, answers=None):
    """(exit code, decoded output, the requests made: method, URL, body and
    the login sent, a Gerrit (user, password) or a Patch Watcher Bearer)."""
    sent = []
    answers = list(answers or [])

    def fake(method, url, **kwargs):
        login = kwargs.get("auth") or (kwargs.get("headers") or {}).get("Authorization")
        sent.append((method, url, kwargs.get("json"), login))
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return FakeResponse(*answer)

    with patch.object(cli.requests, "request", side_effect=fake):
        result = CliRunner().invoke(cli.main, list(args))
    return result.exit_code, json.loads(result.output), sent


@pytest.mark.parametrize("value", [
    "69157", " 69157 ",
    "https://review.whamcloud.com/c/fs/lustre-release/+/69157",
    "https://review.whamcloud.com/c/fs/lustre-release/+/69157/3",
    "https://review.whamcloud.com/c/fs/lustre-release/+/69157?usp=email",
    "https://review.whamcloud.com/c/69157",
    "https://review.whamcloud.com/69157",
    "https://review.whamcloud.com/#/c/69157/",
])
def test_change_forms(value):
    assert cli.parse_change(value) == 69157


@pytest.mark.parametrize("value", ["", "0", "LU-123", "abc", "https://example.org/x"])
def test_not_a_change(value):
    with pytest.raises(cli.ToolError) as exc:
        cli.parse_change(value)
    assert exc.value.code == "INVALID_INPUT"


def test_retest_sends_the_token_and_the_level_but_no_password():
    code, out, sent = run("retest", "69157", answers=[(200, {"change": 69157, "level": "retest"})])
    assert code == 0
    assert out == [{"change": 69157, "level": "retest"}]
    assert sent == [(
        "POST", f"{PW}/tagger/v1/changes/69157/watch", {"level": "retest"}, BEARER,
    )]


def _login_answers(*, gerrit_url=GERRIT, account_id=883, finish=None):
    return [
        (200, {"_account_id": 883, "username": "alice"}),
        (200, {"challenge": "c" * 32, "code": "Patch Watcher login 0123abcd",
               "username": "alice", "account_id": account_id, "gerrit_url": gerrit_url}),
        (200, "gone fishing"),
        (200, "Patch Watcher login 0123abcd"),
        finish or (200, {"token": "pwt_" + "n" * 48, "username": "alice",
                         "expires": "2027-03-11T00:00:00+00:00"}),
        (200, "gone fishing"),
    ]


def test_login_proves_the_account_through_gerrit_and_saves_the_token(env):
    code, out, sent = run("login", answers=_login_answers())
    assert code == 0, out
    assert out["username"] == "alice"
    assert [(method, url) for method, url, _, _ in sent] == [
        ("GET", f"{GERRIT}/a/accounts/self"),
        ("POST", f"{PW}/tagger/v1/login/start"),
        ("GET", f"{GERRIT}/a/accounts/self/status"),
        ("PUT", f"{GERRIT}/a/accounts/self/status"),
        ("POST", f"{PW}/tagger/v1/login/finish"),
        ("PUT", f"{GERRIT}/a/accounts/self/status"),
    ]
    # The password goes to Gerrit, and nothing at all to Patch Watcher.
    for _, url, _, login in sent:
        assert login == (("alice", "secret") if url.startswith(GERRIT) else None)
    assert sent[3][2] == {"status": "Patch Watcher login 0123abcd"}
    assert sent[5][2] == {"status": "gone fishing"}
    assert json.loads(env.read_text())[PW]["alice"]["token"] == "pwt_" + "n" * 48
    assert env.stat().st_mode & 0o777 == 0o600


def test_login_puts_the_status_back_when_patch_watcher_refuses(env):
    refused = (409, {"error": {"code": "status_not_set", "message": "no"}})
    code, out, sent = run("login", answers=_login_answers(finish=refused))
    assert code == 1 and out["code"] == "CONFLICT"
    assert sent[-1][0] == "PUT" and sent[-1][2] == {"status": "gone fishing"}
    assert json.loads(env.read_text())[PW]["alice"]["token"] == TOKEN


@pytest.mark.parametrize("answers", [
    _login_answers(gerrit_url="https://evil.example"), _login_answers(account_id=1),
])
def test_login_sets_no_status_for_another_gerrit_or_account(answers):
    code, _, sent = run("login", answers=answers)
    assert code != 0
    assert [method for method, *_ in sent] == ["GET", "POST"]


def test_logout_ends_the_token_and_forgets_it(env):
    code, out, sent = run("logout", "--all", answers=[(200, {"tokens_ended": 3})])
    assert code == 0 and out["tokens_ended"] == 3
    assert sent == [("POST", f"{PW}/tagger/v1/logout", {"all": True}, BEARER)]
    assert json.loads(env.read_text())[PW] == {}


def test_halt_joins_the_reason_and_clear_halt_takes_a_note():
    _, _, sent = run("halt", "69157", "owner", "away", answers=[(200, {"halted": True})])
    assert sent[0][1].endswith("/changes/69157/halt") and sent[0][2] == {"reason": "owner away"}
    _, _, sent = run("clear-halt", "69157", "--note", "back", answers=[(200, {})])
    assert sent[0][1].endswith("/changes/69157/clear-halt") and sent[0][2] == {"note": "back"}


def test_a_refusal_keeps_the_servers_reason():
    refused = {"error": {"code": "not_authorized", "message": "Not authorized: mine only."}}
    code, out, _ = run("stop", "69157", answers=[(403, refused)])
    assert code == 1
    assert out["code"] == "NOT_AUTHORIZED"
    assert out["message"] == "Not authorized: mine only."
    assert out["details"]["server_code"] == "not_authorized"


def test_a_bad_login_is_an_auth_error():
    code, out, _ = run("whoami", answers=[(401, {"error": {"code": "bad_login", "message": "no"}})])
    assert (code, out["code"]) == (2, "AUTH_FAILED")


def test_a_redirect_to_a_login_page_is_named():
    code, out, _ = run("whoami", answers=[(302, None)])
    assert code == 1 and "not open to Gerrit logins" in out["message"]


def test_several_changes_carry_on_past_one_refusal():
    answers = [
        (200, {"change": 1, "level": "shepherd"}),
        (409, {"error": {"code": "out_of_reach", "message": "watched at bigfix"}}),
        (200, {"change": 3, "level": "shepherd"}),
    ]
    code, out, sent = run("shepherd", "1", "2", "3", answers=answers)
    assert code == 1 and len(sent) == 3
    assert out[0]["level"] == "shepherd" and out[2]["level"] == "shepherd"
    assert out[1]["change"] == 2 and out[1]["error"]["code"] == "CONFLICT"


def test_a_login_failure_stops_a_list():
    answers = [(401, {"error": {"code": "bad_login", "message": "no"}})]
    code, out, sent = run("retest", "1", "2", answers=answers)
    assert (code, out["code"], len(sent)) == (2, "AUTH_FAILED", 1)


def test_no_token_is_named_before_anything_is_sent(env):
    env.unlink()
    code, out, sent = run("whoami")
    assert (code, out["code"], sent) == (2, "AUTH_MISSING", [])
    assert "pw-cli login" in out["message"]


def test_the_token_is_chosen_by_gerrit_user(env, monkeypatch):
    env.write_text(json.dumps({PW: {"alice": {"token": TOKEN}, "bob": {"token": "pwt_b"}}}))
    monkeypatch.setenv("GERRIT_USER", "bob")
    _, _, sent = run("whoami", answers=[(200, {})])
    assert sent[0][3] == "Bearer pwt_b"
    monkeypatch.setenv(cli.TOKEN_ENV, "pwt_env")
    _, _, sent = run("whoami", answers=[(200, {})])
    assert sent[0][3] == "Bearer pwt_env"


def test_the_token_goes_only_over_https(monkeypatch):
    monkeypatch.setenv(cli.URL_ENV, "http://192.168.50.112:8080")
    code, out, sent = run("whoami")
    assert (code, out["code"], sent) == (1, "CONFIG_ERROR", [])
    monkeypatch.setenv(cli.URL_ENV, "http://127.0.0.1:8080/")
    monkeypatch.setenv(cli.TOKEN_ENV, TOKEN)
    _, _, sent = run("whoami", answers=[(200, {})])
    assert sent[0][1] == "http://127.0.0.1:8080/tagger/v1/whoami"


def test_network_trouble_is_a_network_error():
    code, out, _ = run("whoami", answers=[requests.ConnectionError("down")])
    assert (code, out["code"]) == (5, "CONNECTION_ERROR")


def test_envelope_anywhere():
    code, out, _ = run("whoami", "--envelope", answers=[(200, {"username": "alice"})])
    assert code == 0 and out["ok"] is True and out["data"]["username"] == "alice"


def test_watch_takes_any_level():
    _, _, sent = run("watch", "1", "2", "--level", "bigfix", answers=[(200, {}), (200, {})])
    assert [(url.rsplit("/", 2)[-2], body) for _, url, body, _ in sent] == [
        ("1", {"level": "bigfix"}), ("2", {"level": "bigfix"}),
    ]


def test_runs_go_to_their_routes():
    _, _, sent = run("reviewers", "1", answers=[(200, {"run_id": "r"})])
    assert sent[0][1].endswith("/changes/1/reviewers") and sent[0][2] == {}
    _, _, sent = run("lreview", "1", "--light", answers=[(200, {})])
    assert sent[0][1].endswith("/changes/1/lreview") and sent[0][2] == {"mode": "light"}
    _, _, sent = run("rebase", "1", answers=[(200, {"run_id": "r"})])
    assert sent[0][1].endswith("/changes/1/rebase") and sent[0][2] == {}
    _, _, sent = run("request", "1", "run", "sanity", "56", answers=[(200, {})])
    assert sent[0][1].endswith("/changes/1/request") and sent[0][2] == {"text": "run sanity 56"}
    _, _, sent = run("feedback", "1", "too", "chatty", answers=[(200, {})])
    assert sent[0][1].endswith("/changes/1/feedback") and sent[0][2] == {"text": "too chatty"}


def test_a_request_may_come_from_stdin():
    sent = []

    def fake(method, url, **kwargs):
        sent.append(kwargs.get("json"))
        return FakeResponse(200, {})

    with patch.object(cli.requests, "request", side_effect=fake):
        result = CliRunner().invoke(cli.main, ["request", "1", "-"], input="line one\n\nline two\n")
    assert result.exit_code == 0
    assert sent == [{"text": "line one\n\nline two\n"}]
