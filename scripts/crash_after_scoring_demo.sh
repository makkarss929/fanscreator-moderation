#!/usr/bin/env bash
# The brief's crash: a worker dies after the provider has scored a video but before the result is
# saved. The worker process is ended (os._exit, like a kill: no cleanup runs) at exactly that point,
# Docker restarts it, and the job comes back from the queue. Run twice:
#
#   1. PROVIDER_IDEMPOTENT=false (default, provider assumed not to dedupe): the redelivered job finds
#      "call started" with no saved result and holds the media for a human (provider_result_lost)
#   2. PROVIDER_IDEMPOTENT=true: it re-sends with the same Idempotency-Key; the provider answers from
#      its stored result, so the video is decided without a second bill
#
#   scripts/crash_after_scoring_demo.sh
set -euo pipefail
cd "$(dirname "$0")/.."
API=http://localhost:8000 MOCK=http://localhost:8001
H=(-H 'X-User-Id: member_u' -H 'X-Workspace-Id: ws_unverified')
# a 60-frame video: scenery, an adult on camera, scenery (the local pass sends one frame of the middle shot)
doc=$(python3 - <<'PY'
import json
f = lambda i, ph, ages=(), skin=0.05: {"skin_ratio": skin, "face_count": len(ages), "est_age": list(ages),
    "phash": ph, "motion": 0.02, "ocr_text": "", "scene_change": i in (20, 40)}
frames = [f(i, "0"*16) for i in range(20)] + [f(i, "f"*16, (30,), 0.1) for i in range(20, 40)] + \
         [f(i, "00000000ffffffff") for i in range(40, 60)]
print(json.dumps({"type": "video", "source": "upload", "frames": frames}))
PY
)

scenario() {   # idempotent
  echo "================ PROVIDER_IDEMPOTENT=$1"
  FAULT_INJECT=after_score PROVIDER_IDEMPOTENT=$1 JOB_LEASE_SECONDS=10 QUEUE_VISIBILITY_SECONDS=20 \
    docker compose up -d --force-recreate worker >/dev/null 2>&1
  docker compose exec -T redis redis-cli DEL q:fault:after_score >/dev/null
  curl -sf -X POST "$MOCK/_reset" >/dev/null
  sleep 3
  since=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  id=$(curl -sf -X POST "$API/media" -H 'Content-Type: application/json' "${H[@]}" -d "$doc" \
       | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
  echo "uploaded video ${id:0:8} (60 frames)"
  for _ in $(seq 60); do
    st=$(curl -sf "$API/media/$id" "${H[@]}" | python3 -c 'import json,sys; m=json.load(sys.stdin); print(m["status"], ",".join(m["reasons"]))')
    [ "${st%% *}" != pending ] && break
    sleep 1
  done
  echo "decision:          $st"
  echo "worker restarts:   $(docker inspect -f '{{.RestartCount}}' "$(docker compose ps -q worker)")"
  echo "mock /_stats:      $(curl -sf "$MOCK/_stats")"
  echo "billed frames:     $(curl -sf "$MOCK/_invoice" | python3 -c 'import json,sys; print(json.load(sys.stdin)["billed_frames"])')"
  echo "worker log:"
  docker compose logs worker --no-log-prefix --since "$since" \
    | grep -E '"event": "(worker_started|job_delivered|jobs_redelivered|job_started|provider_scored|fault_injected|provider_result_lost|provider_result_reused|media_held|media_decided)"' \
    | python3 -c '
import json, sys
for line in sys.stdin:
    e = json.loads(line)
    keep = {k: e[k] for k in ("event", "job", "attempt", "delivery", "after_crash", "point", "exit_code",
                               "status", "reasons", "requeued") if k in e}
    if "job" in keep: keep["job"] = keep["job"][:8]
    print("  ", json.dumps(keep))
'
  echo
}

scenario false
scenario true
curl -sf -X POST "$MOCK/_reset" >/dev/null
docker compose up -d --force-recreate worker >/dev/null 2>&1    # back to normal: no fault, defaults
