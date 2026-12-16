#!/usr/bin/env python3
"""Preview the release of HEAD. Only --prepare writes release files."""

import argparse
import re
import subprocess
import tomllib
from datetime import date
from pathlib import Path


def git(*args: str, raw: bool = False) -> str:
    output = subprocess.check_output(["git", *args], text=True, encoding="utf-8")
    return output if raw else output.rstrip("\n")


NUMBER = r"(?:0|[1-9][0-9]*)"
VERSION = re.compile(rf"{NUMBER}\.{NUMBER}\.{NUMBER}")
BREAKING = re.compile(r"^BREAKING[ -]CHANGE:\s*(.+)$", re.M)

# One-time migration from the shared 0.6.0. These are the last individual
# [project].version values in f3826fa^ and, for patchmap, 447e255^.
# The first release records them in Git. Later releases use only the last tag.
INITIAL_VERSIONS = {
    "gerrit-cli": "0.2.115",
    "gerrit-dashboard": "0.1.9",
    "janitor-tool": "0.1.5",
    "jenkins-tool": "0.1.8",
    "jira-tool": "0.5.25",
    "llm-tool-common": "0.1.11",
    "lreview": "0.2.71",
    "lustre-drgn-tools": "0.1.3",
    "lustre-crash": "0.2.0",
    "maloo-tool": "0.1.33",
    "patchmap": "0.1.0",
    "pw-cli": "0.1.3",
    "release-priority": "0.1.3",
}


def numbers(version: str) -> tuple[int, ...]:
    if not VERSION.fullmatch(version):
        raise ValueError(f"expected X.Y.Z without leading zeros, got {version!r}")
    return tuple(map(int, version.split(".")))


def previous_release(version: str) -> str | None:
    target = numbers(version)
    if git("rev-parse", "--is-shallow-repository") != "false":
        raise ValueError("fetch the full history and tags before releasing")
    tags = git("tag", "--merged", "HEAD", "--list", "v*").splitlines()
    previous = max((tag for tag in tags if VERSION.fullmatch(tag[1:])),
                   key=lambda tag: numbers(tag[1:]), default=None)
    # A clone without tags must never replay the initial migration.
    if not previous:
        last = git("log", "--first-parent", "-1", "--format=%s", "-E",
                   r"--grep=^Release v[0-9]+\.[0-9]+\.[0-9]+$", "HEAD")
        if last.startswith("Release v"):
            raise ValueError(f"{last} found in history, check for missing release tags")
    if previous and target <= numbers(previous[1:]):
        raise ValueError(f"v{version} must be newer than {previous}")
    return previous


def projects(ref: str) -> dict[Path, dict]:
    """Only tracked, top-level distributions. Some test suites also have TOML."""
    result = {}
    for name in git("ls-tree", "-r", "--name-only", ref).splitlines():
        path = Path(name)
        if len(path.parts) == 2 and path.name == "pyproject.toml":
            project = tomllib.loads(git("show", f"{ref}:{path}")).get("project")
            if project:
                numbers(project["version"])
                result[path] = project
    return result


def entry(message: str) -> tuple[int, str]:
    """Return the SemVer impact and a short note, keeping migration advice."""
    subject = message.strip().splitlines()[0] if message.strip() else "Update package"
    breaking = BREAKING.search(message)
    if breaking or re.match(r"[\w-]+(?:\([^)]+\))?!:", subject):
        detail = f" — {breaking[1]}" if breaking else ""
        return 3, f"**Breaking change** {subject}{detail}"
    if re.match(r"feat(?:\([^)]+\))?:", subject):
        return 2, subject
    return 1, subject


def changes(directory: Path, previous: str) -> tuple[int, list[str]]:
    paths = (str(directory), f":(exclude){directory}/CHANGELOG.md")
    if not git("diff", "--name-only", previous, "HEAD", "--", *paths):
        return 0, []

    log = git("log", "--no-merges", "-z", "--format=%H%x00%B",
              f"{previous}..HEAD", "--", *paths)
    fields = iter(log.removesuffix("\0").split("\0"))
    level = 1
    entries = []
    for sha, message in zip(fields, fields):
        impact, note = entry(message)
        level = max(level, impact)
        entries.append(f"- {note} ({sha[:12]})")
    return level, entries or ["- Update package during merge."]


def increment(current: str, level: int) -> str:
    major, minor, patch = numbers(current)
    return {1: f"{major}.{minor}.{patch + 1}", 2: f"{major}.{minor + 1}.0",
            3: f"{major + 1}.0.0"}[level]


def changelog(path: Path, name: str, heading: str, entries: list[str]) -> str:
    original = path.read_text() if path.exists() else f"# {name} changelog\n"
    first = re.search(r"^## ", original, re.M)
    index = first.start() if first else len(original)
    section = "\n".join([heading, "", *entries])
    return f"{original[:index].rstrip()}\n\n{section}\n\n{original[index:]}".rstrip() + "\n"


def plan(version: str) -> tuple[dict[Path, str], str]:
    previous = previous_release(version)
    old = projects(previous) if previous else {}
    # The request tag supplies a stable date even if a failed job runs tomorrow.
    day = git("for-each-ref", "--format=%(creatordate:short)",
              f"refs/tags/release/{version}") or date.today().isoformat()
    edits = {}
    notes = []
    for path, project in projects("HEAD").items():
        name, current = project["name"], project["version"]
        log = path.with_name("CHANGELOG.md")
        if path.is_symlink() or log.is_symlink():
            raise ValueError(f"refusing to write through a symlink in {path.parent}")
        if previous and path in old:
            if old[path]["version"] != current:
                raise ValueError(f"{path} version changed outside a release")
            level, entries = changes(path.parent, previous)
            if not entries:
                continue
            new = increment(current, level)
        else:
            # A package joining later keeps the starting version it declares.
            new = INITIAL_VERSIONS.get(name, current) if not previous else current
            entries = [f"- First tagged release. {project.get('description', '')}".rstrip()]
            if not previous and new != current:
                # Start at the commit that removed this package's individual
                # version. Record the intervening work without bumping it.
                shared = git("log", "-1", "--format=%H", f'-Sversion = "{new}"',
                             "HEAD", "--", str(path))
                if shared:
                    _, pending = changes(path.parent, shared)
                    entries.extend(pending)

        if new != current:
            source = git("show", f"HEAD:{path}", raw=True)
            text, replacements = re.subn(rf'^version = "{re.escape(current)}"$',
                                         f'version = "{new}"', source, count=1, flags=re.M)
            if replacements != 1 or tomllib.loads(text)["project"]["version"] != new:
                raise ValueError(f"cannot update [project].version in {path}")
            edits[path] = text
        edits[log] = changelog(log, name, f"## {new} - {day}", entries)
        notes.append("\n".join([f"## {name} {new}", "", *entries]))
    if not edits:
        raise ValueError("no packages changed since the previous release")
    return edits, "\n\n".join(notes)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", help="bundle version, e.g. 1.0.0")
    parser.add_argument("--prepare", action="store_true", help="write pyproject.toml and CHANGELOG.md")
    args = parser.parse_args()
    try:
        if git("rev-parse", "--show-prefix"):
            raise ValueError("run from the repository root")
        if args.prepare and git("status", "--porcelain"):
            raise ValueError("prepare requires a clean checkout")
        edits, notes = plan(args.version)
        if args.prepare:
            for path, text in edits.items():
                path.write_text(text)
        print(notes)
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
