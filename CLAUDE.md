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
- Then wait, without pushing to the branch, until CodeRabbit either pushes its fix commit (the PR's head SHA changes)
  or replies that it applied no fixes; check every minute or two, for up to 15 minutes. Pull its commit, run the
  build and tests, and report the result. If its commit breaks the build, say so; CodeRabbit delivers its fixes
  even when its own verification fails.
- Never post `@coderabbitai autofix`: without `stacked pr` it turns on continuous, billed Autofix.
- CodeRabbit findings that are not in review threads (nitpicks and outside-diff comments in the review body) are not
  covered by Fix comments: list them in your report for the user instead of fixing them.
- Fix the code yourself only when Fix comments cannot run (the PR has merge conflicts: post
  `@coderabbitai resolve merge conflict` first; the PR is from a fork; CodeRabbit says Fix comments is disabled or
  rate-limited) or the user asks you to, and say which applied.
- Comments from human reviewers and other bots, and CI failures, are handled as usual.
