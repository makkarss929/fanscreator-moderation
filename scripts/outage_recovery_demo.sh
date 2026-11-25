#!/usr/bin/env bash
# The provider goes down: uploads are held (provider_unavailable), never published. It comes back:
# the worker re-screens one held item as a test job, and only when that gets a real answer, the rest.
#
#   docker compose up -d --build && scripts/outage_recovery_demo.sh
set -euo pipefail
API=${API:-http://localhost:8000}
MOCK=${MOCK:-http://localhost:8001}
N=${N:-5}
H=(-H 'X-User-Id: member_v' -H 'X-Workspace-Id: ws_verified')
doc='{"type":"image","source":"upload","frames":[{"skin_ratio":0.1,"face_count":1,"est_age":[34],"phash":"00000000000000ff","motion":0,"ocr_text":"","scene_change":false}]}'
show() { curl -sf "$API/media/$1" "${H[@]}" | python3 -c 'import json,sys; m=json.load(sys.stdin); print(m["status"], m["reasons"])'; }
since=$(date -u +%Y-%m-%dT%H:%M:%SZ)

curl -sf -X POST "$MOCK/_reset" >/dev/null
curl -sf -X POST "$MOCK/_control" -H 'Content-Type: application/json' -d '{"mode":"error"}' >/dev/null
echo "provider down (mock answers 500)"
ids=()
for _ in $(seq "$N"); do
  ids+=("$(curl -sf -X POST "$API/media" -H 'Content-Type: application/json' "${H[@]}" -d "$doc" \
           | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')")
done
sleep 12
echo "after the outage:"; for id in "${ids[@]}"; do echo "  ${id:0:8} $(show "$id")"; done

curl -sf -X POST "$MOCK/_control" -H 'Content-Type: application/json' -d '{"mode":"ok"}' >/dev/null
echo; echo "provider back up; waiting for the recovery checks (every MAINTENANCE_SECONDS)"
deadline=$((SECONDS + 120))
while :; do
  left=0; for id in "${ids[@]}"; do [ "$(show "$id" | cut -d' ' -f1)" = published ] || left=$((left + 1)); done
  [ "$left" -eq 0 ] && break
  [ "$SECONDS" -ge "$deadline" ] && { echo "FAIL: $left not re-screened"; exit 1; }
  sleep 2
done
echo "after recovery:"; for id in "${ids[@]}"; do echo "  ${id:0:8} $(show "$id")"; done
echo; echo "mock /_stats (paid calls that returned a result): $(curl -sf "$MOCK/_stats")"
echo; echo "worker log:"
docker compose logs worker --no-log-prefix --since "$since" \
  | grep -E '"event": "(media_held|recovery_test_passed|recovery_test_failed|media_rescreened|recovery_run)"' \
  | grep -E "$(IFS='|'; echo "${ids[*]}")|recovery_run|recovery_test" \
  | python3 -c '
import json, sys
for line in sys.stdin:
    e = json.loads(line)
    keep = {k: e[k] for k in ("event", "media", "reasons", "test_job", "recovery", "rescreened", "status") if k in e}
    if "media" in keep: keep["media"] = keep["media"][:8]
    print("  ", json.dumps(keep))
'
