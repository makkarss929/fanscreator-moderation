#!/usr/bin/env bash
# The same workload before and after the fix (see scripts/workload.py for what it does and reports).
#
#   before: HANDLER=broken, QUEUE_FAIR=false (one shared first-in-first-out list, as the starter had)
#   after:  HANDLER=fixed,  QUEUE_FAIR=true
#
# Both use their own database (moderation_workload) and Redis database (1), so the dev data is not
# touched, and a 1 s provider timeout so the 40 s outage covers many calls. Results go to
# evidence/07_workload_{before,after}.json and a side-by-side summary to evidence/07_workload.txt.
set -euo pipefail
cd "$(dirname "$0")/.."
export DATABASE_URL=postgresql://moderation:moderation@db:5432/moderation_workload
export REDIS_URL=redis://redis:6379/1
export PROVIDER_TIMEOUT_SECONDS=1 MAINTENANCE_SECONDS=5

docker compose up -d db redis mock >/dev/null 2>&1
docker compose exec -T db psql -U moderation -d postgres -tAc \
  "SELECT 1 FROM pg_database WHERE datname = 'moderation_workload'" | grep -q 1 \
  || docker compose exec -T db psql -U moderation -d postgres -c "CREATE DATABASE moderation_workload" >/dev/null

run() {   # label handler fair
  echo "== $1: HANDLER=$2 QUEUE_FAIR=$3"
  docker compose exec -T redis redis-cli -n 1 FLUSHDB >/dev/null
  HANDLER=$2 QUEUE_FAIR=$3 docker compose up -d --force-recreate api worker >/dev/null 2>&1
  sleep 5
  HANDLER=$2 QUEUE_FAIR=$3 docker compose run --rm --no-deps -v "$PWD/scripts:/scripts:ro" -v "$PWD/evidence:/evidence" \
    -e PYTHONPATH=/srv api python /scripts/workload.py --label "$1" --out "/evidence/07_workload_$1.json" "${@:4}" >/dev/null
  docker compose logs worker --no-log-prefix > "evidence/07_workload_$1_worker.log" 2>&1
  echo "   done: evidence/07_workload_$1.json, evidence/07_workload_$1_worker.log"
}

run before broken false "$@"
run after fixed true "$@"

python3 scripts/workload_compare.py evidence/07_workload_before.json evidence/07_workload_after.json \
  | tee evidence/07_workload.txt

# back to the normal stack
unset DATABASE_URL REDIS_URL PROVIDER_TIMEOUT_SECONDS MAINTENANCE_SECONDS
docker compose up -d --force-recreate api worker >/dev/null 2>&1
