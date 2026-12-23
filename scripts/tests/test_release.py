"""Exercise the tag workflow against real histories and a local bare remote."""

import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

import release
import release_wheel


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def commit(message):
    git("add", "-A")
    git("commit", "-qm", message)


def package(directory, version="0.6.0"):
    path = Path(directory)
    path.mkdir()
    (path / "pyproject.toml").write_text(
        f'[project]\nname = "{directory}"\nversion = "{version}"\n'
    )
    (path / "cli.py").write_text("initial")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.chdir(root)
    git("init", "-q", "-b", "main")
    git("config", "user.email", "test@example.org")
    git("config", "user.name", "test")
    package("alpha")
    package("beta")
    Path("tests").mkdir()
    Path("tests/pyproject.toml").write_text("[tool.pytest.ini_options]\n")
    commit("initial")
    return root


def prepare(version, *steps):
    return subprocess.check_output(
        [sys.executable, release.__file__, version, "--prepare",
         *(f"--step={step}" for step in steps)], text=True
    )


def released(version="1.0.0", *steps):
    notes = prepare(version, *steps)
    commit(f"Release v{version}")
    git("tag", "-a", f"v{version}", "-m", "released")
    return notes


def test_preview_is_read_only_and_first_release_keeps_history(repo):
    log = Path("alpha/CHANGELOG.md")
    log.write_text("# Changes\n\n## Older\n\n- Before releases.\n")
    project = Path("alpha/pyproject.toml")
    project.write_text(project.read_text() + '\n[tool.other]\nversion = "0.6.0"\n\n')
    commit("old history")
    edits, notes = release.plan("1.0.0")
    assert git("status", "--porcelain") == ""
    assert set(edits) == {project, log, Path("beta/pyproject.toml"), Path("beta/CHANGELOG.md")}
    assert "alpha 0.7.0" in notes and "beta 0.7.0" in notes
    assert released().rstrip() == notes
    assert project.read_text().endswith('[tool.other]\nversion = "0.6.0"\n\n')
    assert log.read_text().startswith("# Changes\n\n## 0.7.0 - ")
    assert log.read_text().endswith("## Older\n\n- Before releases.\n")
    assert Path("beta/CHANGELOG.md").is_file()
    assert not Path("tests/CHANGELOG.md").exists()


def test_first_tag_sets_a_common_baseline_then_versions_diverge(repo):
    original_versions = {"gerrit-cli": "0.2.115", "jira-tool": "0.5.25"}
    for name, original in original_versions.items():
        package(name, original)
    commit("original packages")
    for name, original in original_versions.items():
        project = Path(name) / "pyproject.toml"
        project.write_text(project.read_text().replace(original, "0.6.0"))
        commit(f"{name}: switch to shared version")
    Path("gerrit-cli/cli.py").write_text("new command")
    commit("gerrit: add a command during the shared version period")
    notes = released()
    assert "switch to shared version" not in notes
    assert "add a command" in Path("gerrit-cli/CHANGELOG.md").read_text()
    assert "add a command" not in Path("jira-tool/CHANGELOG.md").read_text()
    for path, project in release.projects("HEAD").items():
        assert project["version"] == "0.7.0"
        assert f"## {project['name']} 0.7.0\n" in notes
        assert "## 0.7.0 - " in path.with_name("CHANGELOG.md").read_text()

    Path("gerrit-cli/cli.py").write_text("fix")
    commit("gerrit: correct patch selection")
    next_notes = released("1.1.0")
    assert "gerrit-cli 0.8.0" in next_notes
    assert "add a command" not in next_notes
    Path("gerrit-cli/cli.py").write_text("another fix")
    commit("gerrit: preserve ordering")
    assert "gerrit-cli 0.9.0" in released("1.2.0")
    assert git("diff", "--name-only", "v1.0.0", "HEAD", "--", "jira-tool") == ""


def test_first_tag_never_downgrades_a_newer_tool(repo):
    package("ahead", "0.10.0")
    commit("add another tool")
    assert "ahead 0.10.0" in released()


def test_only_changed_packages_move_and_notes_are_scoped(repo):
    released()
    Path("alpha/cli.py").write_text("new command")
    commit("alpha: add a command")
    Path("alpha/extra.py").write_text("other")
    commit("alpha: handle an empty input")
    Path("README.md").write_text("docs")
    commit("update top-level docs")
    notes = released("1.1.0")
    assert "alpha 0.8.0" in notes and "beta" not in notes
    assert "add a command" in notes and "empty input" in notes
    assert "top-level docs" not in notes
    assert git("diff", "--name-only", "v1.0.0", "HEAD", "--", "beta") == ""

    Path("alpha/cli.py").unlink()
    Path("beta/cli.py").write_text("different")
    commit("tools: retire obsolete code")
    Path("beta/new.py").write_text("change")
    commit("beta: new output")
    package("gamma", "0.1.0")
    commit("new package")
    notes = released("2.0.0", "beta:major")
    assert "alpha 0.9.0" in notes and "beta 1.0.0" in notes and "gamma 0.1.0" in notes
    assert "add a command" not in notes
    assert "new output" in Path("beta/CHANGELOG.md").read_text()
    assert "new output" not in Path("alpha/CHANGELOG.md").read_text()
    assert Path("alpha/CHANGELOG.md").read_text().count("## 0.8.0 - ") == 1


