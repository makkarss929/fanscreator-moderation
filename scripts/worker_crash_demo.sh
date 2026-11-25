#!/usr/bin/env bash
# Kill the worker with SIGKILL in the middle of a burst, start it again, and check that every job
# still gets a decision and none was paid for twice. Workspaces are taken in turn, so the small
# workspace's jobs are not stuck behind the big one's. The job killed mid-call is redelivered and
# held for a human (provider_result_lost): its call may have been billed, so it is not sent again.
#
#   JOB_LEASE_SECONDS=10 QUEUE_VISIBILITY_SECONDS=20 docker compose up -d --build
#   scripts/worker_crash_demo.sh
set -euo pipefail
API=${API:-http://localhost:8000}
MOCK=${MOCK:-http://localhost:8001}
BIG=${BIG:-8}

doc='{"type":"image","source":"upload","frames":[{"skin_ratio":0.1,"face_count":1,"est_age":[19],"phash":"00000000000000ff","motion":0,"ocr_text":"","scene_change":false}]}'
submit() {   # workspace user
  curl -sf -X POST "$API/media" -H 'Content-Type: application/json' -H "X-User-Id: $2" -H "X-Workspace-Id: $1" \
       -d "$doc" | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])'
}
status() {   # media_id workspace user
  curl -sf "$API/media/$1" -H "X-User-Id: $3" -H "X-Workspace-Id: $2" | python3 -c 'import json,sys; print(json.load(sys.stdin)["status"])'
}
reasons() {
  curl -sf "$API/media/$1" -H "X-User-Id: $3" -H "X-Workspace-Id: $2" | python3 -c 'import json,sys; print(",".join(json.load(sys.stdin)["reasons"]))'
}

since=$(date -u +%Y-%m-%dT%H:%M:%SZ)
curl -sf -X POST "$MOCK/_reset" >/dev/null
curl -sf -X POST "$MOCK/_control" -H 'Content-Type: application/json' -d '{"mode":"slow","delay_ms":1500}' >/dev/null
echo "mock: slow, 1.5 s per call"

ids=()
for _ in $(seq "$BIG"); do ids+=("$(submit ws_unverified member_u) ws_unverified member_u"); done
for _ in 1 2; do ids+=("$(submit ws_verified member_v) ws_verified member_v"); done
echo "submitted $BIG jobs for ws_unverified, then 2 for ws_verified"

sleep 2.5
echo "SIGKILL the worker mid-job"
docker compose kill -s SIGKILL worker >/dev/null 2>&1
sleep 1
docker compose start worker >/dev/null 2>&1
echo "worker started again; waiting for the unacked job to be redelivered"

deadline=$((SECONDS + 120))
while :; do
  pending=0
  for row in "${ids[@]}"; do
    read -r id ws user <<<"$row"
    [ "$(status "$id" "$ws" "$user")" = pending ] && pending=$((pending + 1))
  done
  [ "$pending" -eq 0 ] && break
  [ "$SECONDS" -ge "$deadline" ] && { echo "FAIL: $pending still pending"; exit 1; }
  sleep 2
done

echo
echo "decisions:"
for row in "${ids[@]}"; do
  read -r id ws user <<<"$row"
  echo "  $ws ${id:0:8} $(status "$id" "$ws" "$user") $(reasons "$id" "$ws" "$user")"
done
echo
echo "mock /_stats: $(curl -sf "$MOCK/_stats")   (jobs: $((BIG + 2)))"
curl -sf -X POST "$MOCK/_reset" >/dev/null
echo
echo "worker log (order of jobs taken, the crash, the redelivery):"
docker compose logs worker --no-log-prefix --since "$since" \
  | grep -E '"event": "(worker_started|job_delivered|jobs_redelivered|job_started|media_decided|media_held|provider_result_lost)"' \
  | python3 -c '
import json, sys
for line in sys.stdin:
    e = json.loads(line)
    keep = {k: e[k] for k in ("event", "workspace", "job", "delivery", "attempt", "after_crash", "status", "reasons", "requeued") if k in e}
    if "job" in keep: keep["job"] = keep["job"][:8]
    print("  ", json.dumps(keep))
'
