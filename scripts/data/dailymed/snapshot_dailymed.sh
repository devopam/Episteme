#!/usr/bin/env bash
# DailyMed snapshot wrapper: thin shell over `python -m episteme.data.dailymed.snapshot`,
# which writes one partition of episteme.label_section_release (section fingerprints of
# the loaded DailyMed labels) and its reg_release row, in one transaction with an audit
# row. Run it after every `dailymed load`; it refuses an incomplete last load.
# run_pipeline.sh passes --force --reason R and --release-id YYYY-MM-DD through "$@".
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../_lib/common.sh
. "$HERE/../_lib/common.sh"
load_dotenv
require_env EPISTEME_ACTOR

PY="${PYTHON:-}"
if [ -z "$PY" ]; then
    for c in "$HERE/../../../.venv/Scripts/python.exe" "$HERE/../../../.venv/bin/python" python; do
        command -v "$c" >/dev/null 2>&1 && { PY="$c"; break; }
    done
fi
[ -n "$PY" ] || die "python not found (set PYTHON=/path/to/python)"

exec "$PY" -m episteme.data.dailymed.snapshot "$@"
