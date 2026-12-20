#!/usr/bin/env bash
# Make sure .venv exists, runs Python >= 3.12 and has the test dependencies.
# Used by the subagents in .claude/agents/. Run from anywhere in the repository.
#
#   .claude/scripts/ensure-venv.sh        # project + test extras
#   .claude/scripts/ensure-venv.sh lint   # also make ruff and pyright available
#
# Creates .venv with the first suitable interpreter when it is missing, and
# completes an install that an earlier run left unfinished. Never deletes an
# existing .venv: if it is too old, it exits 1 and says so.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

supported='import sys; sys.exit(sys.version_info < (3, 12))'

if ! .venv/bin/python -c "$supported" 2>/dev/null; then
    if [ -e .venv ]; then
        echo "ensure-venv: .venv exists but is not Python >= 3.12; recreate it manually" >&2
        exit 1
    fi
    py=
    for candidate in python3.14 python3.13 python3.12 python3; do
        if command -v "$candidate" >/dev/null && "$candidate" -c "$supported"; then
            py=$candidate
            break
        fi
    done
    if [ -z "$py" ]; then
        echo "ensure-venv: no Python >= 3.12 interpreter found" >&2
        exit 1
    fi
    "$py" -m venv .venv
fi

if ! .venv/bin/python -c 'import sigenergy2mqtt, pytest, xdist, pytest_asyncio' 2>/dev/null; then
    .venv/bin/pip install -q -e '.[test]'
fi

if [ "${1:-}" = "lint" ]; then
    for tool in ruff pyright; do
        if ! command -v "$tool" >/dev/null && [ ! -x ".venv/bin/$tool" ]; then
            .venv/bin/pip install -q "$tool"
        fi
    done
fi

echo "ensure-venv: ready ($(.venv/bin/python --version))"