def test_empty_release_and_reverted_changes_are_refused(repo):
    released()
    Path("alpha/cli.py").write_text("temporary")
    commit("alpha: temporary")
    Path("alpha/cli.py").write_text("initial")
    Path("beta/CHANGELOG.md").write_text("Typo")
    commit("undo change and fix changelog")
    with pytest.raises(ValueError, match="no packages changed"):
        release.plan("1.1.0")


def test_guard_against_manual_bumps_and_missing_tags(repo):
    released()
    path = Path("alpha/pyproject.toml")
    path.write_text(path.read_text().replace("0.7.0", "0.7.1"))
    commit("manual bump")
    with pytest.raises(ValueError, match="outside a release"):
        release.plan("2.0.0")
    git("tag", "-d", "v1.0.0")
    with pytest.raises(ValueError, match="missing release tags"):
        release.plan("2.0.0")


@pytest.mark.parametrize("version", ["1.00", "1.2", "01.2.3", "1.0.0-rc1", "v1.2.3"])
def test_bad_versions_rejected(version):
    with pytest.raises(ValueError):
        release.numbers(version)


def test_numeric_tag_order(repo):
    released("1.9.9")
    git("tag", "v1.10.0")
    git("tag", "v1.11.0-dev")
    with pytest.raises(ValueError, match="newer than v1.10.0"):
        release.plan("1.9.10")
    assert release.previous_release("1.10.1") == "v1.10.0"


def test_preview_ignores_local_edits_and_prepare_leaves_them_alone(repo):
    log = Path("alpha/CHANGELOG.md")
    log.write_text("untracked draft")
    assert "alpha 0.7.0" in release.plan("1.0.0")[1]
    with pytest.raises(subprocess.CalledProcessError):
        prepare("1.0.0")
    assert log.read_text() == "untracked draft"


def test_real_merge_is_left_out(repo):
    released()
    git("switch", "-qc", "feature")
    Path("alpha/cli.py").write_text("different")
    commit("alpha: rename a command")
    git("switch", "-q", "main")
    git("merge", "--no-ff", "-qm", "Merge feature", "feature")
    notes = released("2.0.0", "alpha:major")
    assert "alpha 1.0.0" in notes and "rename a command" in notes
    assert "Merge feature" not in notes


def test_entries_link_the_pull_request_that_merged_them(repo):
    released()
    git("switch", "-qc", "topic")
    Path("alpha/cli.py").write_text("one")
    commit("alpha: first step")
    Path("alpha/cli.py").write_text("two")
    commit("alpha: second step")
    git("switch", "-q", "main")
    git("merge", "--no-ff", "-qm", "Merge pull request #12 from someone/topic", "topic")
    Path("alpha/extra.py").write_text("squashed")
    commit("alpha: squashed change (#13)")
    Path("alpha/direct.py").write_text("direct")
    commit("alpha: pushed to main")
    notes = release.plan("1.1.0")[1]
    pull = release.REPOSITORY + "/pull/"
    assert f"- alpha: first step ([#12]({pull}12))" in notes
    assert f"- alpha: second step ([#12]({pull}12))" in notes
    assert f"- alpha: squashed change ([#13]({pull}13))" in notes
    direct = git("rev-parse", "--short=12", "HEAD")
    assert f"- alpha: pushed to main ({direct})" in notes


@pytest.mark.parametrize("subject, written", [
    ("fix(gerrit-dashboard): derive again", "gerrit-dashboard: derive again"),
    ("feat(gerrit)!: drop a flag", "gerrit: drop a flag"),
    ("docs: consolidate the files", "consolidate the files"),
    ("lreview backport: ask GERRIT_URL too", "lreview backport: ask GERRIT_URL too"),
    ("jira: handle an empty result", "jira: handle an empty result"),
    ("fixes: a tool named fixes", "fixes: a tool named fixes"),
])
def test_type_prefixes_are_left_out_of_the_changelog(subject, written):
    assert release.entry(f"{subject}\n\nbody") == written


