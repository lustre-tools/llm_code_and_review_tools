"""Tests for --lenses: the lens agent, TASK 1D and what a review gets."""

import json
from pathlib import Path

import pytest

from lreview.lenses import (LENS_REVIEW_TOOLS, LENS_AGENT, LENS_PROMPT_PATH,
                            LENSES, SMALL_CHANGE, TASK_2_HEADING, LensRun,
                            agents_json, external_lens_prompt, lens_files,
                            lens_runs, read_plan, runs_by_size, task_text,
                            with_task)
from lreview.runner import (BatchConfig, _remove_artifacts, build_agent_cmd,
                            lens_label, preload_file, review_prompt)

PROTOCOL = ("# Protocol\n\n### TASK 1C: CHANGE category printing\n\nx\n\n"
            + TASK_2_HEADING + "\n\ny\n")


def _prompts(tmp_path: Path) -> Path:
    d = tmp_path / "prompts"
    (d / "subsystem").mkdir(parents=True, exist_ok=True)
    for name in ("technical-patterns.md", "lustre-commit-message.md",
                 "lustre-style.md", "subsystem/build.md",
                 "subsystem/subsystem.md"):
        (d / name).write_text(f"{name}\n")
    (d / "review-core.md").write_text(PROTOCOL)
    return d


def _config(tmp_path: Path, **kwargs) -> BatchConfig:
    kwargs.setdefault("prompts_dir", _prompts(tmp_path))
    (tmp_path / "results").mkdir(exist_ok=True)
    return BatchConfig(repo=tmp_path, results_dir=tmp_path / "results",
                       worktrees_dir=tmp_path / "worktrees", **kwargs)


def _arg(cmd, flag):
    return cmd[cmd.index(flag) + 1]


