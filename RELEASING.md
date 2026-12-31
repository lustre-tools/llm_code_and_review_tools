# Releasing the tools

The [Release workflow](.github/workflows/release.yml) builds and tests one
wheel for the whole toolkit. It can run on a schedule or on demand.

| Trigger | Commit on `main` | Tags | Where to get the wheel |
| --- | --- | --- | --- |
| Scheduled check with changes | `Snapshot vX.Y.Z` | None | Actions artifact |
| Run workflow, publish unchecked | `Snapshot vX.Y.Z` | None | Actions artifact |
| Run workflow, publish checked | `Release vX.Y.Z` | `vX.Y.Z` | GitHub Releases |
| `make release` | `Release vX.Y.Z` | `release/X.Y.Z` and `vX.Y.Z` | GitHub Releases |

## One-time setup

* Enable GitHub Actions. Restrict creation of `release/*` tags to
  maintainers using a [tag ruleset](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets).
  Protect both `release/*` and `v*` against updates and deletion.
* The publish job needs `contents: write` and permission to fast-forward
  `main`. Public releases also need permission to create `v*` tags
  and publish GitHub Releases. Check branch and tag rules before the
  first release. If `main` requires a PR or signed
  commits, the default Actions token may be unable to push. Keep those
  protections and arrange an approved release identity before using this
  workflow. Build and tests only have read access.
* [Manual workflow runs](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/manually-run-a-workflow)
  are available to repository writers. They bypass the request tag, so
  review who can run the workflow as well as who can create `release/*`.

## Schedule snapshots

In **Settings → Secrets and variables → Actions → Variables**, add the
repository variable `RELEASE_INTERVAL_DAYS`. Set it to a positive integer
such as `14`. Unset it or use `0` to disable the schedule. Each fork opts
in separately. A repository with no release history needs a manual first
release with an explicit version.

Actions checks `main` daily at 06:17 UTC. The interval counts UTC calendar
days since the latest snapshot or public release commit. A release on
January 20 makes the next 14-day check eligible on February 3. If there
are no package changes, the check succeeds without building or advancing
the date. It checks again the next day. A failed build also leaves the
date alone. Only a successful push to `main` starts a new interval.

Download a snapshot from the successful run's **Artifacts → release**.
[Actions artifacts](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/download-workflow-artifacts)
expire. The version history and changelogs stay in Git.

## Release on demand

Both manual paths ignore the interval. Under **Actions → Release → Run
workflow**, select `main`. Leave `version` blank to compute the bundle
version or supply `X.Y.Z`. Enter space-separated major steps such as
`lreview:major jira-tool:major` in `steps`. Publishing is enabled by
default. Clear `publish` to create a snapshot. Select `dry_run` to print
the plan in the preparation log without building or writing anything.

To publish from the command line after merging, run one of these
commands in a checkout with Python 3.11 or later.

```bash
make release                          # every changed tool: one minor step
make release VERSION=1.0.0            # choose the bundle version
make release STEPS="lreview:major"    # lreview: major, the rest: minor
```

`make release` fetches, previews `origin/main` in a scratch worktree
(your checkout and branch are not touched), asks, then pushes the
annotated request tag `release/X.Y.Z` with the major steps in its
message. With package changes the bundle version advances one minor
step from the last snapshot or public release, or one major step if a
tool takes one. Use `VERSION=X.Y.Z` to override it. Answer no, change
`STEPS`, and run it again until the preview is right.

These commands preview a major step on HEAD and request it on `origin/main`.

```bash
make release-preview VERSION=2.0.0 STEPS="lreview:major"   # previews HEAD
git tag -a release/2.0.0 -m "Release 2.0.0

lreview: major" origin/main
git push origin refs/tags/release/2.0.0
```

A bundle version such as `0.8.0` may contain `jira-tool 0.8.0`,
`gerrit-cli 0.8.0` and `lreview 0.7.0` (unchanged). Use the package
version for compatibility checks.

### Publish a snapshot

If no package changed since the latest snapshot, `make release` or a
manual public run with a blank version promotes that version. A higher
bundle version is also allowed. CI rebuilds and tests the wheel and
records a public release commit even if the tree is unchanged. No tool
gets a second version bump or changelog entry. With new package changes
the bundle version must advance. Public notes include the changes from
every snapshot since the previous public release, plus any new changes.

A major step can still be named after a snapshot took the changes:
`make release STEPS="lreview:major"` moves lreview from the snapshot's
`0.8.0` to `1.0.0`, even if nothing in it changed since. Its changelog
gets a short `1.0.0` section that points to the ones below. A tool that a
pending snapshot already gave a major step does not get a second one.

## Package versions and changelogs

The first release starts every existing tool at `0.7.0`. This keeps
versions moving forward from the shared `0.6.x` builds already reported
to telemetry. The wheel has its own version, such as `1.0.0`.

