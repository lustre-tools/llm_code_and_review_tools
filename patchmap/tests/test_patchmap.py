"""Offline tests for patchmap: the row format, set/show/rm, and session names."""

import json
import os
import shlex

import pytest

from patchmap import cli


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """A map, a Claude dir and an app-session glob of the test's own."""
    monkeypatch.setattr(cli, "MAP", str(tmp_path / "map.yaml"))
    monkeypatch.setattr(cli, "OLD_MAP", str(tmp_path / "old.yaml"))
    monkeypatch.delenv("PATCHMAP_FILE", raising=False)
    monkeypatch.setenv("PATCHMAP_CONFIG", str(tmp_path / "patchmap.toml"))
    monkeypatch.setattr(cli, "SESSIONS_GLOB", str(tmp_path / "app" / "*.json"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    for var in (
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_CODE_HOST_SESSION_ID",
        "PATCHMAP_REMOTE",
        "PATCHMAP_SSH",
        "PATCHMAP_REMOTE_TIMEOUT",
        "PATCHMAP_RETAIN_DAYS",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(cli, "short_host", lambda: "here")
    return tmp_path


def transcript(tmp_path, sid, records, project="-src-x"):
    d = tmp_path / "claude" / "projects" / project
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{sid}.jsonl"
    with open(path, "w") as f:
        for rec in records:
            f.write(json.dumps(rec) + "\n")
    return path


def app_record(tmp_path, **rec):
    d = tmp_path / "app"
    d.mkdir(exist_ok=True)
    (d / f"{rec['sessionId']}.json").write_text(json.dumps(rec))


def run(capsys, *argv):
    cli.main(list(argv))
    return capsys.readouterr().out


class TestRows:
    def test_round_trip_keeps_awkward_text(self):
        row = {"patch": 70505, "desc": 'a: b, "c" # d', "state": "PS5 {local}", "updated": "2026-11-26 15:00"}
        assert cli.parse_row(cli.dump_row(row)) == row

    def test_unknown_fields_survive(self):
        row = {"patch": "new", "dir": "~/x", "extra": "kept"}
        assert cli.parse_row(cli.dump_row(row)) == row

    def test_bad_line_names_the_file(self, isolated):
        (isolated / "map.yaml").write_text("- not a row\n")
        with pytest.raises(SystemExit, match="map.yaml:1"):
            cli.load()


class TestMigrate:
    def test_old_map_is_renamed(self, capsys, isolated):
        (isolated / "old.yaml").write_text('- {patch: 7, state: "x"}\n')
        assert run(capsys, "get", "7") == '- {patch: 7, state: "x"}\n'
        old = isolated / "old.yaml"
        assert old.is_symlink() and os.readlink(old) == "map.yaml"
        run(capsys, "set", "--patch", "8")
        assert "patch: 8" in old.read_text()

    def test_existing_new_map_wins(self, capsys, isolated):
        (isolated / "old.yaml").write_text('- {patch: 7, state: "old"}\n')
        (isolated / "map.yaml").write_text('- {patch: 8, state: "new"}\n')
        assert run(capsys, "get", "7") == ""
        assert (isolated / "old.yaml").exists()

    def test_patchmap_file_is_left_alone(self, capsys, isolated, monkeypatch):
        monkeypatch.setenv("PATCHMAP_FILE", str(isolated / "map.yaml"))
        (isolated / "old.yaml").write_text('- {patch: 7, state: "x"}\n')
        run(capsys, "show")
        assert (isolated / "old.yaml").exists()


class TestSet:
    def test_new_row_needs_a_key(self):
        with pytest.raises(SystemExit, match="needs --dir or --patch"):
            cli.main(["set", "--state", "x"])

    def test_found_by_dir_then_by_patch(self, capsys, isolated):
        d = isolated / "wt"
        d.mkdir()
        run(capsys, "set", "--dir", str(d), "--lu", "LU-1", "--desc", "foo", "--state", "local")
        run(capsys, "set", "--dir", str(d), "--patch", "71234")
        run(capsys, "set", "--patch", "71234", "--state", "PS1 in CI")
        (row,) = cli.load()
        assert row["patch"] == 71234 and row["ticket"] == "LU-1" and row["state"] == "PS1 in CI"
        assert row["host"] == "here"

    def test_records_own_session_and_title(self, capsys, isolated, monkeypatch):
        transcript(isolated, "sid-1", [{"type": "custom-title", "customTitle": "LU-1 foo"}])
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sid-1")
        run(capsys, "set", "--patch", "71234", "--state", "x")
        (row,) = cli.load()
        assert row["session"] == "sid-1" and row["title"] == "LU-1 foo"

    def test_another_session_does_not_take_the_row(self, capsys, monkeypatch):
        """Marc's case: B updating A's state left B the owner."""
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "aaaa-session-a")
        run(capsys, "set", "--patch", "71234", "--ticket", "LU-12345", "--state", "PS1 in CI")
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "bbbb-session-b")
        cli.main(["set", "--patch", "71234", "--state", "merged"])
        assert "stays with session aaaa-ses" in capsys.readouterr().err
        (row,) = cli.load()
        assert row["session"] == "aaaa-session-a" and row["state"] == "merged"
        assert row["updated_by"] == "bbbb-session-b"
        assert "updated " in run(capsys, "show") and " by bbbb-ses" in run(capsys, "show")
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "aaaa-session-a")
        run(capsys, "set", "--patch", "71234", "--state", "landed")
        assert "updated_by" not in cli.load()[0]

    def test_shell_update_records_user_and_host(self, capsys, monkeypatch):
        run(capsys, "set", "--patch", "7", "--session", "a")
        monkeypatch.setattr(cli.getpass, "getuser", lambda: "andreas")
        run(capsys, "set", "--patch", "7", "--state", "landed")
        assert cli.load()[0]["updated_by"] == "andreas@here"
        assert "by andreas@here" in run(capsys, "show")

    def test_take_makes_this_session_the_owner(self, capsys, monkeypatch):
        run(capsys, "set", "--patch", "7", "--session", "a", "--title", "A")
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "b")
        run(capsys, "set", "--patch", "7", "--take")
        (row,) = cli.load()
        assert row["session"] == "b" and "title" not in row

    def test_resumed_app_session_keeps_its_row(self, capsys, monkeypatch):
        """The desktop app starts a new CLI session id on resume."""
        monkeypatch.setenv("CLAUDE_CODE_HOST_SESSION_ID", "local_1")
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "old")
        run(capsys, "set", "--patch", "7", "--title", "T")
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "new")
        run(capsys, "set", "--patch", "7", "--state", "x")
        (row,) = cli.load()
        assert row["session"] == "new" and row["app"] == "local_1" and row["title"] == "T"

    def test_new_owner_drops_old_title(self, capsys):
        run(capsys, "set", "--patch", "71234", "--session", "a", "--title", "old", "--app", "local_a")
        run(capsys, "set", "--patch", "71234", "--session", "b")
        (row,) = cli.load()
        assert row["session"] == "b" and "title" not in row and "app" not in row

    def test_rm_new_is_refused(self):
        with pytest.raises(SystemExit, match="matches every unpushed row"):
            cli.main(["rm", "new"])

    def test_rm_ambiguous_needs_all(self, capsys):
        run(capsys, "set", "--patch", "1", "--branch", "b")
        run(capsys, "set", "--patch", "2", "--branch", "c")
        with pytest.raises(SystemExit, match="no row matches"):
            cli.main(["rm", "zzz"])
        assert "removed 1" in run(capsys, "rm", "1")
        assert [r["patch"] for r in cli.load()] == [2]


