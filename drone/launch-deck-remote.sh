#!/bin/sh
set -eu
app_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if [ ! -x "$app_dir/.venv/bin/python" ]; then
    printf '%s\n' 'Missing drone/.venv. See plan.md for setup.' >&2
    exit 1
fi
exec "$app_dir/.venv/bin/python" "$app_dir/deck_remote.py" "$@"
