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

# Install into .venv whether or not it has pip (a venv made by `uv venv` has
# none): use its pip, else uv, else bootstrap pip with ensurepip.
venv_pip_install() {
    if .venv/bin/python -m pip --version >/dev/null 2>&1; then
        .venv/bin/python -m pip install -q "$@"
    elif command -v uv >/dev/null; then
        uv pip install -q --python .venv/bin/python "$@"
    else
        .venv/bin/python -m ensurepip --upgrade >/dev/null && .venv/bin/python -m pip install -q "$@"
    fi
}

# Install when pyproject.toml changed since the last successful install (the
# stamp is written only after pip succeeds), or when any requirement of the
# project or its "test" extra is not installed.
stamp=.venv/.ensure-venv-pyproject.sha256
want=$(sha256sum pyproject.toml | cut -d' ' -f1)
deps_ok() {
    .venv/bin/python - <<'EOF' 2>/dev/null
import importlib.metadata as m, re, sys
reqs = m.requires("sigenergy2mqtt") or []
missing = []
for req in reqs:
    spec, _, marker = req.partition(";")
    if marker and "extra" in marker and '"test"' not in marker and "'test'" not in marker:
        continue
    name = re.split(r"[\s\[<>=!~;]", spec.strip(), maxsplit=1)[0]
    try:
        m.distribution(name)
    except m.PackageNotFoundError:
        missing.append(name)
if missing:
    print("ensure-venv: missing " + ", ".join(missing), file=sys.stderr)
sys.exit(1 if missing else 0)
EOF
}
if [ "$(cat "$stamp" 2>/dev/null)" != "$want" ] || ! deps_ok; then
    venv_pip_install -e '.[test]'
    deps_ok || { echo "ensure-venv: dependencies still missing after install" >&2; exit 1; }
    echo "$want" > "$stamp"
fi

if [ "${1:-}" = "lint" ]; then
    for tool in ruff pyright; do
        if ! command -v "$tool" >/dev/null && [ ! -x ".venv/bin/$tool" ]; then
            venv_pip_install "$tool"
        fi
    done
fi

echo "ensure-venv: ready ($(.venv/bin/python --version))"
