# Next sessions: short-lived todo

Written on 2026-12-04 at the end of a local session. The next sessions run in the cloud and cannot read that computer's files, so this file carries the hand-over. Delete it once its list is done or moved into fork issues: open work belongs in the fork's GitHub issues (AGENTS.md), not in a task file.

## State of `develop`

- Version 0.14.0 is on `develop` and not released yet. The version bump and `?v=0.14.0` are done, and `release_notes_v0.14.0.md` covers everything through #135. Releasing is the owner's step: merge `develop` into `stable`.
- No pull request is open.
- Every planned pull request of #52 is merged. The 2026-12-04 comment on #52 maps each step to its pull request.
- The full soundness review of 2026-12-02 stays on the owner's computer. Every item from it is a fork issue, and only #54 is left.

## Next, in order

1. **Live checks.** These need the owner's live Home Assistant. Never run anything against PGE or a live Home Assistant without the owner.
   - #52: the checks in its 2026-12-04 comment. Close #52 when they pass.
   - #19 (fall-back DST day): the 2026-12-04 comment says what to capture first, and the planned fix for each answer.
   - #113 item 2: the 2026-12-04 comment lists what to capture before choosing a rule.
   - #100 option 2 (read the real balance field) and #86 (duck curves empty until Billing opens): both need live data.
   - #42: live checks left from 0.12.22.
   - The "Needs a live check later" sections of the merged pull requests #81, #101, #103, #109, #111, #112, #115-#124, #126-#129 and #132-#134. To list them: `gh pr list --repo ascasso/homeassistant-pge --state merged --limit 60 --json number,body --jq '.[] | select(.body | test("Needs a live check"; "i")) | .number'`, then `gh pr view N --repo ascasso/homeassistant-pge --json body --jq .body`.
2. **#54:** split the panel one tab at a time, starting with Time of Day. This is the last item of the soundness review's order of work. The owner checks `/pge` in a browser after each step.
3. **Not started, no order set:** #22, #23, #24, #34, #36, #40, #41, #66 and #110. For #110 (tests that sometimes hang), #127 added a 120 s stack dump and a 15-minute CI limit; the cause is still unknown.

## Noted in pull requests, not filed yet

File each as an issue, or fix it with the next change nearby:
- `coordinator.py`: `_IMPORT_NOT_RUN_MESSAGES[DEFERRED]` still says "checkpoint not saved". Only a coarse import reaches it now (#126, #134).
- `async_backfill_range` labels any failed job-start login "Authentication failed" in the sync status, a Cognito 503 included (#133).
- `billing_sync` soft-fails each detail operation on its own. If the token expires during an outage, each one could try its own login (#133).
- `portal_auth._classify_cognito_error`: the `status >= 500` branch can now be reached only through an `InternalErrorException` type (#133).
- Some test helpers still build `hass` as a bare `MagicMock()`, against the AGENTS.md rule: `_make_coordinator` in `test_coordinator.py` and in `test_backfill_auth_abort.py` (#126, #133). `test_coordinator.py` also still mocks `async_start_reauth_if_available`, which the code no longer calls after #132.

## Working rules that were only in local agent memory

AGENTS.md has most of the rules. These were only in the local agent memory, which cloud sessions cannot read:
- **Merging.** The owner merges every pull request. Never merge or turn on auto-merge without the owner's explicit OK in the current conversation (also in AGENTS.md).
- **Codex reviews.** Codex (`chatgpt-codex-connector[bot]`) reviews a pull request when it opens.
  - After pushing a fix, comment `@codex review` and wait for its review of the new head commit.
  - Its summary comment carries a `codex-review-state:v1` JSON with the reviewed commit and whether it found anything.
  - Findings are review comments: `gh api repos/ascasso/homeassistant-pge/pulls/N/comments`, filtered on user `chatgpt-codex-connector[bot]`. Reply in the thread after fixing.
- **Pushed branches.** Never force push or rebase a pushed branch: merge `develop` into it instead. Never delete a remote branch.
- **Batches.** Fix branches carry no version bump and leave the release notes alone. A separate notes pull request adds the bullets for a batch.
- **Pull request text.**
  - Write `Closes #N` on its own line, or `Part of #N` for one step of a larger issue.
  - End the body with the Claude Code line and no session link.
  - Commits carry `Co-Authored-By` only, no `Claude-Session` trailer.
- **Subagents.** Fixes go to subagents on Opus or Sonnet at high effort, never Fable, with one branch per fix.
- **Pasted text.** Text the owner will paste into another tool is plain ASCII.
- **Before every push:**
  - `bash scripts/run_tests.sh`;
  - `tests/recorder/test_end_to_end.py`, three times;
  - both ruff commands from AGENTS.md;
  - `node scripts/check_frontend_types.mjs`, for frontend changes.
