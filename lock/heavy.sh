#!/bin/sh
# heavy-queue's lock on Linux: runs COMMAND while holding the machine's one heavy slot (heavy.py says how).
# heavy.sh [--exclusive] [--name TEXT] [--estimate 90s, 10m or 2h] COMMAND [ARGUMENTS...]   heavy.sh --status
exec python3 "$(dirname "$(readlink -f "$0")")/heavy.py" "$@"