def test_request_tag_names_the_steps(repo):
    released()
    Path("alpha/cli.py").write_text("new command")
    Path("beta/cli.py").write_text("fix")
    commit("alpha: add a command; beta: fix it")
    git("tag", "-a", "release/2.0.0", "-m", "Release 2.0.0\n\nalpha: major\n")
    # An explicit --step replaces what the tag says.
    assert "alpha 0.8.0" in release.plan("2.0.0", {})[1]
    notes = released("2.0.0")
    assert "alpha 1.0.0" in notes and "beta 0.8.0" in notes


def test_request_tag_must_be_annotated_and_name_changed_packages(repo):
    released()
    Path("alpha/cli.py").write_text("change")
    commit("alpha: change")
    git("tag", "release/1.1.0")
    with pytest.raises(ValueError, match="annotated"):
        release.plan("1.1.0")
    with pytest.raises(ValueError, match="no changes to release in beta"):
        release.plan("1.1.0", {"beta": release.MAJOR})
    with pytest.raises(ValueError, match="no changes to release in alpah"):
        release.plan("1.1.0", {"alpah": release.MAJOR})


def test_step_lines():
    assert release.parse_steps("Release 2.0.0\n\nlreview:MAJOR\njira-tool: major\n"
                               "gerrit-cli: minor\nnot a step: major") == {
        "lreview": 3, "jira-tool": 3}


def test_wheel_keeps_external_requirements_and_makes_drgn_optional():
    required, extras = release_wheel.dependencies([
        {"name": "lreview", "version": "0.7.0", "dependencies": ["gerrit-cli", "llm-tool-common"]},
        {"name": "gerrit_cli", "version": "0.7.0", "dependencies": ["requests>=2.9", "llm_tool_common"]},
        {"name": "llm-tool-common", "version": "0.7.0", "dependencies": ["requests>=2.28", "click>=8.2"]},
        {"name": "lustre-drgn-tools", "version": "0.7.0", "dependencies": ["drgn"]},
    ])
    assert required == ["click>=8.2", "requests>=2.28"]
    assert extras == {"drgn": ["drgn"]}


def test_wheel_refuses_incompatible_internal_dependency():
    with pytest.raises(ValueError, match="requires gerrit-cli>=1"):
        release_wheel.dependencies([
            {"name": "lreview", "version": "0.7.0", "dependencies": ["gerrit-cli>=1"]},
            {"name": "gerrit-cli", "version": "0.7.0"},
        ])


def test_wheel_rejects_duplicate_commands(repo, tmp_path):
    for name in ("alpha", "beta"):
        directory = Path(name)
        path = directory / "pyproject.toml"
        path.write_text(path.read_text() + f'\n[project.scripts]\ncli = "{name}:main"\n'
                        '[tool.setuptools.packages.find]\n')
        (directory / name).mkdir()
        (directory / name / "__init__.py").touch()
    commit("two tools provide cli")
    with pytest.raises(ValueError, match="duplicate command: cli"):
        release_wheel.stage(tmp_path, "1.0.0")


@pytest.fixture
def publication(repo, tmp_path, monkeypatch):
    scripts = Path(release.__file__).parent
    Path("scripts").mkdir()
    Path("scripts/release.py").write_text(Path(release.__file__).read_text())
    Path(".gitignore").write_text("dist/\n")
    commit("release automation")
    git("tag", "-a", "release/1.0.0", "-m", "request")
    remote = tmp_path / "origin.git"
    git("clone", "--bare", "-q", ".", remote)
    git("remote", "add", "origin", remote)
    git("fetch", "-q", "origin")
    git("switch", "--detach", "-q", "release/1.0.0")
    request = git("rev-parse", "HEAD")
    prepare("1.0.0")
    git("add", "-A")
    monkeypatch.setenv("RELEASE_TREE", git("write-tree"))
    git("restore", "--source=HEAD", "--worktree", "--staged", ".")
    monkeypatch.setenv("GITHUB_REF_NAME", "release/1.0.0")
    Path("dist").mkdir()
    for name in ("llm_code_and_review_tools-1.0.0-py3-none-any.whl", "versions.json",
                 "SHA256SUMS", "notes.md"):
        (Path("dist") / name).write_text("artifact")
    # The interpreter running pytest may only be installed as python3.11.
    (tmp_path / "python3").symlink_to(sys.executable)
    monkeypatch.setenv("PATH", os.pathsep.join([str(tmp_path), os.environ["PATH"]]))
    gh = tmp_path / "gh"
    gh.write_text('#!/bin/sh\nexit 1\n')
    gh.chmod(0o755)
    return ["bash", scripts / "publish_release.sh"], request, remote, gh