class TestTranscriptTitle:
    def test_custom_title_beats_ai_title_and_last_wins(self, isolated):
        path = transcript(
            isolated,
            "s",
            [
                {"type": "custom-title", "customTitle": "first"},
                {"type": "ai-title", "aiTitle": "machine"},
                {"type": "user", "message": "mentions custom-title in passing"},
                {"type": "custom-title", "customTitle": "renamed"},
            ],
        )
        assert cli.transcript_title(path) == "renamed"

    def test_ai_title_when_never_named(self, isolated):
        path = transcript(isolated, "s", [{"type": "ai-title", "aiTitle": "fix-doctor"}])
        assert cli.transcript_title(path) == "fix-doctor"

    def test_title_only_before_the_tail(self, isolated, monkeypatch):
        monkeypatch.setattr(cli, "TAIL_BYTES", 200)
        filler = [{"type": "user", "message": "x" * 100}] * 10
        path = transcript(isolated, "s", [{"type": "custom-title", "customTitle": "early"}, *filler])
        assert cli.transcript_title(path) == "early"

    def test_none_without_title(self, isolated):
        assert cli.transcript_title(transcript(isolated, "s", [{"type": "user"}])) is None


class TestSessionLabel:
    def test_app_title_first(self, isolated):
        app_record(isolated, sessionId="local_1", cliSessionId="sid", title="Sidebar name", isArchived=True)
        transcript(isolated, "sid", [{"type": "custom-title", "customTitle": "transcript name"}])
        assert cli.SessionNames().label({"session": "sid"}) == '"Sidebar name" [archived] (sid)'

    def test_transcript_on_linux(self, isolated):
        sid = "9a6fa0c4-ffc6-4a70-b8f1-d3bcbe3ccce9"
        transcript(isolated, sid, [{"type": "custom-title", "customTitle": "ext4 SMR"}])
        assert cli.SessionNames().label({"session": sid}) == '"ext4 SMR" (9a6fa0c4)'

    def test_stored_title_for_another_host(self):
        assert cli.SessionNames().label({"session": "abcdef123", "title": "on sookie"}) == '"on sookie" (abcdef12)'

    def test_bare_id_when_nothing_known(self):
        assert cli.SessionNames().label({"session": "abcdef123"}) == "abcdef12"
        assert cli.SessionNames().label({}) == "-"

    def test_show_filters_by_title(self, capsys, isolated):
        transcript(isolated, "s1", [{"type": "custom-title", "customTitle": "ext4 SMR"}])
        run(capsys, "set", "--patch", "1", "--session", "s1")
        run(capsys, "set", "--patch", "2", "--session", "s2")
        out = run(capsys, "show", "--session", "smr")
        assert out.startswith('1  ["ext4 SMR" (s1)]') and "\n2" not in out

    def test_show_json(self, capsys):
        run(capsys, "set", "--patch", "1", "--lu", "LU-9", "--desc", "x", "--session", "s1", "--title", "T")
        (row,) = json.loads(run(capsys, "show", "--json"))
        assert row["label"] == '1 ("LU-9 x")' and row["session_label"] == '"T" (s1)' and row["dir_gone"] is False

    def test_list_is_show(self, capsys):
        run(capsys, "set", "--patch", "1", "--lu", "LU-9", "--desc", "x", "--session", "s1")
        assert run(capsys, "list", "--json") == run(capsys, "show", "--json")
        assert run(capsys, "list", "--no-pager") == run(capsys, "show", "--no-pager")

    def test_list_runs_on_another_host_as_show(self, monkeypatch):
        """The other host's patchmap may be older and know only show."""
        seen = []

        class Done:
            returncode = 0

        monkeypatch.setattr(cli.subprocess, "run", lambda argv, **kw: seen.append(argv) or Done())
        with pytest.raises(SystemExit):
            cli.main(["--on", "sookie", "list", "--local"])
        far = shlex.split(seen[0][-1])
        assert far[far.index("patchmap") + 1 :] == ["show", "--local"]


