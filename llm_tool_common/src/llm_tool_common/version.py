"""Read each tool's release version from its own checkout or wheel."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from collections.abc import Callable
from importlib import metadata
from pathlib import Path
from typing import Any

from . import update_check

# Names that differ from the command. The rest use the command name.
_DISTRIBUTIONS = {
    "gerrit": "gerrit-cli",
    "gc": "gerrit-cli",
    "jira": "jira-tool",
    "maloo": "maloo-tool",
    "jenkins": "jenkins-tool",
    "janitor": "janitor-tool",
    "llm-tools-telemetry": "llm-tool-common",
    "llm-tools-timing": "llm-tool-common",
}

# A checkout numbers its commits: X.Y.N is the Nth commit since X.Y.0.
# Before the first release every commit counted since the shared bump of
# this file; since then, the commits to the tool's own directory since
# its release.
_ANCHOR = "llm_tool_common/pyproject.toml"
_MANIFEST = Path(__file__).with_name("versions.json")


def bundled_version(distribution: str, default: str = "unknown") -> str:
    """Only the combined release wheel has this inventory."""
    if not _MANIFEST.is_file():
        return default
    return json.loads(_MANIFEST.read_text())["tools"].get(distribution, default)


def _git(*args: str) -> str | None:
    try:
        r = update_check._git("-C", str(update_check._REPO), *args, timeout=3)
    except (subprocess.SubprocessError, OSError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def _checkout() -> bool:
    repo = update_check._REPO
    return (repo / ".git").exists() and (repo / "install.sh").is_file()


def _legacy_checkout() -> bool:
    """The first tag writes the common changelog even for 0.x packages."""
    return _checkout() and not (update_check._REPO / "llm_tool_common/CHANGELOG.md").is_file()


def _directory(tool: str) -> str | None:
    """The tool's directory in a checkout, e.g. gerrit_cli for gc."""
    distribution = _DISTRIBUTIONS.get(tool, tool)
    for name in (distribution.replace("-", "_"), distribution):
        if (update_check._REPO / name / "pyproject.toml").is_file():
            return name
    return None


def _base(tool: str) -> str:
    """Editable metadata can be stale after a plain git pull."""
    distribution = _DISTRIBUTIONS.get(tool, tool)
    directory = _directory(tool) if (update_check._REPO / "install.sh").is_file() else None
    if directory:
        try:
            text = (update_check._REPO / directory / "pyproject.toml").read_text()
        except OSError:
            text = ""
        match = re.search(r'^version = "([^"]+)"$', text, re.M)
        if match:
            return match.group(1)
    # A third-party distribution on PyPI also uses the name gerrit-cli.
    # The bundle's own inventory identifies the code that is running.
    if _MANIFEST.is_file():
        return bundled_version(distribution)
    try:
        return metadata.version(distribution)
    except metadata.PackageNotFoundError:
        return "unknown"


def _commits_since_release(tool: str, base: str, rev: str) -> int | None:
    """Commits in *rev* since the one that set *base*, if git can tell."""
    # A shallow clone's oldest commit looks like the one that set it.
    if _git("rev-parse", "--is-shallow-repository") != "false":
        return None
    if _legacy_checkout():
        anchor, paths = _ANCHOR, []
    else:
        directory = _directory(tool)
        if not directory:
            return None
        anchor = f"{directory}/pyproject.toml"
        paths = ["--", directory, f":(exclude){directory}/CHANGELOG.md"]
    bump = _git("log", "-1", "--format=%H", f'-Sversion = "{base}"',
                "HEAD", "--", anchor)
    if not bump:
        return None
    count = _git("rev-list", "--count", f"{bump}..{rev}", *paths)
    return int(count) if count and count.isdigit() else None


def _numbered(base: str, count: int | None) -> str:
    """Each commit is a patch step: 0.7.0 and 3 commits is 0.7.3."""
    match = re.fullmatch(r"(\d+\.\d+)\.(\d+)", base)
    if not match or not count:
        return base
    return f"{match.group(1)}.{int(match.group(2)) + count}"


def repo_version(tool: str = "llm-tool-common") -> str:
    """The tool's own number: its release plus the commits to it since."""
    base = _base(tool)
    if not _checkout():
        return base
    sha = _git("rev-parse", "--short=7", "HEAD")
    if not sha:
        return base
    count = _commits_since_release(tool, base, "HEAD")
    if count == 0:
        return base
    return f"{_numbered(base, count)}_g{sha}"


def published_version(tool: str = "llm-tool-common") -> str:
    """Telemetry never includes a local commit ID or private commit count."""
    base = _base(tool)
    if not _checkout():
        return base
    shared = _git("merge-base", "HEAD", f"origin/{update_check.BRANCH}")
    return _numbered(base, _commits_since_release(tool, base, shared) if shared else None)


def checkout_version(tool: str, source: str | Path) -> str | None:
    """repo_version for a tool that may run without llm-tool-common:
    None unless *source*, its own file, is in this same checkout."""
    if not _checkout():
        return None
    try:
        Path(source).resolve().relative_to(update_check._REPO.resolve())
    except ValueError:
        return None
    return repo_version(tool)


class VersionAction(argparse.Action):
    """argparse's ``version`` action, asking only when the option is given."""

    def __init__(self, option_strings: list[str], dest: str, tool: str | None = None, **_: Any):
        self.tool = tool
        super().__init__(option_strings, argparse.SUPPRESS, nargs=0,
                         default=argparse.SUPPRESS,
                         help="show program's version number and exit")

    def __call__(self, parser: argparse.ArgumentParser, *_: Any) -> None:
        # Not parser.exit(message): that prints to stderr.
        print(f"{parser.prog} {repo_version(self.tool or parser.prog)}")
        parser.exit()


def version_option(prog_name: str) -> Callable[[Any], Any]:
    """click's ``version_option``, asking only when the option is given."""
    import click

    def show(ctx: click.Context, _param: click.Parameter, value: bool) -> None:
        if value and not ctx.resilient_parsing:
            click.echo(f"{prog_name}, version {repo_version(prog_name)}")
            ctx.exit()

    return click.option("--version", is_flag=True, expose_value=False,
                        is_eager=True, callback=show,
                        help="Show the version and exit.")