CI writes `0.7.0` to each tool's `pyproject.toml` and first `CHANGELOG.md`
heading. The initial section lists changes since that tool adopted the
shared version. Earlier commits contribute notes without raising the
starting version. Older changelog sections are preserved. A package
already above `0.7.0` keeps its higher version.

Run `./install.sh` after pulling the release commit to refresh editable
package metadata. A package added after the first release keeps the
initial version declared in its own `pyproject.toml`. Directories with
only test configuration, including `patch_shepherd`, have no package.

Subsequent releases compare each package directory with the most recent
snapshot or public release. CI follows the bot's `Snapshot vX.Y.Z` and
`Release vX.Y.Z` commits on the first-parent history of `main` back to
the latest reachable release tag. A fork that inherited the upstream
release commit can start from it even if the tag is absent.
The comparison includes tests, docs and packaging files and skips
the generated `CHANGELOG.md`. A change confined to
`llm_tool_common` advances only that package. A change to a shared public
interface may also require adapting callers and updating their dependency
constraints. Review these together before tagging.

Write commit subjects for users and name the tool, as in
`jira: handle an empty search result`; no Conventional Commits prefixes
and no version markers in commits. Each subject goes into the changelog
of the packages whose files the commit touches, whatever the subject
names. The entry links the pull request whose merge brought the
commit in (or a squash subject's `(#N)`); a commit pushed straight to
`main` shows its hash.

Versions follow [SemVer](https://semver.org/) numbers and need no
markers:

* **Patch, per commit.** In a git checkout every commit to a package's
  directory since its release is one patch step: `--version` shows
  `0.7.5_g<sha>` for the 5th, telemetry `0.7.5` (commits on `origin/main`
  only). The generated `CHANGELOG.md` does not count. Nothing is written
  to `pyproject.toml` between releases.
* **Minor, per release.** A release takes every changed package one
  minor step, `0.7.5` to `0.8.0`. Released versions end in `.0`.
* **Major, when the maintainer says so**, in the manual workflow's
  `steps` field or in the request tag's message, one line each:

```
Release 2.0.0

lreview: major
```

A name that is not a package changed since the previous public release
stops the release. A request tag must be annotated (`git tag -a`).

Merge commits are omitted from the notes. When the net diff of a package is
empty, its version and changelog stay unchanged. A public release needs
package changes or an unpublished snapshot. Leave version lines and changelogs
alone in ordinary PRs.

A wheel reports its packages' release versions. A checkout reports the
release plus its commits as above, `--version` with the commit it runs.

## What the workflow publishes

The workflow prepares versions and notes, then rebuilds the complete
toolkit from the staged Git tree.
Even a release changing only Jira includes all commands, their package
data and the shared code. The build needs no earlier release downloads.
CI installs the wheel, runs `pip check`, compares the embedded inventory
and every command's `--version` with the prepared projects, and runs
`make unit-test`. The publish job verifies checksums, regenerates the
release files in a fresh checkout and compares its Git tree ID with the
tested tree. For a snapshot it pushes only the commit. For a public
release it pushes the release commit and annotated tag
[atomically](https://git-scm.com/docs/git-push#Documentation/git-push.txt---atomic).
It then publishes one GitHub Release with per-tool notes and three assets.
There is no PyPI upload.

* `llm_code_and_review_tools-1.0.0-py3-none-any.whl` installs the complete
  toolkit. Its version is the bundle version.
* `versions.json` is the same inventory embedded in the wheel. Its
  `release` field identifies the bundle and `tools` maps each distribution
  name to its individual version.
* `SHA256SUMS` covers the wheel and the inventory. Download all three
  files and run `shasum -a 256 -c SHA256SUMS` to check them.

## Installing a fixed release

Follow the [wheel installation instructions](README.md#fixed-release).
Keep the wheel and editable installs in separate environments because
they provide the same Python modules and commands. The wheel includes
`llm-tool-common` and the repository's `gerrit-cli`. Pip resolves only
external dependencies. Their versions can vary between installations.
To include the optional Linux vmcore dependency, run

```bash
python -m pip install './llm_code_and_review_tools-1.0.0-py3-none-any.whl[drgn]'
```

The Git checkout remains the way to use `./install.sh --update`, automatic
updates and linked skills. A wheel installation has no Git update step.
External agents and review prompts for `lreview` still require setup.

## Recovery

* All three triggers share the same concurrency group. If `main` advances
  during the build, the push fails without overwriting the new commit.
  Start a fresh run on the new tip or wait for the next scheduled check.
  When using request tags, use a fresh request number.
* For a transient failure, rerun the workflow from the Actions page.
  If the final tag already exists, the workflow verifies its parent,
  tree and membership in `main` before resuming the GitHub upload.
  A published release is left alone. Fix released code with a new tag.
