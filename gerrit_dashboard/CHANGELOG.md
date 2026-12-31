# gerrit-dashboard changelog

## 0.8.0 - 2026-12-31

- gerrit-dashboard: do not fail just after midnight UTC ([#91](https://github.com/lustre-tools/llm_code_and_review_tools/pull/91))
- gerrit dashboard: the board updates in place, only what changed (90b45ba07887)
- gerrit dashboard: no second refresh queued behind the first (52b7e064fe8e)
- version: each commit to a tool since its release is a patch step ([#84](https://github.com/lustre-tools/llm_code_and_review_tools/pull/84))
- gerrit-dashboard: never fetch a change again just because a day passed ([#82](https://github.com/lustre-tools/llm_code_and_review_tools/pull/82))
- gerrit-dashboard: derive again also the changes a board no longer follows ([#81](https://github.com/lustre-tools/llm_code_and_review_tools/pull/81))
- gerrit-dashboard: after an extractor change, derive the whole history again ([#80](https://github.com/lustre-tools/llm_code_and_review_tools/pull/80))
- gerrit-dashboard: one refresh for the board and its Timeline ([#79](https://github.com/lustre-tools/llm_code_and_review_tools/pull/79))
- gerrit-dashboard: show names, not <GERRIT_ACCOUNT_n>, and what a removed vote was ([#79](https://github.com/lustre-tools/llm_code_and_review_tools/pull/79))

## 0.7.0 - 2026-12-21

- First tagged release. Gerrit attention dashboard for the Lustre CI
- perf(gerrit-dashboard): fetch a change's comments once, share what every board needs (dd8984758349)
- gerrit dashboard: a Timeline day is in time order (7c8afacfc9c9)
- gerrit dashboard: a Timeline that can replace Gerrit's email (e55cefd32c03)
- gerrit dashboard: a refresh fetches in full only what moved (f253aaac21fa)
- feat(release): ship one wheel with per-tool versions and changelogs (7d2dba7fae2c)
