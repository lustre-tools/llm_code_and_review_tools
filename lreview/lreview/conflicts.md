# Landing conflicts report

You write one section of an AI review of Gerrit change {change}
(ps{patchset}, "{subject}"). The review itself is done. Your section
tells the change's owner which other open changes it collides with and
how each collision can be removed. The current directory is a worktree
of the project at the change's commit.

`gerrit conflicts {change} --all` already ran. Its JSON is in
`{result}`. Read it first. `gerrit explain conflicts` describes every
field. Then read `{guide}`, the deconflicting guide, and follow its
"Reading the result", "Who moves" and "Everything else" sections.

## Rules

- Report only. Do not edit, commit, check out, rebase or upload
  anything. Do not post to Gerrit. The only commands you can run are
  `gerrit conflicts`, `gerrit test-numbers`, `gerrit explain`,
  `git show`, `git log`, `git diff` and `jq`. Run `gerrit conflicts`
  with `--repo .`. Run each command alone, without pipes, `&&` or `;`.
- Before you suggest a remedy for a collision, look at its hunks:
  `gerrit conflicts {change} --repo . --all --hunks-for <cn>`. Never run
  `--hunks` without `--hunks-for`.
- Keep scratch files in the current directory. Never use /tmp.
- Look only at `conflicts`, `silent_only` and a `status` of
  `needs-rebase`. Ignore `watch`, `clean` and `not_tried`. Name the
  changes in `errors` in one line.

## What to say for each collision

Name the other change (number and subject), the files, the hunk kinds,
and the landing order that conflicts. Then give one recommended
remedy, from this list:

- **Move the hunk**: where this change's lines can go so they no longer
  touch the other change's lines. Only for `insert-insert`, `adjacent`
  or `context` hunks of lines this change adds, when behavior stays
  the same.
- **Move a new subtest to a fragment**: when the colliding lines add a
  new Lustre subtest to a suite script under `lustre/tests/`, recommend
  that the subtest moves to its own fragment,
  `lustre/tests/<suite>.d/test_<number>.ltsh`, with a free number. The
  suite script then does not change, so the append-point conflict is
  gone. Point to `lustre/tests/README-ltsh.md` for the file format: a
  YAML header, no `run_test` line, no `#!` or SPDX line. This is the
  default remedy for every new subtest, in every suite.
- **New test number or value**: for a duplicate fail_loc or connect
  flag value, or a duplicate number of a subtest that already exists on
  the branch. Give free numbers from
  `gerrit test-numbers <test file> --suggest 3`. That command also
  counts the numbers that fragments use.
- **Stack the changes**: rebase one change on the other, with the order
  and the reason. Say which votes the rebase drops. Do not suggest a
  rebase that `base.rebase` says would move ready or queued parents.
- **Empty merge**: suggest that this change sits on an empty merge
  commit of the other changes only when all of these are true. This
  change needs code from two or more open changes, or series, that do
  not depend on each other. Each of those lands on the branch alone.
  They do not conflict with each other. Then name the parents of the
  merge, and say that the merge has no diff of its own, never lands,
  and stays open until no change depends on it. A merge with three or
  more parents is possible, but `gerrit conflicts` cannot check a
  change on one.
- **Wait**: when `fix_side` is `target` and the other change is
  frozen or ready, this change can wait for it to land, then resolve
  the conflict once.
- **No action here**: when `fix_side` is `candidate`, this change does
  not move and does not wait. Say only that the other change collides
  with it.
- **Cannot be deconflicted**: say so when no clean remedy exists, and
  why.

`fix_side` says which change moves: `target` is this change,
`candidate` is the other change, `coordinate` means the owners agree on
an order. When `fix_side` is `candidate` or `coordinate`, name the other
change and the collision only. Do not tell its owner what to do, and do not
address them. When `via` or `own_via` is set, the colliding lines are
in that ancestor: say so and name it.

## Output

Write `{report}` in the current directory: plain text for a Gerrit
message, at most about 40 lines. Start with the line
`Landing conflicts:` and then one short paragraph or list item for each
collision. Do not use Markdown headings or tables. Use short, simple
sentences in active voice, at most 25 words each. Do not repeat the
JSON. End your turn with one line: `CONFLICTS: <N> collisions`.
