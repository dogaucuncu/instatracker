#!/usr/bin/env bash
# Verification command for this repository.
#
# The Stop hook (~/.claude/hooks/verify-before-stop.sh) looks for this file
# first, runs it as `bash .claude/verify.sh` from the repository root, and
# treats exit code 0 as "verified". Without it the hook found no test command
# it recognised here — there is no pyproject.toml, Makefile or package.json at
# the root — so it ran nothing and every change went unverified.
#
# The suite is safe to run on every turn: the tests use a throwaway SQLite file
# in a temp directory and stub the Instagram layer, so they touch neither
# the real data/ directory (tests/conftest.py) nor the network.
#
# Run it by hand the same way the hook does:  bash .claude/verify.sh

set -uo pipefail

cd "$(dirname "$0")/.." || exit 1

# Preferred: uv builds (and caches) an environment with exactly the versions
# pinned in requirements-dev.txt on Python 3.14, the same way start.bat runs the
# app, so the suite never runs against whatever happens to be installed in some
# interpreter. UV_SYSTEM_CERTS makes uv trust the OS certificate store, which is
# where Norton puts the root it re-signs HTTPS with.
#
# After the tests, pyright type-checks backend/ (backend/pyrightconfig.json).
# PYRIGHT_PYTHON_IGNORE_WARNINGS stops it asking PyPI for a newer version on
# every run, which would need the network.
export PYRIGHT_PYTHON_IGNORE_WARNINGS=1
if command -v uv >/dev/null 2>&1; then
  cd backend || exit 1
  export UV_SYSTEM_CERTS=1
  uv run --quiet --no-project --python 3.14 \
    --with-requirements requirements-dev.txt -- python -m pytest tests -q || exit 1
  exec uv run --quiet --no-project --python 3.14 \
    --with-requirements requirements-dev.txt -- python -m pyright
fi

# Without uv: fall back to an interpreter that already has pytest installed.

# pytest is a development dependency (backend/requirements-dev.txt), so it may
# live in a virtual environment someone added, or in the Python 3.14 that
# start.bat uses. Take the first interpreter that can actually import it.
INTERPRETER=""
for candidate in \
  ".venv/Scripts/python.exe" \
  ".venv/bin/python" \
  "venv/Scripts/python.exe" \
  "venv/bin/python"
do
  if [ -x "$candidate" ] && "$candidate" -c "import pytest" >/dev/null 2>&1; then
    # Relative to backend/, which the suite is run from below.
    INTERPRETER="../$candidate"
    break
  fi
done

if [ -z "$INTERPRETER" ]; then
  # The Windows launcher pins the same 3.14 the application runs on; plain
  # "python" on Windows can be the Store stub, so it comes last.
  if command -v py >/dev/null 2>&1 && py -3.14 -c "import pytest" >/dev/null 2>&1; then
    INTERPRETER="py -3.14"
  elif command -v python3 >/dev/null 2>&1 && python3 -c "import pytest" >/dev/null 2>&1; then
    INTERPRETER="python3"
  elif command -v python >/dev/null 2>&1 && python -c "import pytest" >/dev/null 2>&1; then
    INTERPRETER="python"
  fi
fi

if [ -z "$INTERPRETER" ]; then
  echo "pytest bulunamadı, bu yüzden hiçbir test çalıştırılmadı." >&2
  echo "En kolayı uv'yi kurmak (winget install astral-sh.uv); bu betik onu bulunca gerisini kendisi yapar." >&2
  exit 1
fi

# The tests add backend/ to sys.path themselves and import config, database and
# services by their bare names, so they have to run with backend/ as the
# working directory.
cd backend || exit 1
$INTERPRETER -m pytest tests -q || exit 1
exec $INTERPRETER -m pyright