class TestRemote:
    def test_set_sends_who_is_asking_not_an_owner(self, isolated, monkeypatch):
        transcript(isolated, "sid-9", [{"type": "custom-title", "customTitle": "on sookie"}])
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sid-9")
        monkeypatch.setattr(cli, "git_branch", lambda d: "LU-1-foo")
        argv = ["set", "--dir", ".", "--state", "PS1 in CI"]
        cmd = cli.remote_argv("webber", argv, cli.build_parser().parse_args(argv))
        assert cmd[:4] == ["ssh", "-o", "BatchMode=yes", "-o"] and cmd[-2] == "webber"
        far = shlex.split(cmd[-1])
        assert far[:5] == [
            "env",
            "CLAUDE_CODE_SESSION_ID=sid-9",
            "PATCHMAP_SESSION_TITLE=on sookie",
            "PATCHMAP_HOST=here",
            "patchmap",
        ]
        assert far[far.index("--dir") + 1] == cli.tilde(os.getcwd())
        assert far[far.index("--branch") + 1] == "LU-1-foo"
        assert "--session" not in far and "--host" not in far

    def test_far_side_keeps_another_sessions_row(self, capsys, monkeypatch):
        run(capsys, "set", "--patch", "7", "--session", "owner")
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "caller")
        monkeypatch.setenv("PATCHMAP_SESSION_TITLE", "remote caller")
        monkeypatch.setenv("PATCHMAP_HOST", "sookie")
        run(capsys, "set", "--patch", "8")
        run(capsys, "set", "--patch", "7", "--state", "landed")
        rows = {r["patch"]: r for r in cli.load()}
        assert rows[7]["session"] == "owner" and rows[7]["state"] == "landed" and rows[7]["host"] == "here"
        assert rows[8]["session"] == "caller" and rows[8]["title"] == "remote caller" and rows[8]["host"] == "sookie"

    def test_show_mine_names_the_session(self, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sid-9")
        argv = ["show", "--mine"]
        far = shlex.split(cli.remote_argv("webber", argv, cli.build_parser().parse_args(argv))[-1])
        assert far == ["patchmap", "show", "--session", "sid-9"]

    def test_map_host_runs_locally(self, capsys, monkeypatch):
        monkeypatch.setenv("PATCHMAP_REMOTE", "here")
        run(capsys, "set", "--patch", "5")
        assert cli.load()[0]["patch"] == 5


FAKE_SSH = """#!/bin/sh
# ssh stand-in: drop the -o options, run the command in <dir>/<dest> as HOME
while [ "$1" = -o ]; do shift 2; done
dest=$1; shift
[ "$dest" = down ] && { echo "ssh: connect to host down port 22: Operation timed out" >&2; exit 255; }
HOME=$(dirname "$0")/$dest exec sh -c "$1"
"""


class TestRemotes:
    """Each host writes its own map; [remotes] reads the others' over ssh."""

    @pytest.fixture
    def sookie(self, isolated, monkeypatch):
        ssh = isolated / "hosts" / "ssh"
        ssh.parent.mkdir()
        ssh.write_text(FAKE_SSH)
        ssh.chmod(0o755)
        monkeypatch.setenv("PATCHMAP_SSH", str(ssh))
        (isolated / "patchmap.toml").write_text('[remotes]\nsookie = "sookie"\ngone = "down"\nhere = "here"\n')
        home = isolated / "hosts" / "sookie" / ".claude"
        home.mkdir(parents=True)
        rows = [
            {
                "patch": 71736,
                "ticket": "LU-20960",
                "desc": "FIEMAP",
                "host": "sookie",
                "session": "s-sk",
                "title": "FLR",
            },
            {"patch": "new", "dir": "~/src/x.wt/a", "host": "sookie", "state": "local"},
        ]
        (home / "patchmap.yaml").write_text(cli.HEADER + "".join(cli.dump_row(r) for r in rows))
        return home / "patchmap.yaml"

    def test_show_merges_and_warns_for_a_host_that_is_down(self, capsys, sookie):
        run(capsys, "set", "--patch", "1", "--desc", "mine")
        cli.main(["show", "--no-pager"])
        cap = capsys.readouterr()
        assert '1 ("mine")' in cap.out and '71736 ("LU-20960 FIEMAP")  ["FLR" (s-sk)]' in cap.out
        assert "sookie:~/src/x.wt/a" in cap.out
        assert "gone's map not read: ssh: connect to host down" in cap.err
        assert "here's map" not in cap.err  # this host is never its own remote

    def test_local_skips_remotes(self, capsys, sookie):
        cli.main(["show", "--local", "--no-pager"])
        cap = capsys.readouterr()
        assert cap.out == "" and cap.err == ""

    def test_json_names_the_map(self, capsys, sookie):
        rows = json.loads(run(capsys, "show", "--json"))
        assert {r["patch"]: r["map"] for r in rows} == {71736: "sookie", "new": "sookie"}

    def test_get_finds_a_remote_row(self, capsys, sookie):
        assert "patch: 71736" in run(capsys, "get", "71736")

    def test_remote_row_wins_over_a_copy_for_its_host(self, capsys, sookie):
        # rows this map held for sookie before sookie kept its own
        cli.save([{"patch": 71736, "host": "sookie", "state": "old copy"}, {"patch": 9, "host": "sookie"}])
        rows = json.loads(run(capsys, "show", "--json"))
        assert [(r["patch"], r.get("map")) for r in rows if r["patch"] in (71736, 9)] == [(9, None), (71736, "sookie")]

    def test_set_refuses_a_remote_row(self, capsys, sookie):
        with pytest.raises(SystemExit, match=r"71736 .* is in sookie's map.*patchmap --on sookie set --patch 71736"):
            cli.main(["set", "--patch", "71736", "--state", "landed"])
        assert cli.load() == []

    def test_rm_refuses_a_remote_row(self, capsys, sookie):
        with pytest.raises(SystemExit, match=r"in sookie's map.*patchmap --on sookie rm 71736"):
            cli.main(["rm", "71736"])

    def test_set_goes_ahead_when_the_remote_is_down(self, capsys, sookie, isolated):
        (isolated / "patchmap.toml").write_text('[remotes]\nsookie = "down"\n')
        run(capsys, "set", "--patch", "71736", "--state", "x")
        assert cli.load()[0]["patch"] == 71736

    def test_on_runs_there_without_this_hosts_worktree(self, capsys, sookie, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sid-w")
        seen = []
        monkeypatch.setattr(
            cli.subprocess, "run", lambda argv, **kw: seen.append(argv) or cli.subprocess.CompletedProcess(argv, 0)
        )
        with pytest.raises(SystemExit):
            cli.main(["--on", "sookie", "set", "--patch", "71736", "--dir", "~/src/x.wt/a", "--state", "landed"])
        far = shlex.split(seen[0][-1])
        assert seen[0][-2] == "sookie" and far[0] == "env" and "CLAUDE_CODE_SESSION_ID=sid-w" in far
        assert not any(a.startswith("PATCHMAP_HOST=") for a in far)
        assert far[far.index("patchmap") :] == [
            "patchmap",
            "set",
            "--patch",
            "71736",
            "--dir",
            "~/src/x.wt/a",
            "--state",
            "landed",
        ]


CONF = """
[trackers]
default = "https://review.whamcloud.com/{n}"
gerrithub = "https://review.gerrithub.io/{n}"
github = "https://github.com/{repo}/pull/{n}"
[tickets]
"LU-" = "https://jira.whamcloud.com/browse/{id}"
"LUDOC-" = "https://jira.whamcloud.com/projects/LUDOC/issues/{id}"
"""


class TestLinks:
    @pytest.fixture
    def conf(self, isolated):
        (isolated / "patchmap.toml").write_text(CONF)
        return cli.load_config()

    def test_patch_urls(self, conf):
        assert cli.patch_url(71234, conf) == "https://review.whamcloud.com/71234"
        assert cli.patch_url("gerrithub:55", conf) == "https://review.gerrithub.io/55"
        assert (
            cli.patch_url("lustre-tools/lustre-test-vms#78", conf)
            == "https://github.com/lustre-tools/lustre-test-vms/pull/78"
        )
        assert cli.patch_url("other:5", conf) is None
        assert cli.patch_url("new", conf) is None

    def test_longest_ticket_prefix(self, conf):
        assert cli.ticket_url("LU-12345", conf) == "https://jira.whamcloud.com/browse/LU-12345"
        assert cli.ticket_url("LUDOC-7", conf).endswith("/LUDOC/issues/LUDOC-7")
        assert cli.ticket_url("EX-1", conf) is None

    def test_no_config_no_links(self, capsys):
        run(capsys, "set", "--patch", "71234", "--ticket", "LU-1")
        (row,) = json.loads(run(capsys, "show", "--json"))
        assert row["url"] is None and row["ticket_url"] is None
        assert "http" not in run(capsys, "show")

    def test_bad_template_is_no_link(self, isolated):
        (isolated / "patchmap.toml").write_text('[trackers]\ndefault = "https://x/{nope}"\n')
        assert cli.patch_url(1, cli.load_config()) is None

    def test_bad_toml_warns(self, isolated, capsys):
        (isolated / "patchmap.toml").write_text("[trackers\n")
        assert cli.load_config() == {}
        assert "ignoring" in capsys.readouterr().err

    def test_show_prints_links(self, capsys, conf):
        run(capsys, "set", "--patch", "71234", "--lu", "LU-1", "--desc", "foo")
        out = run(capsys, "show")
        assert "    https://review.whamcloud.com/71234  https://jira.whamcloud.com/browse/LU-1" in out

    def test_other_tracker_key(self, capsys, conf):
        run(capsys, "set", "--patch", "gerrithub:55", "--state", "x")
        assert cli.load()[0]["patch"] == "gerrithub:55"
        assert 'patch: "gerrithub:55"' in run(capsys, "get", "gerrithub:55")


class TestLegacyLu:
    def test_lu_rows_read_as_ticket(self, capsys, isolated):
        (isolated / "map.yaml").write_text('- {patch: 7, lu: "LU-9", desc: "x"}\n')
        assert cli.load()[0]["ticket"] == "LU-9"
        run(capsys, "set", "--patch", "7", "--state", "y")
        assert "lu:" not in (isolated / "map.yaml").read_text()


class TestPager:
    def test_not_a_tty_prints(self, capsys, monkeypatch):
        monkeypatch.setattr(cli.subprocess, "Popen", None)  # must not be reached
        cli.page("x\n")
        assert capsys.readouterr().out == "x\n"

    def test_tty_uses_pager_with_less_defaults(self, tmp_path, monkeypatch):
        out = tmp_path / "paged"
        monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True)
        monkeypatch.setenv("PATCHMAP_PAGER", f'cat > "{out}"; echo "$LESS" >> "{out}"')
        monkeypatch.delenv("LESS", raising=False)
        cli.page("row\n")
        assert out.read_text() == "row\nFRX\n"

    def test_no_pager_and_cat(self, capsys, monkeypatch):
        monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True)
        monkeypatch.setattr(cli.subprocess, "Popen", None)
        cli.page("a\n", no_pager=True)
        monkeypatch.setenv("PATCHMAP_PAGER", "cat")
        cli.page("b\n")
        assert capsys.readouterr().out == "a\nb\n"


