#!/usr/bin/env bash
# PMC passages wrapper: thin shell over `python -m episteme.data.pmc.load_passages`, which
# parses the JATS XML under <raw>/pmc/oa_comm/xml into passages and loads them into
# episteme.article_passage, one transaction per PMC id bucket (restartable by marker).
# Run it after `pmc load` (a file whose article is not loaded is counted, not loaded).
# run_pipeline.sh passes --max-files N and --force through "$@".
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

exec "$PY" -m episteme.data.pmc.load_passages "$@"
