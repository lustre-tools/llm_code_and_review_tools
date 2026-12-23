"""Version reporting in checkouts and installed distributions."""

import argparse
import re
import subprocess
import tomllib
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from llm_tool_common import update_check, version

REPO = Path(__file__).resolve().parents[2]


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@e.x",
         *args], check=True, capture_output=True, text=True).stdout.strip()


def write_version(repo, text, directory="llm_tool_common"):
    path = repo / directory / "pyproject.toml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(f'[project]\nname = "x"\nversion = "{text}"\n')


def commit(repo, name):
    (repo / name).write_text(name)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", name)
    return git(repo, "rev-parse", "--short=7", "HEAD")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A checkout whose last bump, to 0.6.0, has one commit before it."""
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    (path / "install.sh").write_text("")
    write_version(path, "0.5.9")
    commit(path, "old")
    write_version(path, "0.6.0")
    commit(path, "bump")
    monkeypatch.setattr(update_check, "_REPO", path)
    return path


def publish(repo):
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")


class TestRepoVersion:
    @pytest.fixture(autouse=True)
    def no_bundle_by_default(self, tmp_path, monkeypatch):
        # CI runs these tests both with editable packages and with the wheel.
        monkeypatch.setattr(version, "_MANIFEST", tmp_path / "versions.json")

    def test_telemetry_moves_from_shared_builds_to_independent_versions(self, repo):
        write_version(repo, "0.6.0", "jira_tool")
        write_version(repo, "0.6.0", "gerrit_cli")
        commit(repo, "shared")
        publish(repo)
        assert version.published_version("jira") == "0.6.1"

        for directory in ("llm_tool_common", "jira_tool", "gerrit_cli"):
            write_version(repo, "0.7.0", directory)
        (repo / "llm_tool_common/CHANGELOG.md").write_text("## 0.7.0 - 2026-12-16\n")
        commit(repo, "release")
        commit(repo, "unrelated")
        for tool in ("jira", "gerrit", "gc", "llm-tools-timing"):
            assert version.repo_version(tool) == version.published_version(tool) == "0.7.0"

        write_version(repo, "0.7.1", "jira_tool")
        commit(repo, "next-release")
        assert version.repo_version("jira") == version.published_version("jira") == "0.7.1"
        assert version.repo_version("gc") == version.published_version("gerrit") == "0.7.0"

    def test_after_a_release_each_commit_to_a_tool_is_a_patch_step(self, repo):
        for directory in ("llm_tool_common", "jira_tool", "gerrit_cli"):
            write_version(repo, "0.7.0", directory)
        (repo / "llm_tool_common/CHANGELOG.md").write_text("## 0.7.0 - 2026-12-16\n")
        commit(repo, "release")
        commit(repo, "jira_tool/a.py")
        commit(repo, "jira_tool/b.py")
        publish(repo)
        sha = commit(repo, "jira_tool/private.py")
        # Other tools' commits, and the generated changelog, do not count.
        commit(repo, "gerrit_cli/CHANGELOG.md")
        sha = git(repo, "rev-parse", "--short=7", "HEAD")
        assert version.repo_version("jira") == f"0.7.3_g{sha}"
        assert version.published_version("jira") == "0.7.2"
        assert version.repo_version("gc") == "0.7.0"
        assert version.published_version("gerrit") == "0.7.0"

        # The next release starts over at its own number.
        write_version(repo, "0.8.0", "jira_tool")
        commit(repo, "release-2")
        assert version.repo_version("jira") == "0.8.0"
        sha = commit(repo, "jira_tool/c.py")
        assert version.repo_version("jira") == f"0.8.1_g{sha}"

    def test_a_directory_with_dashes(self, repo):
        (repo / "llm_tool_common/CHANGELOG.md").touch()
        write_version(repo, "0.7.0", "lustre-drgn-tools")
        commit(repo, "release")
        sha = commit(repo, "lustre-drgn-tools/x.py")
        assert version.repo_version("lustre-drgn-tools") == f"0.7.1_g{sha}"

    def test_checkout_version_only_for_a_file_in_the_checkout(self, repo, tmp_path):
        (repo / "llm_tool_common/CHANGELOG.md").touch()
        write_version(repo, "0.7.0", "patchmap")
        commit(repo, "release")
        sha = commit(repo, "patchmap/cli.py")
        assert version.checkout_version("patchmap", repo / "patchmap/cli.py") == f"0.7.1_g{sha}"
        assert version.checkout_version("patchmap", tmp_path / "elsewhere.py") is None

    def test_wheel_uses_its_own_metadata(self, tmp_path, monkeypatch):
        monkeypatch.setattr(update_check, "_REPO", tmp_path)
        releases = {"lreview": "1.1.0", "jenkins-tool": "3.0.0"}
        monkeypatch.setattr(version.metadata, "version", releases.__getitem__)
        assert version.repo_version("lreview") == "1.1.0"
        assert version.published_version("jenkins") == "3.0.0"

    def test_the_bump_itself_is_the_plain_version(self, repo):
        assert version.repo_version() == "0.6.0"

    def test_commits_after_it_are_counted(self, repo):
        commit(repo, "a")
        sha = commit(repo, "b")
        assert version.repo_version() == f"0.6.2_g{sha}"

    def test_the_next_bump_starts_over(self, repo):
        commit(repo, "a")
        write_version(repo, "0.7.0")
        commit(repo, "bump2")
        assert version.repo_version() == "0.7.0"
        sha = commit(repo, "b")
        assert version.repo_version() == f"0.7.1_g{sha}"

    def test_another_edit_of_the_file_does_not(self, repo):
        commit(repo, "a")
        path = repo / "llm_tool_common" / "pyproject.toml"
        path.write_text(path.read_text() + "dependencies = []\n")
        sha = commit(repo, "deps")
        assert version.repo_version() == f"0.6.2_g{sha}"

    def test_a_shallow_clone_cannot_count(self, repo, tmp_path, monkeypatch):
        sha = commit(repo, "a")
        clone = tmp_path / "shallow"
        subprocess.run(["git", "clone", "-q", "--depth", "1",
                        f"file://{repo}", str(clone)], check=True)
        monkeypatch.setattr(update_check, "_REPO", clone)
        assert version.repo_version() == f"0.6.0_g{sha}"
        assert version.published_version() == "0.6.0"

    def test_without_git_the_plain_version(self, repo, monkeypatch):
        commit(repo, "a")
        monkeypatch.setattr(
            update_check, "_git",
            lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("git")))
        assert version.repo_version() == "0.6.0"
        assert version.published_version() == "0.6.0"

    def test_outside_a_checkout_the_installed_version(self, tmp_path, monkeypatch):
        monkeypatch.setattr(update_check, "_REPO", tmp_path)
        monkeypatch.setattr(version.metadata, "version", lambda name: "0.6.0")
        assert version.repo_version() == "0.6.0"

    def test_neither_checkout_nor_package(self, tmp_path, monkeypatch):
        def missing(name):
            raise version.metadata.PackageNotFoundError(name)

        monkeypatch.setattr(update_check, "_REPO", tmp_path)
        monkeypatch.setattr(version.metadata, "version", missing)
        assert version.repo_version() == "unknown"

    def test_release_wheel_uses_the_tool_version_for_cli_and_telemetry(self, tmp_path, monkeypatch):
        version._MANIFEST.write_text('{"release":"1.0.0","tools":{"gerrit-cli":"0.7.0"}}')
        monkeypatch.setattr(update_check, "_REPO", tmp_path)
        monkeypatch.setattr(version.metadata, "version", lambda name: "3.0.0")
        assert version.repo_version("gc") == version.published_version("gerrit") == "0.7.0"


class TestPublishedVersion:
    def test_local_commits_are_not_counted(self, repo):
        commit(repo, "a")
        publish(repo)
        commit(repo, "private")
        assert version.published_version() == "0.6.1"

    def test_no_remote_main_is_the_plain_version(self, repo):
        commit(repo, "a")
        assert version.published_version() == "0.6.0"

    def test_never_a_commit(self, repo):
        commit(repo, "a")
        publish(repo)
        assert re.fullmatch(r"\d+\.\d+\.\d+", version.published_version())


class TestOptions:
    def test_argparse(self, repo, capsys):
        (repo / "llm_tool_common/CHANGELOG.md").touch()
        write_version(repo, "1.2.3", "gerrit_cli")
        commit(repo, "release")
        parser = argparse.ArgumentParser(prog="tool")
        parser.add_argument("--version", action=version.VersionAction, tool="gerrit")
        assert parser.parse_args([]) == argparse.Namespace()
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(["--version"])
        assert exc.value.code == 0
        assert capsys.readouterr().out == "tool 1.2.3\n"

    def test_click(self, repo):
        (repo / "llm_tool_common/CHANGELOG.md").touch()
        write_version(repo, "1.2.4", "jira_tool")
        commit(repo, "release")

        @click.command()
        @version.version_option("jira")
        def main():
            click.echo("ran")

        result = CliRunner().invoke(main, ["--version"])
        assert (result.exit_code, result.output) == (0, "jira, version 1.2.4\n")
        assert CliRunner().invoke(main, []).output == "ran\n"


def test_release_versions_match_the_latest_changelog():
    versions = {}
    for path in REPO.glob("*/pyproject.toml"):
        project = tomllib.loads(path.read_text()).get("project", {})
        if "version" in project:
            versions[path.parent.name] = project["version"]
    assert len(versions) > 5
    if not (REPO / "llm_tool_common/CHANGELOG.md").is_file():
        assert len(set(versions.values())) == 1, versions
        assert re.fullmatch(r"0\.\d+\.0", versions["llm_tool_common"])
        return
    for directory, number in versions.items():
        changelog = REPO / directory / "CHANGELOG.md"
        if not changelog.exists():  # New package awaiting its first release.
            continue
        text = changelog.read_text()
        assert re.search(r"^## (\S+) - ", text, re.M).group(1) == number, directory
