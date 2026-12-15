# sigenergy2mqtt

Instructions for Claude Code in this repository.

## CodeRabbit review comments

CodeRabbit reviews every PR and fixes its own findings with its Fix comments feature. Hand them back to it; do not
fix them yourself.

- Never edit code to address a review comment from `coderabbitai`, and never resolve a CodeRabbit thread you want
  fixed: Fix comments skips resolved threads.
- To decline a CodeRabbit comment (out of scope, or wrong), reply with the reason and resolve its thread *before*
  triggering Fix comments, so CodeRabbit does not apply it.
- Trigger the fixes with one PR comment (REST, which works in local and cloud sessions):
  `gh api repos/{owner}/{repo}/issues/<pr>/comments -f body="@coderabbitai fix comments"`.
  To fix a single finding, post the same text as a reply in that review thread instead.
- Then wait without pushing, checking the Fix comments task result every minute or two for up to 15 minutes. A PR
  head SHA change alone does not identify its fix commit. If the task is still running, report it as pending; do not
  pull or test a commit. If it applied no fixes, report that result. Once it delivers fixes, identify their commit SHA
  from the task result and verify the commit belongs to that task before fetching it. Check out that exact commit in
  a clean worktree, run the build and tests against it, and report the result. If the commit cannot be identified,
  report that and wait for clarification. If it breaks the build, say so; CodeRabbit delivers its fixes even when its
  own verification fails.
- Never post `@coderabbitai autofix`: without `stacked pr` it turns on continuous, billed Autofix.
- CodeRabbit findings that are not in review threads (nitpicks and outside-diff comments in the review body) are not
  covered by Fix comments: list them in your report for the user instead of fixing them.
- If the PR has merge conflicts, post `@coderabbitai resolve merge conflict` and wait without pushing until the
  resolution commit lands or CodeRabbit declines. If resolution aborts, retry once the branch is stable. After a
  resolution commit lands, retry Fix comments.
- Fix the code yourself only when Fix comments cannot run (CodeRabbit declines conflict resolution; the PR is from a
  fork; CodeRabbit says Fix comments is disabled or rate-limited) or the user asks you to, and say which applied.
- Comments from human reviewers and other bots, and CI failures, are handled as usual.