class TestRetention:
    """Closed rows stay seven days, so a finished patch is marked, not removed."""

    def write(self, *rows):
        cli.save([dict(r) for r in rows])

    def ago(self, days):
        when = cli.datetime.datetime.now() - cli.datetime.timedelta(days=days)
        return when.strftime(cli.TIME_FORMAT)

    @pytest.mark.parametrize("state", ["landed", "Landed on master", "merged", "abandoned: superseded by 71235"])
    def test_closing_stamps_the_row(self, capsys, state):
        run(capsys, "set", "--patch", "71234", "--state", "PS1 in CI")
        assert "closed" not in cli.load()[0]
        run(capsys, "set", "--patch", "71234", "--state", state)
        (row,) = cli.load()
        assert row["closed"] == row["updated"]

    def test_closed_keeps_the_first_time(self, capsys):
        then = self.ago(2)
        self.write({"patch": 71234, "state": "landed", "closed": then, "updated": then})
        run(capsys, "set", "--patch", "71234", "--state", "landed, worktree removed")
        (row,) = cli.load()
        assert row["closed"] == then and row["updated"] != then

    def test_reopening_clears_it(self, capsys):
        run(capsys, "set", "--patch", "71234", "--state", "abandoned")
        run(capsys, "set", "--patch", "71234", "--state", "restored, PS3 in CI")
        assert "closed" not in cli.load()[0]

    def test_open_states_are_not_closed(self, capsys):
        for state in ("PS2: not landed yet", "landing blocked", "waiting to land"):
            run(capsys, "set", "--patch", "71234", "--state", state)
            assert "closed" not in cli.load()[0]

    def test_dropped_after_seven_days(self, capsys):
        self.write(
            {"patch": 1, "state": "landed", "closed": self.ago(8), "updated": self.ago(8)},
            {"patch": 2, "state": "abandoned", "closed": self.ago(6), "updated": self.ago(6)},
            {"patch": 3, "state": "PS1 in CI", "updated": self.ago(30)},
        )
        assert [r["patch"] for r in cli.load()] == [2, 3]
        out = run(capsys, "show", "--no-pager")
        assert "abandoned" in out and "closed " in out and "landed" not in out
        # the next write leaves the expired row out of the file
        run(capsys, "set", "--patch", "3", "--state", "PS2 in CI")
        assert '"landed"' not in open(cli.MAP).read()

    def test_unstamped_closed_row_counts_from_its_update(self):
        self.write(
            {"patch": 1, "state": "landed", "updated": self.ago(8)},
            {"patch": 2, "state": "landed", "updated": self.ago(1)},
        )
        assert [r["patch"] for r in cli.load()] == [2]

    def test_retention_is_configurable(self, monkeypatch):
        self.write({"patch": 1, "state": "landed", "closed": self.ago(3), "updated": self.ago(3)})
        monkeypatch.setenv("PATCHMAP_RETAIN_DAYS", "2")
        assert cli.load() == []
        monkeypatch.setenv("PATCHMAP_RETAIN_DAYS", "x")
        assert len(cli.load()) == 1


