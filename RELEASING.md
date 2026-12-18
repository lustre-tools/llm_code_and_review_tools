# Releasing the tools

A maintainer pushes one **request tag** on the tip of `main`. GitHub
Actions builds the packages and advances `main` by one release commit.
The **release tag** points to that commit, so its sources, changelogs
and wheels all have the same package versions. The request tag stays
on the original commit.

## One-time setup

* Enable GitHub Actions. Restrict creation of `release/*` tags to
  maintainers using a [tag ruleset](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets).
  Protect both `release/*` and `v*` against updates and deletion.
* The publish job needs `contents: write` and permission to fast-forward
  `main`, create `v*` tags and publish GitHub Releases. Check branch and
  tag rules before the first release. If `main` requires a PR or signed
  commits, the default Actions token may be unable to push. Keep those
  protections and arrange an approved release identity before using this
  workflow. Build and tests only have read access.

## Request a release

After merging the changes, use a full checkout with Python 3.11 or later.
For the first release run

```bash
git switch main
git fetch origin --tags
git merge --ff-only origin/main
make release-preview VERSION=1.0.0
git tag -a release/1.0.0 -m "Release 1.0.0" origin/main
git push origin refs/tags/release/1.0.0
```

The preview reads committed changes at HEAD. Check that HEAD matches
`origin/main` before relying on it. For subsequent releases choose a
higher bundle number in `X.Y.Z` form with no leading zeros. For example,
`release/1.0.1` may contain `jira-tool 0.6.0`, `gerrit-cli 0.2.116` and
`lreview 0.2.71`. Use the package version for compatibility checks.

## Package versions and changelogs

The first tag restores each package's last individual version before
the switch to the shared `0.6.0`. The one-time snapshot in
[`INITIAL_VERSIONS`](scripts/release.py) comes from `f3826fa^` and, for
`patchmap`, `447e255^`. CI writes that number directly to the package's
`pyproject.toml` and first `CHANGELOG.md` heading. The initial section
describes the package and lists its changes since it switched to the
shared version. Older changelog sections are preserved. The first tag
applies no increment, regardless of earlier commit messages.

These versions are lower than `0.6.0`. For example, the first bundle
`v1.0.0` ships `gerrit-cli 0.2.115`, `jira-tool 0.5.25` and
`lreview 0.2.71`. Run `./install.sh` after pulling the release commit
to refresh editable package metadata. When using wheels, install the
specific files from the release. A newly added package keeps the initial
version declared in its own `pyproject.toml`. Directories with only
test configuration, including `patch_shepherd`, have no package.

Subsequent releases compare each package directory with the latest
reachable `vX.Y.Z` tag. The comparison includes tests, docs and packaging
files and skips the generated `CHANGELOG.md`. A change confined to
`llm_tool_common` advances only that package. A change to a shared public
interface may also require adapting callers and updating their dependency
constraints. Review these together before tagging.

Write commit subjects for users. The [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/)
markers determine the [SemVer](https://semver.org/) increment. The highest
impact wins for each package. File paths decide which packages a commit
affects, even when the subject has a scope.

| Commit example | From 1.2.3 |
| --- | --- |
| `fix(jira): handle an empty search result` | 1.2.4 |
| `feat(gerrit): add a filter for reviewers` | 1.3.0 |
| `feat(cli)!: remove a command` or a `BREAKING CHANGE:` footer | 2.0.0 |
| `jira: improve error messages` or other unmarked commits | 1.2.4 |

Use the markers on commits that land, including squash subjects. Merge
commits are omitted from the notes. When the net diff of a package is
empty, its version and changelog stay unchanged. A release with no package
changes stops before publication. Leave version lines and changelogs
alone in ordinary PRs.

Before the first release the shared CLI helpers still display legacy
Git build numbers. Starting with the first tag, `--version`, `describe`
where available, and telemetry report the corresponding package version,
including `0.x` releases.
Use `git rev-parse HEAD` to identify a development checkout precisely.

## What the workflow publishes

The [release workflow](.github/workflows/release.yml) prepares versions
and notes, then builds wheels for changed packages. It copies unchanged
wheels from the previous release after checking their SHA-256 digests.
Keep those assets available. A missing wheel or mismatched checksum
stops the build. CI installs the complete set, checks every console
script with `--version` and runs `make unit-test`. The publish
job regenerates the same files in a fresh checkout and verifies the Git
tree ID against the build. It pushes the release commit and annotated tag
[atomically](https://git-scm.com/docs/git-push#Documentation/git-push.txt---atomic).
It then creates the GitHub Release with per-package notes, wheels,
`versions.json` and `SHA256SUMS`. There is no PyPI upload.

When installing wheels, use the matching `llm_tool_common` and
`gerrit_cli` wheels from the release alongside their consumers. An
unrelated project owns the `gerrit-cli` name on PyPI. The normal
`./install.sh` checkout workflow still works.

## Recovery

* If `main` advances during the build, or the Git server refuses either
  update, neither ref is published by that push. For a changed tip, use
  a fresh request number after checking the new commits.
* For a transient failure, rerun the workflow from the Actions page.
  If the final tag already exists, the workflow verifies its parent,
  tree and membership in `main` before resuming the GitHub upload.
  A published release is left alone. Fix released code with a new tag.