class TestLensPrompt:

    def test_ships_with_a_section_per_lens(self):
        text = LENS_PROMPT_PATH.read_text()
        for lens in LENSES:
            assert f"### {lens}" in text
        assert "<output directory>/LENS-<lens>.json" in text

    def test_task_names_every_lens_and_the_paths(self, tmp_path):
        text = task_text(tmp_path / "p", plan="all")
        assert text.startswith("### TASK 1D")
        assert "launch five specialist subagents" in text
        assert "    Lens: <lens>\n" in text
        assert "LENS PLAN" not in text
        assert len(LENSES) == 5
        for lens in LENSES:
            assert f"`{lens}`" in text
        assert f"read {LENS_PROMPT_PATH} and follow that" in text
        assert f"Prompt directory: {tmp_path / 'p'}" in text
        assert f'subagent_type: "{LENS_AGENT}"' in text
        assert "Output directory: <current directory>/review-context" in text
        assert "absolute paths" in text

    def test_task_sets_how_candidates_are_settled(self, tmp_path):
        text = task_text(tmp_path / "p")
        assert "only by pointing at what prevents" in text
        assert "git show HEAD^:<file>" in text
        assert "UNSETTLED one as\n`(minor)`" in text
        assert "`lustre/tests/`" in text
        assert "is PRE-EXISTING, not ELIMINATED" in text
        assert "./pre-existing.json" in text

    def test_model_effort_and_tools(self):
        spec = json.loads(agents_json("sonnet", "medium"))[LENS_AGENT]
        assert spec["model"] == "sonnet" and spec["effort"] == "medium"
        assert spec["tools"] == ["Bash", "Read", "Write", "Grep", "Glob"]
        assert spec["description"] and spec["prompt"]

    def test_prompt_carries_lens_md_and_a_small_diff(self):
        from lreview.lenses import INLINE_DIFF_MAX
        spec = json.loads(agents_json("sonnet", "medium",
                                      diff="diff --git a/x b/x"))[LENS_AGENT]
        assert "## Lenses" in spec["prompt"]
        assert spec["prompt"].endswith("diff --git a/x b/x\n```\n")
        assert "it is at the end of these instructions" in spec["prompt"]
        big = json.loads(agents_json("sonnet", "medium",
                                     diff="x" * (INLINE_DIFF_MAX + 1)))
        assert "## The commit under review" not in big[LENS_AGENT]["prompt"]
        assert "1. `git show HEAD` and read" in big[LENS_AGENT]["prompt"]

    def test_review_command_puts_the_commit_in_the_lens_prompt(
            self, tmp_path):
        import subprocess
        repo = tmp_path / "repo"
        repo.mkdir()
        git = ["git", "-C", str(repo), "-c", "user.name=t",
               "-c", "user.email=t@t"]
        subprocess.run(git[:3] + ["init", "-q"], check=True)
        (repo / "a.c").write_text("int a;\n")
        subprocess.run(git + ["add", "a.c"], check=True)
        subprocess.run(git + ["commit", "-qm", "add a"], check=True)
        config = _config(tmp_path, model="sonnet", lean=True, lenses=True,
                         lens_effort="medium")
        agents = json.loads(_arg(build_agent_cmd(config, worktree=repo),
                                 "--agents"))
        assert "+int a;" in agents[LENS_AGENT]["prompt"]

    def test_a_diff_is_measured_as_it_goes_on_the_command_line(self):
        """A non-ASCII diff grows sixfold in --agents; past 128 KiB the
        review would not start (E2BIG)."""
        from lreview.lenses import INLINE_DIFF_MAX
        wide = "\u00e9" * (INLINE_DIFF_MAX // 2)
        arg = agents_json("sonnet", "medium", diff=wide)
        assert "## The commit under review" not in json.loads(arg)[LENS_AGENT]["prompt"]
        assert len(arg.encode()) < 128 * 1024
        for diff in ("x" * (INLINE_DIFF_MAX - 2), "\t\n" * (INLINE_DIFF_MAX // 4 - 1)):
            arg = agents_json("sonnet", "medium", diff=diff)
            assert "## The commit under review" in json.loads(arg)[LENS_AGENT]["prompt"]
            assert len(arg.encode()) < 128 * 1024

    def test_unset_model_and_effort_are_left_out(self):
        spec = json.loads(agents_json(None, None))[LENS_AGENT]
        assert "model" not in spec and "effort" not in spec


class TestReviewCommand:

    def test_lean_review_gets_the_agent_tool_and_the_lens_agent(
            self, tmp_path):
        config = _config(tmp_path, model="sonnet", lean=True, preload=True,
                         lenses=True, lens_effort="medium")
        cmd = build_agent_cmd(config)
        tools = _arg(cmd, "--tools").split(",")
        assert set(LENS_REVIEW_TOOLS) <= set(tools) and "Bash" in tools
        spec = json.loads(_arg(cmd, "--agents"))[LENS_AGENT]
        assert spec["model"] == "sonnet" and spec["effort"] == "medium"

    def test_lens_model_overrides_the_review_model(self, tmp_path):
        config = _config(tmp_path, model="opus", lenses=True,
                         lens_model="sonnet", lens_effort="high")
        spec = json.loads(_arg(build_agent_cmd(config), "--agents"))
        assert spec[LENS_AGENT]["model"] == "sonnet"
        assert lens_label(config) == "sonnet/high"

    def test_plain_review_has_neither(self, tmp_path):
        config = _config(tmp_path, lean=True, preload=True)
        cmd = build_agent_cmd(config)
        assert "Agent" not in _arg(cmd, "--tools").split(",")
        assert "--agents" not in cmd
        assert lens_label(config) is None

    def test_allowlist_review_may_use_the_agent_tool(self, tmp_path):
        config = _config(tmp_path, lenses=True, lens_effort="medium",
                         allowed_tools=["Read", "Bash(git *)"])
        allowed = _arg(build_agent_cmd(config), "--allowedTools").split(",")
        assert allowed[:2] == ["Read", "Bash(git *)"]
        assert set(LENS_REVIEW_TOOLS) <= set(allowed)

    def test_preload_carries_task_1d(self, tmp_path):
        config = _config(tmp_path, preload=True, lenses=True,
                         lens_effort="medium")
        text = preload_file(config).read_text()
        assert text.index("### TASK 1D") < text.index(TASK_2_HEADING)
        assert "lreview adds TASK 1D" in text
        plain = preload_file(_config(tmp_path, preload=True)).read_text()
        assert "TASK 1D" not in plain

    def test_without_preload_the_prompt_carries_it(self, tmp_path):
        config = _config(tmp_path, preload=False, lenses=True,
                         lens_effort="medium")
        prompt = review_prompt(config)
        assert "between TASK 1C and Task 2" in prompt
        assert "### TASK 1D" in prompt
        assert "task.." not in prompt

    def test_agy_lenses_cmd_and_prompts(self, tmp_path):
        from lreview.runner import lens_args, lens_env
        config = _config(tmp_path, agent="agy", model="gemini-4-neon",
                         lean=True, preload=True, lenses=True,
                         lens_model="gemini-4-carbon", lens_effort="medium")
        assert lens_args(config) == {}
        assert lens_env(config) == {}
        assert lens_label(config) == "gemini-4-carbon/medium"
        assert lens_label(_config(tmp_path, agent="agy", model="gemini-4-neon",
                                  lenses=True, lens_effort="medium")) == (
            "gemini-4-neon/medium")
        cmd = build_agent_cmd(config)
        assert "--agents" not in cmd
        text = preload_file(config).read_text()
        assert "### TASK 1D" in text
        assert "(lreview runs them while you wait)" in text
        assert "invoke_subagent" not in text
        assert "subagent_type" not in text
        no_pre = review_prompt(_config(tmp_path, agent="agy", preload=False,
                                       lenses=True))
        assert "(lreview runs them while you wait)" in no_pre
        assert "invoke_subagent" not in no_pre


class TestValidation:

    @pytest.mark.parametrize("kwargs", [{"mode": "light"},
                                        {"agent": "codex", "mode": "light"},
                                        {"agent": "agy", "mode": "light"}])
    def test_full_mode_only(self, tmp_path, kwargs):
        with pytest.raises(ValueError, match="--lenses needs --mode full"):
            _config(tmp_path, lenses=True, **kwargs)

    def test_every_agent_takes_lenses(self, tmp_path):
        from lreview.agents import AGENTS
        for agent in AGENTS:
            assert _config(tmp_path, agent=agent, lenses=True).lenses

    def test_codex_lens_effort_is_checked_against_the_model(self, tmp_path):
        with pytest.raises(ValueError, match="does not support"):
            _config(tmp_path, agent="codex", model="gpt-5.5", lenses=True,
                    lens_effort="ultra")

    def test_lens_effort_is_checked(self, tmp_path):
        with pytest.raises(ValueError, match="ultra"):
            _config(tmp_path, lenses=True, lens_effort="ultra")

    def test_agy_lens_validation(self, tmp_path):
        _config(tmp_path, agent="agy", lenses=True,
                lens_model="gemini-4-carbon", lens_effort="low")
        _config(tmp_path, agent="agy", lenses=True,
                lens_model="gemini-4-neon", lens_effort="medium")
        with pytest.raises(ValueError, match="ultra"):
            _config(tmp_path, agent="agy", lenses=True, lens_effort="ultra")


class TestInPlaceArtifacts:

    def test_lens_files_go_and_the_rest_stays(self, tmp_path):
        ctx = tmp_path / "review-context"
        ctx.mkdir()
        (ctx / "LENS-data.json").write_text("{}")
        (ctx / "notes.txt").write_text("mine")
        assert [p.name for p in lens_files(tmp_path)] == ["LENS-data.json"]
        _remove_artifacts(tmp_path)
        assert not (ctx / "LENS-data.json").exists()
        assert (ctx / "notes.txt").read_text() == "mine"

    def test_an_emptied_directory_goes(self, tmp_path):
        ctx = tmp_path / "review-context"
        ctx.mkdir()
        (ctx / "LENS-build.json").write_text("{}")
        _remove_artifacts(tmp_path)
        assert not ctx.exists()


class TestCli:

    def _args(self, *argv):
        from lreview.cli import build_parser
        return build_parser().parse_args(["run", "1", *argv])

    def test_needs_full_mode(self, capsys):
        from lreview.cli import check_lenses
        assert not check_lenses(self._args("--lenses", "--mode", "light"))
        assert "--lenses needs" in capsys.readouterr().out
        assert check_lenses(self._args("--lenses", "--agent", "codex"))
        assert check_lenses(self._args("--lenses", "--agent", "cursor"))
        assert check_lenses(self._args("--lenses"))
        assert check_lenses(self._args("--lenses", "--agent", "agy"))
        assert check_lenses(self._args("--lenses", "--agent", "agy",
                                       "--lens-model", "gemini-4-carbon",
                                       "--lens-effort", "low"))

    def test_not_for_github_reviews(self, capsys):
        from lreview.cli import build_parser, check_lenses
        args = build_parser().parse_args(
            ["run", "--lenses", "--github",
             "https://github.com/acme/widget/pull/7"])
        assert not check_lenses(args)
        assert "--github" in capsys.readouterr().out

    def test_config_file_can_turn_it_on(self, tmp_path, monkeypatch):
        from lreview.cli import build_parser
        cfg = tmp_path / "c.toml"
        cfg.write_text('[run]\nlenses = true\nlens-effort = "high"\n')
        monkeypatch.setenv("LREVIEW_CONFIG", str(cfg))
        args = build_parser().parse_args(["run", "1"])
        assert args.lenses and args.lens_effort == "high"

    def test_lens_options_need_lenses(self, capsys):
        from lreview.cli import check_lenses
        assert not check_lenses(self._args("--no-lenses",
                                           "--lens-effort", "high"))
        assert "go with --lenses" in capsys.readouterr().out
        assert not check_lenses(self._args("--agent", "codex", "--no-lenses",
                                           "--lens-model", "x"))
        assert "go with --lenses" in capsys.readouterr().out
        assert check_lenses(self._args("--agent", "codex",
                                       "--lens-model", "x"))
        assert check_lenses(self._args("--lens-effort", "high"))

    def test_lens_effort_defaults_to_medium_for_claude_codex_and_agy(self):
        from lreview.cli import lens_effort
        assert lens_effort(self._args()) == "medium"
        assert lens_effort(self._args("--agent", "codex")) == "medium"
        assert lens_effort(self._args("--agent", "agy")) == "medium"
        assert lens_effort(self._args("--lenses", "--lens-effort",
                                      "high")) == "high"
        assert lens_effort(self._args("--lenses", "--agent", "agy",
                                      "--lens-effort", "low")) == "low"
        assert lens_effort(self._args("--agent", "agy",
                                      "--model", "gemini-4-hydrogen-high")) is None
        assert lens_effort(self._args(
            "--agent", "agy", "--lens-model", "gemini-4-hydrogen-high")) is None
        assert lens_effort(self._args("--agent", "cursor")) is None
        assert lens_effort(self._args("--no-lenses")) is None

    def test_summary_says_who_runs_the_lenses(self):
        from lreview.cli import lens_label_args
        assert "run by lreview" not in lens_label_args(self._args())
        assert lens_label_args(self._args(
            "--agent", "codex", "--model", "gpt-5.5")) == (
                "gpt-5.5, medium, plan auto, run by lreview")
        assert lens_label_args(self._args("--agent", "agy")) == (
                "gemini-4-neon, medium, plan auto, run by lreview")
        assert "default effort, plan auto, run by lreview" in lens_label_args(
            self._args("--agent", "cursor"))


def _diff(changed: int) -> str:
    return ("commit abc\n\n    subject\n\n--- a/x.c\n+++ b/x.c\n@@ -1 +1 @@\n"
            + "+new\n" * (changed // 2) + "-old\n" * (changed - changed // 2)
            + " context\n" * 500)


class TestPlan:
    """--lens-plan: how many reviewers carry the lenses."""

    def test_auto_asks_the_reviewer_for_a_plan(self, tmp_path):
        text = task_text(tmp_path)
        assert "launch the planned specialist subagents" in text
        assert "LENS PLAN: <its lenses>" in text
        assert "    Focus: <its questions>\n" in text
        assert "however small" not in text
        for lens in LENSES:
            assert f"`{lens}`" in text
        for agent in ("codex", "agy"):
            text = task_text(tmp_path, agent=agent)
            assert "./review-context/PLAN.json" in text
            assert "launch" not in text

    def test_one_and_all_leave_no_choice(self, tmp_path):
        for agent in ("claude", "agy", "codex"):
            for plan, count in (("one", "one"), ("all", "five")):
                text = task_text(tmp_path, agent=agent, plan=plan)
                assert f"{count} specialist" in text
                assert "PLAN" not in text and "one to five" not in text

    def test_size_decides_without_a_reviewers_plan(self):
        one, five = [LensRun(LENSES)], [LensRun((l,)) for l in LENSES]
        assert runs_by_size("auto", _diff(SMALL_CHANGE)) == one
        assert runs_by_size("auto", _diff(SMALL_CHANGE + 1)) == five
        assert runs_by_size("auto", None) == five
        assert runs_by_size("one", _diff(5000)) == one
        assert runs_by_size("all", _diff(1)) == five

    def _plan(self, tmp_path, text):
        ctx = tmp_path / "review-context"
        ctx.mkdir(exist_ok=True)
        (ctx / "PLAN.json").write_text(
            text if isinstance(text, str) else json.dumps(text))
        return read_plan(tmp_path)

    def test_reads_the_reviewers_plan(self, tmp_path):
        assert self._plan(tmp_path, {"runs": [
            {"lenses": ["lifecycle", "concurrency"], "focus": ["a?", "b?"],
             "why": "w"},
            {"lenses": ["semantics"], "focus": "c?"}]}) == [
                LensRun(("concurrency", "lifecycle"), ("a?", "b?")),
                LensRun(("semantics",), ("c?",))]

    def test_plan_keeps_known_lenses_once(self, tmp_path):
        assert self._plan(tmp_path, {"runs": [
            {"lenses": ["Data", "style"]}, {"lenses": ["data", "build"]},
            {"lenses": ["style"]}, {"lenses": ["data"]}]}) == [
                LensRun(("data",)), LensRun(("build",))]

    @pytest.mark.parametrize("text", [
        "not json", "[]", "{}", '{"runs": []}', '{"runs": [{"lenses": 3}]}',
        '{"runs": ["data"]}', '{"runs": [{"lenses": ["style"]}]}'])
    def test_an_unusable_plan_is_none(self, tmp_path, text):
        assert self._plan(tmp_path, text) is None

    def test_no_plan_is_none(self, tmp_path):
        assert read_plan(tmp_path) is None

    def test_a_reviewer_with_several_lenses(self, tmp_path):
        text = external_lens_prompt(
            LensRun(("data", "build"), ("does foo() free it?",)),
            tmp_path / "p", tmp_path / "wt", None, "foo(): fix\n")
        assert ("    Lenses: data, build\n    Focus:\n"
                "      - does foo() free it?\n    Prompt directory") in text

    def test_files_of_combined_lenses(self, tmp_path):
        ctx = tmp_path / "review-context"
        ctx.mkdir()
        for name in ("LENS-data-build.json", "LENS-semantics.json",
                     "PLAN.json", "CHANGES.md", "other.json"):
            (ctx / name).write_text("{}")
        assert lens_runs(tmp_path) == ["data-build", "semantics"]
        assert len(lens_files(tmp_path)) == 4
        _remove_artifacts(tmp_path)
        assert [f.name for f in ctx.iterdir()] == ["other.json"]

    def test_option(self, tmp_path, monkeypatch):
        from lreview.cli import build_parser, check_lenses
        monkeypatch.setenv("LREVIEW_CONFIG", str(tmp_path / "none.toml"))
        monkeypatch.delenv("LREVIEW_LENS_PLAN", raising=False)
        args = build_parser().parse_args(["run", "1"])
        assert args.lens_plan == "auto" and check_lenses(args)
        args = build_parser().parse_args(["run", "1", "--lens-plan", "one"])
        assert args.lens_plan == "one" and check_lenses(args)
        monkeypatch.setenv("LREVIEW_LENS_PLAN", "six")
        assert not check_lenses(build_parser().parse_args(["run", "1"]))
        with pytest.raises(ValueError, match="--lens-plan"):
            _config(tmp_path, lenses=True, lens_plan="six")

    def test_label_names_a_forced_plan(self, tmp_path):
        assert lens_label(_config(tmp_path, lenses=True, model="sonnet")) == (
            "sonnet/default")
        assert lens_label(_config(tmp_path, lenses=True, model="sonnet",
                                  lens_plan="all")) == "sonnet/default/all"


class TestExternalLenses:
    """Agents with no subagent lreview can define: lreview runs the
    lenses and the reviewer reads what they wrote."""

    @pytest.mark.parametrize("agent", ["auggie", "gemini", "opencode"])
    def test_task_says_the_lenses_already_ran(self, tmp_path, agent):
        text = review_prompt(_config(tmp_path, agent=agent, lenses=True))
        assert "### TASK 1D: Specialist lenses (already run)" in text
        assert "Agent tool" not in text and "invoke_subagent" not in text
        assert "./review-context/LENS-*.json" in text
        assert "LENS DISPOSITIONS" in text

    @pytest.mark.parametrize("agent", ["codex", "cursor", "agy"])
    def test_task_stops_the_reviewer_for_the_lenses(self, tmp_path, agent):
        from lreview.lenses import WAIT_LINE
        text = review_prompt(_config(tmp_path, agent=agent, lenses=True))
        assert "(lreview runs them while you wait)" in text
        assert "./review-context/CHANGES.md" in text
        assert f"`{WAIT_LINE}`" in text
        assert "LENS DISPOSITIONS" in text
        assert "Agent tool" not in text and "invoke_subagent" not in text

    def test_preloaded_protocol_carries_it(self, tmp_path):
        config = _config(tmp_path, agent="codex", lenses=True, preload=True)
        text = preload_file(config).read_text()
        assert "(lreview runs them while you wait)" in text
        assert text.index("TASK 1D") < text.index(TASK_2_HEADING)

    def test_lens_prompt_carries_the_reviewers_list(self, tmp_path):
        from lreview.lenses import external_lens_prompt
        text = external_lens_prompt("data", tmp_path / "p", tmp_path / "wt",
                                    None, "foo(): fix\nbar(): refactor\n")
        assert "the lead reviewer's list" in text
        assert "        foo(): fix\n        bar(): refactor\n" in text
        assert "none given" not in text

    def test_codex_resume_command(self):
        from lreview.agents import get_agent
        cmd = get_agent("codex").build_cmd("gpt-5.5", "high", [], "GO",
                                           resume="thread-1", lean=True)
        assert cmd[:4] == ["codex", "exec", "resume", "--json"]
        assert cmd[-2:] == ["thread-1", "GO"]
        assert cmd[cmd.index("-m") + 1] == "gpt-5.5"

    def test_reviewer_gets_no_lens_agent(self, tmp_path):
        cmd = build_agent_cmd(_config(tmp_path, agent="codex", lenses=True))
        assert "--agents" not in cmd and "Agent" not in " ".join(cmd[:-1])

    def test_lens_prompt(self, tmp_path):
        from lreview.lenses import external_lens_prompt
        text = external_lens_prompt("data", tmp_path / "p", tmp_path / "wt",
                                    "diff --git a/x b/x\n")
        assert LENS_PROMPT_PATH.read_text().splitlines()[0] in text
        assert "diff --git a/x b/x" in text
        assert "    Lens: data\n" in text
        assert "Output directory: ./review-context\n" in text
        assert "none given" in text

    @pytest.mark.parametrize("below", ["", "sub"])
    def test_lens_file_command_finds_the_path_itself(self, tmp_path, below):
        """The command in the prompt holds no path the model has to type
        out, and writes the file lreview looks for from any directory of
        the repository, also for an in-place review in a subdirectory."""
        import subprocess
        from lreview.lenses import external_lens_prompt
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
        review_dir = tmp_path / below
        (review_dir / "review-context").mkdir(parents=True)
        elsewhere = tmp_path / "deep" / "er"
        elsewhere.mkdir(parents=True)
        text = external_lens_prompt("data", tmp_path / "p", review_dir)
        command = text[text.index("cat > "):]
        command = command[:command.index("```")]
        assert str(tmp_path) not in command
        subprocess.run(["bash", "-c", command], cwd=elsewhere, check=True)
        assert (review_dir / "review-context" / "LENS-data.json").is_file()

    def test_external_only_for_agents_without_subagents(self, tmp_path):
        from lreview.runner import external_lenses
        assert not external_lenses(_config(tmp_path, lenses=True))
        assert external_lenses(_config(tmp_path, agent="agy",
                                       lenses=True))
        assert external_lenses(_config(tmp_path, agent="codex",
                                       lenses=True))
        assert not external_lenses(_config(tmp_path, agent="codex"))

    def test_a_stall_retry_keeps_their_files(self, tmp_path):
        ctx = tmp_path / "review-context"
        ctx.mkdir()
        (ctx / "LENS-data.json").write_text("{}")
        (tmp_path / "review-metadata.json").write_text("{}")
        _remove_artifacts(tmp_path, keep_lenses=True)
        assert (ctx / "LENS-data.json").exists()
        assert not (tmp_path / "review-metadata.json").exists()


class TestDefault:
    """Without --lenses or --no-lenses: on for full-mode reviews by
    every agent but cursor."""

    @pytest.fixture(autouse=True)
    def _no_user_settings(self, tmp_path, monkeypatch):
        monkeypatch.setenv("LREVIEW_CONFIG", str(tmp_path / "none.toml"))
        monkeypatch.delenv("LREVIEW_LENSES", raising=False)
        monkeypatch.delenv("LREVIEW_AGENT", raising=False)

    def _settled(self, *argv):
        from lreview.cli import build_parser, check_lenses
        args = build_parser().parse_args(list(argv))
        assert check_lenses(args)
        return args.lenses

    def test_on_for_claude(self):
        assert self._settled("run", "1") is True
        assert self._settled("run", "1", "--agent", "claude") is True
        assert self._settled("bench", "run") is True

    def test_on_for_every_agent_but_cursor(self):
        from lreview.agents import AGENTS
        for agent in AGENTS:
            assert self._settled("run", "1", "--agent", agent) is (
                agent != "cursor")
            assert self._settled("run", "1", "--agent", agent,
                                 "--no-lenses") is False

    def test_lenses_turns_them_on_for_cursor(self):
        assert self._settled("run", "1", "--agent", "cursor",
                             "--lenses") is True
        assert self._settled("bench", "run", "--agent", "cursor") is False

    def _args(self, *argv):
        from lreview.cli import build_parser, check_lenses
        args = build_parser().parse_args(list(argv))
        assert check_lenses(args)
        return args

    @pytest.mark.parametrize("command", [("run", "1"), ("bench", "run")])
    def test_codex_lens_alias_expands_like_the_review_model(self, command):
        from lreview.models import codex_model
        args = self._args(*command, "--agent", "codex", "--model", "astra",
                          "--lens-model", "sol")
        assert args.lens_model == codex_model("sol").slug

    def test_lens_model_preserves_unknown_and_other_agent_names(self):
        for agent, name in (("codex", "custom-model"), ("claude", "astra")):
            args = self._args("run", "1", "--agent", agent, "--lens-model", name)
            assert args.lens_model == name

    def test_agy_lens_review_defaults(self):
        args = self._args("run", "1", "--agent", "agy")
        assert (args.effort, args.lens_model) == (
            "medium", "gemini-helium")
        args = self._args("run", "1", "--agent", "agy", "--effort", "high",
                          "--lens-model", "gemini-4-neon")
        assert (args.effort, args.lens_model) == ("high", "gemini-4-neon")
        args = self._args("run", "1", "--agent", "agy", "--no-lenses")
        assert (args.effort, args.lens_model) == (None, None)
        # agy refuses --effort beside a name that carries another one
        args = self._args("run", "1", "--agent", "agy", "--model",
                          "gemini-4-neon-high")
        assert args.effort is None

    @pytest.mark.parametrize("tier",
                             ["inherit", "flash_lite", "flash", "pro"])
    def test_old_agy_lens_tiers_are_refused(self, tier, tmp_path,
                                            monkeypatch, capsys):
        from lreview.cli import build_parser, check_lenses
        cfg = tmp_path / "c.toml"
        cfg.write_text(f'[run]\nlens-model = "{tier}"\n')
        monkeypatch.setenv("LREVIEW_CONFIG", str(cfg))
        args = build_parser().parse_args(["run", "1", "--agent", "agy"])
        assert not check_lenses(args)
        assert "'agy models'" in capsys.readouterr().out

    def test_other_agents_keep_their_effort(self):
        for agent in ("claude", "codex"):
            args = self._args("run", "1", "--agent", agent)
            assert args.effort is None and args.lens_model is None

    def test_off_where_lenses_do_not_apply(self):
        assert self._settled("run", "1", "--mode", "light") is False
        assert self._settled(
            "run", "--github",
            "https://github.com/acme/widget/pull/7") is False

    def test_no_lenses(self):
        assert self._settled("run", "1", "--no-lenses") is False
        assert self._settled("bench", "run", "--no-lenses") is False

    def test_lenses_still_turns_them_on_for_agy(self):
        assert self._settled("run", "1", "--agent", "agy",
                             "--lenses") is True

    def test_config_file_can_turn_them_off(self, tmp_path, monkeypatch):
        cfg = tmp_path / "c.toml"
        cfg.write_text("[run]\nlenses = false\n")
        monkeypatch.setenv("LREVIEW_CONFIG", str(cfg))
        assert self._settled("run", "1") is False
        assert self._settled("run", "1", "--lenses") is True

    def test_environment_turns_them_off(self, monkeypatch):
        monkeypatch.setenv("LREVIEW_LENSES", "0")
        assert self._settled("run", "1") is False
        monkeypatch.setenv("LREVIEW_LENSES", "1")
        assert self._settled("run", "1", "--agent", "agy") is True

    def test_environment_outranks_the_config_file(self, tmp_path,
                                                  monkeypatch):
        cfg = tmp_path / "c.toml"
        cfg.write_text("lenses = false\n")
        monkeypatch.setenv("LREVIEW_CONFIG", str(cfg))
        monkeypatch.setenv("LREVIEW_LENSES", "yes")
        assert self._settled("run", "1") is True

    def test_bench_label_says_lenses(self):
        from lreview.bench import default_label
        from lreview.cli import build_parser
        args = build_parser().parse_args(["bench", "run", "--lenses"])
        assert default_label(args).endswith("-lenses")
        args = build_parser().parse_args(
            ["bench", "run", "--lenses", "--lens-plan", "all"])
        assert default_label(args).endswith("-lenses-all")


class TestLensEnv:

    def test_lens_review_waits_for_the_lenses(self, tmp_path):
        from lreview.runner import lens_env
        assert lens_env(_config(tmp_path, lenses=True)) == {
            "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"}
        assert lens_env(_config(tmp_path)) == {}


class TestPreexisting:

    def test_preexisting_issues_go_to_the_database(self, tmp_path):
        from lreview.lenses import record_preexisting
        src = tmp_path / "pre-existing.json"
        issue = {"file": "a.c", "line": 3, "function": "f",
                 "claim": "Leaks  X", "evidence": "a.c:3"}
        src.write_text(json.dumps({"issues": [issue]}))
        out = tmp_path / "results"
        out.mkdir()
        assert record_preexisting(src, out, "1_ps1", "1_ps1", "abc") == 1
        assert record_preexisting(src, out, "2_ps1", "2_ps1", "def") == 1
        lines = [json.loads(l) for l in
                 (out / "pre-existing.jsonl").read_text().splitlines()]
        assert [l["change"] for l in lines] == ["1_ps1", "2_ps1"]
        assert lines[0]["key"] == lines[1]["key"]  # the same bug

    def test_preexisting_key_ignores_the_wording(self, tmp_path):
        from lreview.lenses import record_preexisting
        out = tmp_path / "results"
        out.mkdir()
        for n, claim in enumerate(("wq destroyed before pool fini",
                                   "Workqueue is freed too early", "")):
            src = tmp_path / f"p{n}.json"
            src.write_text(json.dumps({"issues": [
                {"file": "qmt_dev.c", "function": "qmt_device_fini",
                 "claim": claim}]}))
            record_preexisting(src, out, f"{n}_ps1", f"{n}_ps1", "abc")
        src.write_text(json.dumps({"issues": [
            {"file": "qmt_dev.c", "line": 7, "claim": "x"},
            {"file": "qmt_dev.c", "line": 9, "claim": "x"}]}))
        record_preexisting(src, out, "9_ps1", "9_ps1", "abc")
        keys = [json.loads(l)["key"] for l in
                (out / "pre-existing.jsonl").read_text().splitlines()]
        assert len(set(keys[:3])) == 1
        assert len(set(keys[2:])) == 3
        assert (out / "pre-existing-1_ps1.json").exists()

    def test_nothing_to_record(self, tmp_path):
        from lreview.lenses import record_preexisting
        src = tmp_path / "pre-existing.json"
        src.write_text("not json")
        assert record_preexisting(src, tmp_path, "s", "s", "x") == 0
        assert not (tmp_path / "pre-existing.jsonl").exists()