class TestAmbiguousSet:
    """set never picks one of several rows a key matches."""

    ROWS = (
        '- {patch: 101, branch: "master", dir: "~/src/lc", host: "here", state: "a"}\n'
        '- {patch: 102, branch: "master", dir: "~/src/lc", host: "here", state: "b"}\n'
    )

    def test_shared_dir_refuses_and_lists_the_rows(self, capsys, isolated):
        path = isolated / "map.yaml"
        path.write_text(self.ROWS)
        with pytest.raises(SystemExit) as e:
            run(capsys, "set", "--dir", "~/src/lc", "--state", "clobbered")
        msg = str(e.value)
        assert "~/src/lc matches 2 rows" in msg and "nothing was changed" in msg
        assert "patch: 101" in msg and "patch: 102" in msg
        assert path.read_text() == self.ROWS

    def test_patch_number_picks_one_of_them(self, capsys, isolated):
        path = isolated / "map.yaml"
        path.write_text(self.ROWS)
        run(capsys, "set", "--patch", "102", "--dir", "~/src/lc", "--state", "c")
        rows = cli.load()
        assert [r["state"] for r in rows] == ["a", "c"]

    def test_shared_branch_refuses(self, capsys, isolated):
        path = isolated / "map.yaml"
        path.write_text(self.ROWS)
        with pytest.raises(SystemExit, match="master matches 2 rows"):
            run(capsys, "set", "--branch", "master", "--state", "x")
        assert path.read_text() == self.ROWS

    def test_branch_of_another_dir_is_not_taken(self, capsys, isolated, tmp_path):
        path = isolated / "map.yaml"
        path.write_text('- {patch: 101, branch: "fix", dir: "~/src/a", host: "here", state: "a"}\n')
        run(capsys, "set", "--dir", str(tmp_path / "b"), "--branch", "fix", "--state", "b")
        rows = cli.load()
        assert len(rows) == 2 and rows[0]["state"] == "a" and rows[1]["state"] == "b"

    def test_one_match_still_updates(self, capsys, isolated):
        path = isolated / "map.yaml"
        path.write_text('- {patch: 101, dir: "~/src/a", host: "here", state: "a"}\n')
        run(capsys, "set", "--dir", "~/src/a", "--state", "b")
        assert cli.load()[0]["state"] == "b"

    def test_new_patch_in_a_shared_dir_gets_its_own_row(self, capsys, isolated):
        path = isolated / "map.yaml"
        path.write_text('- {patch: 101, dir: "~/src/lc", host: "here", state: "a"}\n')
        run(capsys, "set", "--dir", "~/src/lc", "--patch", "103", "--state", "b")
        rows = cli.load()
        assert [(r["patch"], r["state"]) for r in rows] == [(101, "a"), (103, "b")]

    def test_number_joins_the_unpushed_row_of_its_dir(self, capsys, isolated):
        path = isolated / "map.yaml"
        path.write_text('- {patch: "new", dir: "~/src/a", host: "here", state: "a"}\n')
        run(capsys, "set", "--dir", "~/src/a", "--patch", "104", "--state", "b")
        rows = cli.load()
        assert len(rows) == 1 and rows[0]["patch"] == 104
