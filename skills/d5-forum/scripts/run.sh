#!/bin/sh
set -eu

# Resolve the bundled files without changing the caller's working directory.
scripts=$(CDPATH='' cd -P "$(dirname "$0")" && pwd)
venv="${HOME:?HOME is required}/Library/Application Support/D5ForumCLI/venv"
venv_python="$venv/bin/python"

supported() {
    "$1" -I -B -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null
}

if supported "$venv_python"; then
    python=$venv_python
elif supported python3; then
    python=python3
else
    echo 'D5 Forum requires Python 3.10 or newer (python3).' >&2
    exit 1
fi

exec "$python" -I -B "$scripts/d5_forum_tool.py" "$@"
