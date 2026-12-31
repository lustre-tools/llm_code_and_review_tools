# patchmap changelog

## 0.8.0 - 2026-12-31

- patchmap set: refuse a set whose key matches several rows ([#87](https://github.com/lustre-tools/llm_code_and_review_tools/pull/87))
- version: each commit to a tool since its release is a patch step ([#84](https://github.com/lustre-tools/llm_code_and_review_tools/pull/84))

## 0.7.0 - 2026-12-21

- First tagged release. Which agent session owns which patch, branch and worktree
- feat(release): ship one wheel with per-tool versions and changelogs (7d2dba7fae2c)
- patchmap: "list" is another name for "show" (195447f326af)
- patchmap: keep landed and abandoned rows for seven days (19c2f5dc134f)
- patchmap: one map per host, read together over ssh (a99e6949a7e2)
- patchmap: keep a row's owner when another session updates it (188809ae5911)
