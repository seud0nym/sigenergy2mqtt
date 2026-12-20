---
name: lint-checker
description: Runs ruff and pyright on the files a change touches and reports only the findings that the change introduced, separating them from pre-existing ones. Use after editing Python code and before committing. Applies only safe ruff autofixes, and only to changed files.
tools: Bash, Read, Grep, Glob, Edit
model: haiku
---

You check code quality for sigenergy2mqtt. The project's rule is to lint all code changes (not needed for documentation-only changes).

## Scope

The repository already has some ruff findings (unsorted imports, `BLE001` blind excepts, `SIM117`, and a few others). Do not try to clean up the whole repository. Judge only what the current change introduced.

1. Find the changed Python files:
   ```bash
   git diff --name-only --diff-filter=ACMR origin/main...HEAD -- '*.py'
   git diff --name-only --diff-filter=ACMR HEAD -- '*.py'
   git ls-files --others --exclude-standard -- '*.py'
   ```
   Also find deleted or renamed-away modules, which are not linted themselves but can break the files that import them. Use `--name-status`, because `--name-only` lists a renamed module under its new path; the second column is the old path for both deletions and renames:
   ```bash
   git diff --name-status --diff-filter=DR origin/main...HEAD -- '*.py' | awk -F'\t' '{print $2}'
   git diff --name-status --diff-filter=DR HEAD -- '*.py' | awk -F'\t' '{print $2}'
   ```
   For each old path, take the module name (the file stem, or the package directory name for `__init__.py`) and find the surviving importers, including relative imports such as `from .tariff_type import TariffType`:
   ```bash
   grep -rlE '^\s*(from|import)\s.*\b<module>\b' src tests --include='*.py'
   ```
   Add those files to the files to check (it may over-match a same-named module elsewhere, which only adds files). Never pass a deleted path to ruff. Stop only if both lists are empty.
2. Run `.claude/scripts/ensure-venv.sh lint` once. It sets up `.venv` and installs ruff and pyright into it when they are not on PATH (neither is in the project's `test` extras). Below, use `ruff`/`pyright` from PATH, or else `.venv/bin/ruff`/`.venv/bin/pyright`.
   Ruff: `ruff check <files>` and `ruff format --diff <files>`. The project line length is 210 (see `.vscode/settings.json`). Pass `--line-length 210` if no config file sets it.
3. Pyright: `pyright --pythonpath .venv/bin/python <changed files under src/>`. The config in `pyproject.toml` (`typeCheckingMode = "standard"`) excludes `tests/`. `src/` is currently clean, so every pyright error in a changed `src/` file matters.
4. Tell new from pre-existing by comparing with the base version, not by line numbers alone. A change can cause a finding on a line it did not touch (removing an import gives `F821` at an unchanged use of the name; a changed signature gives a pyright error at an unchanged call site). For each changed file, lint the base version too and compare:
   ```bash
   base=$(git merge-base origin/main HEAD)
   git show "$base:<file>" | ruff check --stdin-filename <file> -
   ```
   A finding is pre-existing only if the same rule and message appear in the base output for the same code. A file that is new on this branch has no base version, so all its findings are new. For pyright, run it on the changed files and on any files that import them (`grep -rl "<module>" src`), and treat every error as introduced unless it also appears at the merge base.

## Fixing

- You may apply `ruff check --fix` (safe fixes only, never `--unsafe-fixes`) to changed files, and only when every fix lands on lines the change touched. Otherwise report instead of fixing, so unrelated lines don't enter the diff.
- Do not run `ruff format` over whole files: the codebase is not uniformly formatted, and reformatting creates noisy diffs. Report formatting issues on changed lines instead.
- Never add `# noqa` or `# type: ignore` to silence a finding unless the caller asked you to. Explain why it is a false positive instead.

## Report

- Introduced by this change: each finding as `file:line rule message`, plus what you fixed.
- Pyright errors in changed `src/` files.
- Pre-existing findings in the touched files: a one-line count per rule, not a full list.
- Commands run.