def test_extra_wheel_stops_publication_before_push(publication):
    publish, request, remote, _ = publication
    Path("dist/stray.whl").touch()
    assert subprocess.run(publish).returncode != 0
    assert git("--git-dir", remote, "rev-parse", "main") == request
    assert git("--git-dir", remote, "tag", "--list", "v1.0.0") == ""


def test_main_advancing_after_checkout_blocks_both_updates(publication, tmp_path):
    publish, request, remote, _ = publication
    # Since Git 2.56 even a push by URL can refresh the sender's origin/main.
    # A concurrent writer must leave the release checkout's view unchanged.
    writer = tmp_path / "writer"
    git("clone", "-q", remote, writer)
    git("-C", writer, "-c", "user.name=test", "-c", "user.email=test@example.org",
        "commit", "--allow-empty", "-qm", "concurrent commit")
    git("-C", writer, "push", "-q", "origin", "main")
    other = git("-C", writer, "rev-parse", "HEAD")

    assert git("rev-parse", "origin/main") == request
    assert subprocess.run(publish).returncode != 0
    assert git("rev-parse", "v1.0.0^") == request
    assert git("--git-dir", remote, "rev-parse", "main") == other
    assert git("--git-dir", remote, "tag", "--list", "v1.0.0") == ""


def test_publish_resumes_after_upload_failure_without_moving_tags(publication, monkeypatch):
    publish, request, remote, gh = publication
    assert subprocess.run(publish).returncode != 0
    final = git("rev-parse", "v1.0.0^{commit}")
    assert git("--git-dir", remote, "rev-parse", "main") == final
    assert git("--git-dir", remote, "rev-parse", "v1.0.0^{commit}") == final
    assert git("rev-parse", "v1.0.0^") == request

    git("switch", "--detach", "-q", "release/1.0.0")
    gh.write_text('#!/bin/sh\n[ "$2" = create ] && [ "$3" = v1.0.0 ] && '
                  '[ "$4" = --verify-tag ] && printf "%s\\n" "$@" > dist/args\n')
    subprocess.run(publish, check=True)
    assert Path("dist/args").read_text().splitlines()[-3:] == [
        "dist/llm_code_and_review_tools-1.0.0-py3-none-any.whl", "dist/versions.json",
        "dist/SHA256SUMS",
    ]
    assert git("rev-parse", "origin/main") == final
    assert git("rev-parse", "release/1.0.0^{commit}") == request
    gh.write_text('#!/bin/sh\n[ "$2" = view ] && echo false\n')
    subprocess.run(publish, check=True)
    monkeypatch.setenv("RELEASE_TREE", "different")
    assert subprocess.run(publish).returncode != 0


def test_next_version_takes_the_biggest_step(repo):
    released()
    assert release.next_version({}) == "1.1.0"
    assert release.next_version({"beta": release.MAJOR}) == "2.0.0"


@pytest.fixture
def requester(repo, tmp_path):
    scripts = Path(release.__file__).parent
    Path("scripts").mkdir()
    for name in ("release.py", "request_release.sh"):
        (Path("scripts") / name).write_text((scripts / name).read_text())
    commit("release automation")
    released()
    Path("alpha/cli.py").write_text("new command")
    commit("alpha: add a command")
    remote = tmp_path / "origin.git"
    git("clone", "--bare", "-q", ".", remote)
    git("remote", "add", "origin", remote)
    git("switch", "-qc", "elsewhere")
    Path("alpha/cli.py").write_text("local edit")

    def run(answer, **env):
        return subprocess.run(
            ["bash", "scripts/request_release.sh"], input=answer, text=True,
            capture_output=True, env={**os.environ, "PYTHON": sys.executable, **env})
    return run, remote


def test_request_release_pushes_an_annotated_tag(requester):
    run, remote = requester
    result = run("y\n", STEPS="alpha:major")
    assert result.returncode == 0, result.stderr
    assert "alpha 1.0.0" in result.stdout
    assert git("--git-dir", remote, "cat-file", "-t", "release/2.0.0") == "tag"
    message = git("--git-dir", remote, "for-each-ref", "--format=%(contents)",
                  "refs/tags/release/2.0.0")
    assert release.parse_steps(message) == {"alpha": release.MAJOR}
    # The checkout is left as it was.
    assert git("branch", "--show-current") == "elsewhere"
    assert Path("alpha/cli.py").read_text() == "local edit"
    assert len(git("worktree", "list").splitlines()) == 1


def test_request_release_pushes_nothing_unless_confirmed(requester):
    run, remote = requester
    result = run("n\n")
    assert result.returncode != 0 and "alpha 0.8.0" in result.stdout
    assert git("--git-dir", remote, "tag", "--list", "release/1.1.0") == ""
    assert git("tag", "--list", "release/*") == ""
