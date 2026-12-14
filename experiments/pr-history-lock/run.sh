#!/usr/bin/env bash
# Compare repository locking in disposable copies. No DB or service needs to be running.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../.." && pwd)
venv=${LOCK_LAB_VENV:-"$repo/.venv"}
if [[ ! -x "$venv/bin/python" ]]; then
    echo "Create .venv with code/api/requirements-dev.txt first (see README)." >&2
    exit 2
fi
venv=$(cd "$venv" && pwd)
if [[ -z "${JAVA_HOME:-}" && -x /usr/libexec/java_home ]]; then
    JAVA_HOME=$(/usr/libexec/java_home -v 21)
    export JAVA_HOME
fi
if [[ -n "${JAVA_HOME:-}" ]]; then export PATH="$JAVA_HOME/bin:$PATH"; fi
# Do not pick up an externally configured database, proxy model or test profile.
for name in $(compgen -e); do
    case "$name" in
        APP_*|SPRING_*|SERVER_*|CACHE_*|MODEL_*|PR_API_*|REDIS_*|DB_*|JAVA_TOOL_OPTIONS|JDK_JAVA_OPTIONS|_JAVA_OPTIONS|GRADLE_OPTS|REQUEST_BUDGET_MS|MAX_IN_FLIGHT|MAX_REQUEST_BYTES|PYTHONOPTIMIZE|PYTHONPATH|PYTHONHOME)
            unset "$name" ;;
    esac
done
export PYTHONDONTWRITEBYTECODE=1
umask 077
"$venv/bin/python" "$here/evidence/test_evidence.py"
work=$(mktemp -d "${TMPDIR:-/tmp}/aix-lock.XXXXXXXX")
work=$(cd "$work" && pwd)
printf 'Experiment directory: %s\n' "$work"

run_variant() (
    variant=$1
    mkdir -p "$work/$variant"
    cd "$work/$variant"
    mkdir -p code/backend code/api scripts
    cp -R "$repo/code/backend/"{gradle,src,gradlew,build.gradle,settings.gradle} code/backend/
    cp "$repo/code/api/"*.py "$repo/code/api/"*.json code/api/
    cp "$repo/scripts/verify_failures.py" scripts/
    cp "$repo/run_python.sh" .
    ln -s "$venv" .venv
    cp -R "$here/tests" .
    (cd code/backend/src && patch -f -p1 -s < "$here/tests/compare.patch")
    opts=(--rounds 6)
    if [[ "$variant" == extra ]]; then
        (cd code/backend/src && patch -f -p1 -s < "$here/tests/extra.patch")
        opts+=(--extra)
    fi
    gradle_opts=(--no-daemon)
    if [[ "${LOCK_LAB_OFFLINE:-0}" == 1 ]]; then gradle_opts+=(--offline); fi
    ./code/backend/gradlew -p code/backend "${gradle_opts[@]}" test bootJar
    ./run_python.sh tests/compare.py result "${opts[@]}"
    ./run_python.sh tests/analyze.py result/bursts.jsonl
)

run_variant main
run_variant extra
"$venv/bin/python" "$here/evidence/verify.py" --export "$work/main/result" "$work/extra/result" --csv "$work/replay.csv"
printf 'Replay summary: %s/replay.csv\n' "$work"
