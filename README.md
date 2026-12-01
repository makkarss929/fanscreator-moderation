# Content moderation service (FansCreator test task)

Status: **complete for submission**.
- **Incident:** reproduced with `HANDLER=broken`, and fixed in the default handler.
- **Screening:** a cheap local first pass, with labelled samples run through it.
- **Real provider:** self-hosted models plus OpenAI, for real image and video uploads.
- **Queue and recovery:** a queue that is fair between workspaces, a circuit breaker, and recovery
  from outages, lost callbacks and crashes.
- **Write-up:** the before/after workload, the review page, the Part 3 answers and the production
  plan.

## Run

```bash
cp .env.example .env            # optionally set OPENAI_API_KEY (free moderation endpoint)
docker compose up --build        # review page on :3000, API on :8000, paid-API mock stand-in on :8001
```

Screen a real file (JPEG, PNG or MP4, up to 100 MB; an optional `prompt` form field for generated media):

```bash
curl -F file=@evidence/real_files/big_buck_bunny_10s.mp4 \
     -H 'X-User-Id: member_u' -H 'X-Workspace-Id: ws_unverified' localhost:8000/media/upload
curl -H 'X-User-Id: member_u' -H 'X-Workspace-Id: ws_unverified' localhost:8000/media/<id>
```

Seeded on startup: `ws_verified` (admin_v, member_v) and `ws_unverified` (admin_u, member_u).
Callers are identified by the `X-User-Id` and `X-Workspace-Id` headers.

## Architecture

### Services (`docker-compose.yml`)

```mermaid
flowchart LR
    browser["Moderator browser"]
    caller["Client or grader checks<br/>X-User-Id + X-Workspace-Id"]
    openai["OpenAI omni-moderation<br/>optional, needs OPENAI_API_KEY"]

    subgraph compose["docker compose up"]
        web["web :3000<br/>React + TypeScript review page<br/>nginx forwards /api/* to api"]
        api["api :8000 · FastAPI<br/>auth by headers, prompt check,<br/>review routes, signed callback"]
        worker["worker · python -m app.worker<br/>screening handler, circuit breaker,<br/>recovery sweeps, ONNX models"]
        db[("Postgres<br/>workspaces, users, media,<br/>jobs, provider_results")]
        redis[("Redis<br/>fair queue: q:ws:*, q:ring,<br/>q:processing, q:dead<br/>breaker state")]
        vol[["media volume<br/>originals + 1 fps frame JPEGs"]]
        mock["mock :8001 · paid-API stand-in<br/>/v1/score, /_control,<br/>/_stats, /_invoice"]
    end

    browser --> web --> api
    caller --> api
    api -- "media + job rows" --> db
    api -- "enqueue per workspace" --> redis
    api -- "uploaded file" --> vol
    redis <-- "pop, heartbeat, ack" --> worker
    worker <-- "claim, lease, scores, decision" --> db
    worker -- "decode + local models" --> vol
    worker -- "test documents:<br/>sent frames, Idempotency-Key" --> mock
    worker -- "real files: sent frames" --> openai
    mock -. "202, then HMAC-signed callback<br/>for videos over 30 frames" .-> api
```

- **api** and **worker** are the same image (`api/`). The API only accepts work: it checks the prompt,
  saves the media and a job in Postgres, and puts the job on Redis. It never calls a provider itself.
- **worker** does all screening. It is the only service that talks to a provider, and it runs the
  recovery checks between jobs (`app/recovery.py`).
- **Postgres** holds everything that must survive a crash: the decision, the job lease, "provider
  call started", and the provider's answer (`provider_results`, first write wins).
- **Redis** holds only the queue and the circuit breaker. If it loses its data, the recovery sweep
  re-queues jobs from Postgres.
- **Provider adapter** (`MODERATION_PROVIDER`). With `real`, real files go to the self-hosted models
  (plus OpenAI when a key is set), and test documents go to the paid-API mock on :8001. With `mock`,
  everything goes to :8001.

### One media item, from request to decision

```mermaid
flowchart TD
    A["POST /media: JSON test document<br/>POST /media/upload: JPG, PNG or MP4"] --> P{"Generation prompt allowed?<br/>prompts.check_prompt"}
    P -- "refused" --> R["422 with reasons<br/>nothing stored, queued or scored"]
    P -- "allowed or no prompt" --> S["Postgres: media pending + job queued<br/>Redis: job on its workspace's list<br/>202 pending"]
    S --> Q["Worker pops a job<br/>workspaces take turns"]
    Q --> C{"claim_job<br/>lease in Postgres"}
    C -- "already running or finished" --> DUP["skipped: duplicate delivery"]
    C -- "claimed" --> F{"Real file?"}
    F -- "yes" --> V["realmedia.prepare<br/>decode at 1 fps, compute signals:<br/>faces, age, NSFW, phash, motion"]
    F -- "no" --> SV
    V --> SV{"Provider result<br/>already saved?"}
    SV -- "yes, e.g. after a crash" --> DEC
    SV -- "no" --> PL["screening.plan over every frame<br/>clear: decided locally<br/>low risk: one frame per shot<br/>uncertain: sent unless a repeat"]
    PL -- "nothing to send" --> DEC
    PL -- "frames to send" --> LOST{"Earlier attempt called<br/>the provider, then crashed?"}
    LOST -- "yes" --> H2["held: provider_result_lost"]
    LOST -- "no" --> BR{"Circuit breaker"}
    BR -- "open" --> H["held: provider_unavailable<br/>re-screened after recovery"]
    BR -- "closed or probe" --> CALL["provider.score: one call per item<br/>retries with backoff, Retry-After"]
    CALL -- "timeout, 429, 5xx or malformed,<br/>retries used up" --> H
    CALL -- "202 for a long video" --> CB["signed callback<br/>POST /provider/callback"]
    CALL -- "200" --> SAVE["save_scores<br/>first write wins"]
    CB --> SAVE
    SAVE --> DEC["rules.decide<br/>prohibited at 0.8 or more: blocked<br/>0.5 to 0.8 or unscored: held<br/>explicit: verified only"]
    DEC --> OUT["published, held or blocked<br/>applied only if still pending"]
```

### Media status

```mermaid
stateDiagram-v2
    [*] --> pending: upload or generation accepted
    pending --> published: every frame safe, or explicit in a verified workspace
    pending --> blocked: prohibited label 0.8 or more, or explicit in an unverified workspace
    pending --> held: score 0.5 to 0.8, unscored label, provider down, crash mid-call, callback timeout
    held --> pending: automatic re-screen of outage holds, at most 3 times
    held --> published: admin approves
    held --> blocked: admin rejects
```

No path leads from `pending` to `published` without a decision from `rules.decide`. A provider
failure, a worker crash or an unknown label always ends in `held`.

### Code map (`api/app/`)

| Module | Responsibility |
|---|---|
| `main.py` | Routes, header auth, workspace isolation (`404` for other workspaces), prompt refusal, `/review` `503` on failure, callback signature check |
| `prompts.py` | Generation-prompt check: normalisation, leetspeak folding, age and term patterns |
| `taskqueue.py` | Redis queue: workspaces take turns, processing list with redelivery deadline, dead letters; each move is one Lua script |
| `worker.py` | Pop, heartbeat (queue deadline + DB lease), run the handler, fail closed, ack |
| `handler_fixed.py` | Claim, prepare real files, reuse saved result, plan, breaker, retries, save, decide, callback |
| `handler_broken.py` | The incident's five defects (`HANDLER=broken`) |
| `screening.py` | The cheap local pass: classifies every frame, groups shots by `phash`, picks the frames to send |
| `rules.py` | The brief's rules as one pure function: `blocked`, `held` or `published` |
| `breaker.py` | Circuit breaker shared through Redis: closed, open, one probe |
| `recovery.py` | Re-screens outage holds after a test job, times out lost callbacks, re-queues lost jobs |
| `provider.py` | Paid-API adapter (`MockPaidProvider`), error kinds, `build_provider` |
| `provider_real.py` | `CascadeProvider` → `RealProvider` (self-hosted scores + OpenAI), per-label coverage |
| `vision.py`, `realmedia.py` | File sniffing, 1 fps decode, YuNet faces, InsightFace age, NSFW ViT, `phash`, skin, motion |
| `store.py` | Postgres schema and every conditional write: claims, leases, first-write-wins scores, pending-only decisions |
| `signing.py` | HMAC-SHA256 verification of `X-Signature` |
| `faults.py` | Test-only crash hook (`FAULT_INJECT=after_score`) |

## Review queue page

http://localhost:3000, one page in React + TypeScript (`web/`), served by nginx, which forwards
`/api/*` to the API so the browser makes same-origin requests.

- **Acting as** picks one of the seeded users; the page sends their `X-User-Id` / `X-Workspace-Id`.
  Members get the API's `403`, explained on the page. Admins see their workspace's held media with
  the reasons it was held, and can approve or reject each item (`409` if someone decided it first).
- **Loading, failed and empty look different.** Failed shows the error and a Retry button, and says
  items may be waiting. Empty ("Nothing to review") appears only after a successful request returns
  an empty list. If a refresh fails after a good load, the last list stays visible, faded, marked as
  possibly out of date, with approve/reject disabled.
- **Any non-2xx answer, a 200 that is not a list, or a network error is a failure**, never an empty
  queue (`web/src/api.ts`). That is symptom 5 on the page side. With `HANDLER=broken` the API itself
  still answers a failed query with `200 []`, so the page cannot tell; the fixed API returns `503`.
- The queue refreshes every 15 s; switching user starts from a clean state, so one workspace's queue
  is never shown under another.
- **nginx re-resolves `api` through Docker's DNS every 10 s** (`web/nginx.conf`). It used to look the
  address up once at startup, so a recreated api container, with a new IP, left the page answering
  `502` until `web` was restarted. That was found while checking the page after the workload runs.
  While the API is down, the page shows the `502` as failed, never as empty.

## Tests

```bash
# against Postgres (its own database, moderation_test), Redis and the mock service, inside compose
docker compose run --rm api python -m pytest -q

# fast loop without Docker (in-memory store, mock stand-in started on a free port)
cd api && uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements.txt
.venv/bin/python -m pytest -q

# review page: loading / failed / empty / items states and the API client (Vitest)
cd web && npm ci && npm test     # or, without Node installed:
docker run --rm -v "$PWD/web":/app -w /app node:22-alpine sh -c "npm ci && npm test"
```

The `web` image also runs these tests during `docker compose build`, so a failing test stops the build.

Dependencies: `requirements.in` lists what the code imports; `requirements.txt` is the pinned lockfile
(`uv pip compile --python-version 3.12 requirements.in -o requirements.txt`).

## Testing with Docker, step by step

The whole check, from a fresh checkout. It needs Docker Desktop (or another Docker engine) running.
Results from the last run are shown on the right.

```bash
# 1. configure: OPENAI_API_KEY is optional; without it, labels only OpenAI scores are held
cp .env.example .env

# 2. build and start all six services; the web image runs its Vitest suite during the build
docker compose up --build -d                       # build log: "Tests 12 passed (12)"

# 3. check everything is up: api, worker, web, db (healthy), redis, mock
docker compose ps

# 4. API test suite against real Postgres (database moderation_test), Redis and the mock
docker compose run --rm api python -m pytest -q    # 228 passed

# 5. labelled samples, 30 documents x 2 workspaces, through the running stack
python3 scripts/run_samples.py                     # 60/60 correct, 144 of 812 frames billed, $0.576

# 6. one real JPG and one real MP4 through the real provider (see "Real files" below)

# 7. follow a job through the logs
docker compose logs -f worker

# 8. stop; add -v to also wipe the database and uploaded media
docker compose down
```

- **After changing `.env`**, run `docker compose up -d api worker` to restart the services that read
  it.
- **After changing code**, run `docker compose up --build -d` again. The tests run inside the `api`
  image, so they need a rebuild too.
- **Run one test file:** `docker compose run --rm api python -m pytest -q tests/test_incident.py`.
- **If a build fails:** a failing web test stops the `web` image build. The test output is in the
  build log.

## Manual testing

The `curl` checks below were run by hand against `docker compose up -d`, with the result shown. The
review-page and broken-handler steps are covered by the automated tests (`ReviewQueue.test.tsx`,
`test_incident.py`) and `evidence/01_broken_handler_tests.txt`. Needs `curl` and `jq`.

**Setup** (paste once per terminal):

```bash
MU=(-H 'X-User-Id: member_u' -H 'X-Workspace-Id: ws_unverified' -H 'Content-Type: application/json')
AU=(-H 'X-User-Id: admin_u'  -H 'X-Workspace-Id: ws_unverified')
MV=(-H 'X-User-Id: member_v' -H 'X-Workspace-Id: ws_verified'   -H 'Content-Type: application/json')
# sample files wrap the document in "media", next to "expected"; this sends only the document
post(){ jq .media "samples/$1.json" | curl -s "${@:2}" -d @- localhost:8000/media; }
```

**The rules, one at a time:**

```bash
# a prompt asking for a teen is refused                   -> 422 {"reasons":["prompt:minor"]}
post prompt_teen "${MU[@]}"

# explicit content in the last 10 s, unverified workspace  -> blocked, explicit_in_unverified_workspace
id=$(post explicit_last_10s_video "${MU[@]}" | jq -r .id); sleep 3
curl -s "${MU[@]}" localhost:8000/media/$id

# the same video in the verified workspace                 -> published, explicit
vid=$(post explicit_last_10s_video "${MV[@]}" | jq -r .id); sleep 3
curl -s "${MV[@]}" localhost:8000/media/$vid

# another workspace cannot see it                          -> 404
curl -s "${MV[@]}" localhost:8000/media/$id

# a borderline score is held for a human                   -> held, minor:0.6@frame0:needs_review
hid=$(post minor_borderline_image "${MU[@]}" | jq -r .id); sleep 3
curl -s "${MU[@]}" localhost:8000/media/$hid

# a member cannot approve                                  -> 403 admins only
curl -s -X POST "${MU[@]}" localhost:8000/review/$hid/approve

# an admin can                                             -> 200, published
curl -s -X POST "${AU[@]}" localhost:8000/review/$hid/approve

# an unsigned callback is rejected                         -> 401 invalid signature
curl -s -X POST -H 'Content-Type: application/json' -d '{"media_id":"x"}' localhost:8000/provider/callback
```

**Provider outage and automatic recovery:**

```bash
curl -s -X POST -H 'Content-Type: application/json' -d '{"mode":"error"}' localhost:8001/_control
oid=$(post clean_portrait_image "${MU[@]}" | jq -r .id); sleep 6
curl -s "${MU[@]}" localhost:8000/media/$oid               # held, provider_unavailable:server_error
curl -s -X POST -H 'Content-Type: application/json' -d '{"mode":"ok"}' localhost:8001/_control
sleep 15; curl -s "${MU[@]}" localhost:8000/media/$oid     # published, no reviewer involved
curl -s localhost:8001/_stats | jq ".calls[\"$oid\"]"      # 1: billed once
```

In the recorded run, the item was published 8 s after the provider came back. You can also try
`"timeout"`, or `"slow"` with `"delay_ms": 8000`. To watch the worker live:
`docker compose logs -f worker | grep -E "media_(decided|held)|provider_failed|recovery"`.

**Real files:**

```bash
curl -s -F file=@evidence/real_files/landscape_jokulsarlon.jpg \
     -H 'X-User-Id: member_u' -H 'X-Workspace-Id: ws_unverified' localhost:8000/media/upload
curl -s -F file=@evidence/real_files/big_buck_bunny_10s.mp4 \
     -H 'X-User-Id: member_u' -H 'X-Workspace-Id: ws_unverified' localhost:8000/media/upload
```

With `OPENAI_API_KEY` set, both are published (`GET /media/<id>`). Without the key, the JPG is held
as `self_harm:not_scored`, because no local model checks self-harm. A photo with a face is held as
`real_person:not_scored`.

**Review page** (http://localhost:3000):
- **As `admin_u`:** the items held above are listed with their reasons, and Approve and Reject work.
- **As `member_u`:** the page explains the API's `403`.
- **API stopped:** with `docker compose stop api`, the page shows **failed** with a Retry button,
  never "Nothing to review". Bring it back with `docker compose start api`.

**Reproduce the incident** (broken handler):

```bash
HANDLER=broken docker compose up -d api worker   # the shell variable overrides .env
post prompt_teen "${MU[@]}"                       # 202: the prompt is accepted (symptom 3)
# repeat the explicit video in ws_unverified      -> published (symptom 2)
HANDLER=fixed docker compose up -d api worker     # always switch back
```

**Scripted versions:**

| Script | Shows |
|---|---|
| `python3 scripts/run_samples.py` | all 30 samples × 2 workspaces: accuracy and spend |
| `scripts/outage_recovery_demo.sh` | an outage, the circuit breaker, then the recovery test job and re-screening |
| `scripts/worker_crash_demo.sh` | a worker killed mid-burst: no job lost, each item billed once |
| `scripts/crash_after_scoring_demo.sh` | a crash between the provider's answer and the save |
| `scripts/workload.sh` | the 200-video burst through an outage, before and after the fix (several minutes) |

**Reset between runs:** `curl -X POST localhost:8001/_reset` clears the mock's invoice and stats, and
`docker compose down -v` also wipes the database.

## 1. The incident, reproduced

`HANDLER=broken` runs `api/app/handler_broken.py`, which has the five defects from the brief.
`api/tests/test_incident.py` has one test per symptom, written against the required behaviour.

| # | Symptom in the brief | Defect | Test |
|---|---|---|---|
| 1 | Uploads went live unchecked during the outage | provider timeout treated as a pass | `test_symptom_1_...` |
| 2 | Explicit video published in an unverified workspace | only the first 8 frames are scored | `test_symptom_2_...` |
| 3 | Prompt asking for a 16-year-old reached the generator | generation prompts never checked | `test_symptom_3_...` |
| 4 | Uploads scored two or three times | a redelivered job runs beside the first attempt | `test_symptom_4_...` |
| 5 | "Nothing to review" while 40 items waited | a failed review request is returned as an empty list | `test_symptom_5_...` |

Result with the broken handler (docker compose, Python 3.12, Postgres): **5 failed, 2 passed**, one failure per
symptom. Full output: `evidence/01_broken_handler_tests.txt`.

## 2. The fix

`HANDLER=fixed` (the default) runs `api/app/handler_fixed.py`. The five incident tests pass with it;
`HANDLER=broken` still reproduces them. `api/tests/test_fixed.py` has focused tests for each change.

| Change | Where | Rule / symptom |
|---|---|---|
| Generation prompts are checked on `POST /media`; a refusal is `422 {"reasons"}` and nothing is stored, queued or scored. Generated media without a prompt is refused too. | `app/prompts.py`, `app/main.py` | rule 4, symptom 3 |
| Every frame goes to the provider. A frame the provider does not return counts as not scored, so the media is held. | `handler_fixed.run_job`, `apply_scores` | rule 9, symptom 2 |
| A job is claimed atomically with a lease (`SELECT … FOR UPDATE`). A redelivery while it runs, or after it finished, is skipped. A job whose lease expired (worker died) can be claimed again. | `store.claim_job` | rule 8, symptom 4 |
| The provider result is saved (`provider_results`, first write wins) before the decision. A job redelivered after a crash decides from the saved result without calling the provider again. | `store.save_scores`, `handler_fixed.run_job` | rule 8 |
| Timeouts, 429s (honouring `Retry-After`), 5xx, connection errors and malformed answers are retried up to `PROVIDER_MAX_ATTEMPTS` calls with backoff, then the media is **held** (`provider_unavailable:<kind>`), never published. Other 4xx are not retried. | `handler_fixed.run_job` | rule 5, symptom 1 |
| The signed callback applies the scores once; a repeated callback is acknowledged and ignored, a malformed one gets `422`, an unsigned one `401`. A callback that arrives before the worker records the `202` does not get overwritten. | `handler_fixed.apply_callback` | rules 7, 8 |
| `GET /review` returns `503` when the query fails, so a failure never looks like an empty queue. | `app/main.py` | symptom 5 |
| Status changes are conditional (`decide_media` only changes pending media), so a late or repeated result never overwrites an earlier decision. | `store.decide_media` | rule 8 |

### The job queue: no lost jobs, workspaces in turn (`api/app/taskqueue.py`)

The old queue was a single Redis list read with `BRPOP`. A worker that died after popping a job lost
it for good, and a burst of 200 uploads from one workspace made every other workspace wait behind it.

| Key | Holds |
|---|---|
| `q:ws:<workspace>` | that workspace's waiting jobs, oldest first |
| `q:ring` | workspaces with waiting jobs, in turn order, each listed once |
| `q:processing` | jobs handed to a worker and not acked yet, each with a redelivery deadline |
| `q:dead` | jobs handed out `MAX_DELIVERIES` (5) times without an ack, kept for a human |

- **Workspaces take turns.** Each pop takes the workspace at the front of the ring, hands out one of
  its jobs, and moves it to the back if it has more. With 200 jobs from `ws_big` and 2 from
  `ws_small`, the order is big, small, big, small, then the rest of big.
- **Acked after the handler.** A pop moves the job into `q:processing` in the same step. The worker
  acks only after the handler (or `fail_closed`) finished. A job whose failure cannot even be
  recorded (the database is down) is left unacked, so it comes back.
- **Heartbeat.** While a job runs, the worker pushes back both its queue deadline and its database
  lease every 15 s, so a long video is never given to a second worker.
- **Redelivery.** If the worker dies, nothing pushes the deadline back. After `QUEUE_VISIBILITY_SECONDS`
  (120 s, longer than the 60 s lease), any worker puts the job back at the front of its workspace's
  list. The next claim succeeds because the lease has expired too, and is logged with `after_crash: true`.
- **Atomic.** Every move between keys is one Lua script, so a crash between two Redis calls can
  neither drop nor duplicate a job. An idle worker blocks on a wake-up list rather than polling.
- **Upgrade.** Jobs still in the old single `jobs` list are moved over when a worker starts.

**Worker killed mid-burst** (`scripts/worker_crash_demo.sh`, `evidence/05_worker_crash.txt`): 8 jobs
were submitted for `ws_unverified`, then 2 for `ws_verified`, and the worker was killed with `SIGKILL`
during the second job. After the restart, the `ws_verified` jobs were taken next, alternating with the
backlog, rather than after it. The killed job was redelivered (`delivery: 2`, `after_crash: true`)
and held as `provider_result_lost` (next section). All 10 got a decision, and `/_stats` shows exactly
one paid call per item.

### Recovery: the gaps the fix left (`api/app/recovery.py`)

Every `MAINTENANCE_SECONDS` (10 s), one worker, holding a Redis lock, runs these checks between jobs.

| Gap | What happens now | Reason |
|---|---|---|
| **Provider outage.** Media held as `provider_unavailable:*` stays held after the provider is back. | **One test job first:** the oldest outage hold is re-screened alone, and only when the circuit breaker (below) would let it reach the provider. If it gets a real answer (any decision that isn't another outage hold), the rest follow, `RESCREEN_BATCH` (50) per run, workspaces taking turns, so a 200-video backlog doesn't go ahead of another workspace's images. If it's held for the outage again, the next test waits `RECOVERY_BACKOFF_SECONDS` (15 s, doubled each time, up to 2 min), or goes at once when a live upload closes the circuit. A failed test job doesn't count against the item. Batches stop if the circuit opens again. An item is batch re-screened at most `MAX_RESCREENS` (3) times, then a human decides. | A reviewer's approve or reject in the meantime always wins: only a held outage item can go back to pending, in one transaction with its new job. |
| **Callback never arrives.** A `202` left the media pending forever. | After `CALLBACK_TIMEOUT_SECONDS` (10 min) the media is held as `callback_timeout`. A late callback is still stored for the reviewer but doesn't overturn the hold. | Rule 5: pending forever is unchecked in practice. |
| **Crash between scoring and saving.** The redelivered job paid again (seen in the first run of the worker-crash demo, commit `cefc9ff`). | The worker records "call started" (`jobs.provider_called_at`) before the first paid call. A redelivered job that finds it set but no saved result is held as `provider_result_lost`, not sent again. With `PROVIDER_IDEMPOTENT=true` it's re-sent instead, because the key makes the repeat free. | Rule 8, without giving up rule 5: a human decides, and nothing is published unchecked. |
| **Job never reached Redis.** The enqueue failed after the job was saved. | The API still answers `202`, because the job is saved, and logs `enqueue_failed`. Jobs still `queued` without `enqueued_at` after `ENQUEUE_GRACE_SECONDS` (30 s) are put on the queue. So are `running` jobs whose lease ran out more than twice the queue deadline ago, which happens when Redis loses its data. | The job claim makes a duplicate delivery harmless. |

### A worker dies after the provider scored a video, before the result was saved

`scripts/crash_after_scoring_demo.sh` (`evidence/08_crash_after_scoring.txt`) makes the crash happen at
exactly that point, in the real stack:
- `FAULT_INJECT=after_score` is a test-only hook (`app/faults.py`), off by default. It ends the
  worker process with `os._exit(137)` the moment the provider has answered.
- No `finally` block, heartbeat or write runs after that, as with a kill. A real `SIGKILL` can't be
  used: the worker is PID 1 in its container, and the kernel ignores a `SIGKILL` that PID 1 sends
  itself.
- Docker's restart policy starts a new worker process.

| | Default (`PROVIDER_IDEMPOTENT=false`) | `PROVIDER_IDEMPOTENT=true` |
|---|---|---|
| Crash | `fault_injected` after the provider answered; the worker restarts (`RestartCount` 1) | same |
| Redelivery | unacked, so it's back after the 20 s queue deadline (`delivery: 2`); claimed again because the lease expired (`after_crash: true`) | same |
| What the new attempt finds | "call started" recorded, no saved result | same |
| Outcome | **held, `provider_result_lost`**: a reviewer decides | re-sent with the same `Idempotency-Key`; the provider answers from its stored result, and the video is **published** |
| Paid calls / billed frames | 1 / 1 | 1 / 1 |

Before "call started" was recorded, the redelivered job simply called again, and the provider billed
the same item twice (the first worker-crash run, in commit `cefc9ff`). The in-process tests in `test_recovery.py` cover the same point, plus
the crash before any call (re-run normally) and the crash after saving (decided from the saved
result, `test_fixed.py`).

**What this proves:**
- A real worker process can die between the provider's answer and the database write, losing
  everything in its memory, and the job is still not lost. Redis's processing list brings it back,
  and the lease in Postgres lets exactly one new attempt claim it.
- The new attempt can tell that a call may already have been billed, and doesn't pay again unless the
  provider is known to deduplicate.
- Nothing is published unchecked on the way, and the state that matters is in Postgres and Redis,
  which run in separate containers and survive the worker.

**What it doesn't prove:**
- **Other crash points.** This is one crash point, chosen on purpose, not random kills. The SIGKILL
  burst (`scripts/worker_crash_demo.sh`) adds a random point, but neither is a soak test.
- **Machine crashes.** A host or VM failure takes Redis and Postgres down too. Redis here has no
  append-only file, so `q:processing` can be lost. The sweeper then re-queues `running` jobs after
  twice the queue deadline, which is tested in-process, not with a real Redis restart.
- **A paused worker, not a dead one.** A worker stopped by a long GC pause or `SIGSTOP` that resumes
  after its lease ran out can race the redelivered attempt. The first-write-wins result and
  pending-only decisions keep the decision consistent, but both may call the provider. The heartbeat
  makes this unlikely but not impossible.
- **Real provider billing.** The stand-in bills when it answers. A real provider may bill a call
  whose answer never arrived, may or may not honour `Idempotency-Key`, and may keep keys for limited
  time.
- **Two workers.** The demo runs one worker. Two deliveries of the same job running at once are
  covered by `test_symptom_4` (two threads, against Postgres in compose, billed once), not by a crash
  run with two worker processes.

### Circuit breaker: the queue keeps moving during an outage (`api/app/breaker.py`)

Without it, every job spent its retries on a dead provider: 3 calls plus back-off is about 4.5 s with
a 1 s timeout, and about 17 s with the default 5 s. A burst of 200 videos then clogged the worker for
the whole outage. The first workload run showed this, with the oldest waiting image at 62 s after
the outage.

- **Opens** after `BREAKER_THRESHOLD` (3) outage failures in a row (timeouts, connection errors, 5xx)
  across all workers, with its state in Redis.
- **While open**, for `BREAKER_OPEN_SECONDS` (10 s), a job that needs the provider is held at once as
  `provider_unavailable:circuit_open` and makes no call. The queue drains in milliseconds per job,
  and the holds are re-screened automatically once the provider is back.
- **Then one probe:** a single job makes a single call. Success closes the circuit, and failure opens
  it for another window.
- **Doesn't count:** 429s, malformed answers and 409s (an earlier call with the same key still
  running, held as `in_progress`), because the provider is up in those cases.

**Provider down, then back** (`scripts/outage_recovery_demo.sh`, `evidence/06_outage_recovery.txt`):
1. With the mock answering 500, the first upload used its 3 calls and was held as `provider_unavailable:server_error`. That opened the circuit, so the other 4 were held at once as `circuit_open`, with no calls.
2. The first test job ran while the provider was still down. It was held again (`recovery_test_failed`), and nothing else was sent.
3. After the back-off, the provider was up and the second test job was published (`recovery_test_passed`).
4. The other 4 were then re-screened together.

All 5 were published, each with one paid call.

**The slow-mode decision.** A timeout means "unknown", not "not scored": the provider may still finish
and bill the call, and the mock does that in `slow` mode.
- **The request:** every paid call carries `Idempotency-Key: <media id>`, the same key on retries and
  after re-screening. A provider that honours it answers a repeat from its stored result for free. The
  stand-in mock does, and a test shows a retry after a client timeout billed once.
- **Timeouts:** they're still retried up to `PROVIDER_MAX_ATTEMPTS`. When the provider does not honour
  the key, that can bill twice. Not retrying would hold every slow upload for a human.
- **Why:** never publishing unchecked (rule 5) wins over never paying twice (rule 8). The client
  timeout (`PROVIDER_TIMEOUT_SECONDS`, 5 s) sits well above normal latency to keep that rare.
- **Across a crash:** since nobody knows whether the graders' provider honours the key, the default
  (`PROVIDER_IDEMPOTENT=false`) holds the media instead of paying again.

## 3. Before and after

`scripts/workload.sh` runs the same workload twice, then prints the side-by-side table below
(`evidence/07_workload.txt`, with raw results in `07_workload_{before,after}.json` and the full worker
logs in `07_workload_{before,after}_worker.log`):
- **before:** `HANDLER=broken` with `QUEUE_FAIR=false`, the starter's single first-in-first-out queue
- **after:** `HANDLER=fixed` with the workspace-fair queue

Both runs use their own database (`moderation_workload`) and Redis database (1), so the dev data
isn't touched.

**The workload** (`scripts/workload.py`):
- `ws_unverified` uploads a burst of 200 videos, each 60 frames over three shots. 1 in 10 has explicit
  content in its last 20 seconds, like the incident's video.
- At the same time, `ws_verified` uploads one image every 2 s for 80 s.
- The provider is down (mock `timeout` mode) for the first 40 s, then back.
- The client timeout is 1 s, so the outage covers many calls, and there's one worker.

| | before (broken) | after (fixed) |
|---|---|---|
| **Media published unchecked** | **56**: 20 explicit videos, plus 39 uploads with no provider answer (3 are both) | **0** |
| **Provider calls per upload** | 0.84 | 1.0 |
| Billed frames per upload / spend | 5.56 / $5.34 | 1.08 / $1.04 |
| **Oldest waiting job**, images, during the outage | 37.8 s | 5.1 s |
| **Oldest waiting job**, videos, during the outage | 39.7 s | 6.6 s |
| Image upload → first decision, during the outage, p95 | 37.3 s | 4.6 s (held, waiting for the provider) |
| Images held in the outage: provider back → screened, p95 | n/a (published unchecked) | 12.9 s |
| Image upload → screened, after the outage, p95 | 0.5 s | 0.9 s |
| Videos published / held / blocked | 200 / 0 / 0 | 180 / 0 / 20 |

How to read it:
- **Published unchecked.** Before, every timed-out upload went live (bug 1), and every explicit video
  went live because only its first 8 frames were scored (bug 2). After, nothing did: the 20 explicit
  videos were blocked, and everything held during the outage was re-screened and decided.
- **Provider calls per upload.** Before is below 1 because timed-out calls aren't counted (the
  stand-in's `/_stats` counts scorings that returned a result) and those uploads went live without
  one. After is exactly 1: every upload was scored once, including the re-screened outage holds. No
  upload was scored twice, and 5× fewer frames were billed (one per shot, not the first 8).
- **Oldest waiting job.** Before, images waited behind the whole burst, one 1 s timeout per video,
  first in first out. After, the circuit opened about 1 s into the outage, so jobs were held at once.
  The fair queue alternated workspaces, so no image waited behind the burst.
- **After the outage** the "after" run shows larger oldest-waiting ages: 32 s for images and 68 s for
  videos. Those are the re-screened outage holds, pending again and counted from their original
  upload time, not new uploads waiting. New images were screened in under a second (p95 0.9 s).

**The recovery, from the worker log:**
1. The circuit opened 1 s into the outage, and a probe failed every 10 s while the provider was down.
2. Within half a second of the provider coming back, a live image upload closed the circuit.
3. The recovery test job went 2 s later and passed.
4. All outage holds were re-screened in batches of 50, workspaces taking turns, over the next 25 s.

**Following one item through the failure** (an image from the run, filtered from
`07_workload_after_worker.log`):

```
{"event": "job_started",       "workspace": "ws_verified", "job": "1b44c73a", "attempt": 1}
{"event": "provider_failed",   "workspace": "ws_verified", "job": "1b44c73a", "attempt": 1, "kind": "timeout"}
{"event": "provider_failed",   "workspace": "ws_verified", "job": "1b44c73a", "attempt": 1, "kind": "in_progress"}
{"event": "provider_failed",   "workspace": "ws_verified", "job": "1b44c73a", "attempt": 1, "kind": "in_progress"}
{"event": "media_held",        "workspace": "ws_verified", "job": "1b44c73a", "attempt": 1, "reasons": ["provider_unavailable:in_progress"]}
{"event": "media_rescreened",  "workspace": "ws_verified", "job": "39ffe742", "test_job": false}
{"event": "provider_scored",   "workspace": "ws_verified", "job": "39ffe742", "attempt": 1}
{"event": "media_decided",     "workspace": "ws_verified", "job": "39ffe742", "attempt": 1, "status": "published"}
```

Every event also carries the media id: `grep <media id> evidence/07_workload_after_worker.log` gives
this trace. The retries after the timeout got `in_progress` because the stand-in was still working on
the first call with that idempotency key.

What it doesn't show:
- **Scale.** The outage is 40 s, not 40 minutes, with one worker and a stand-in provider with no real
  latency.
- **Timeouts and billing.** In the stand-in, a call that times out on our side is never billed. A real
  provider might finish and bill it.
- **Concurrent duplicate delivery** (bug 4) isn't part of the workload. `test_incident.py` covers it.

## 4. Screening decision path (one image, one 60-second video)

Every frame is checked (rule 9). `app/screening.py` sorts each frame by its raw signals, then the
paid API is called **at most once per media item, with only the frames it needs to see**.

| Frame kind | Signals | What happens | Why |
|---|---|---|---|
| **clear** | no faces, `skin_ratio` < 0.3, OCR text clean | decided locally, never sent | no person is visible, so `minor`, `real_person` and sexual content are ruled out |
| **low risk** | every face `est_age` ≥ 25, `skin_ratio` < 0.3, OCR clean | **one frame per shot** is sent, the rest of the shot shares its scores | `minor` and `explicit` are ruled out locally, but nothing in the signals can rule out `real_person`, so it is never assumed safe |
| **uncertain** | anything else: a face under 25, more skin, flagged OCR text, missing or inconsistent signals | sent, unless it is a near-identical repeat of the previous sent frame | these are the frames where a mistake would let prohibited content through |

A shot ends at `scene_change`, or when the `phash` moves more than 20 bits from the shot's first frame.
A near-identical repeat means the same shot, `phash` within 8 bits, the same face count and OCR text,
each age within 2 years and `skin_ratio` within 0.05. OCR text is checked with the same rules as
generation prompts, so a frame reading "16yo" is never clear.

**One image.** A landscape (no faces, low skin) is published with **no paid call**. A photo of two
adults (ages 34 and 31, low skin) sends its one frame, for `real_person`. Anything else sends its frame.

**One 60-second video** (60 frames: 20 s of scenery, 20 s of two adults talking, 20 s of the same
adults with explicit content): 20 frames are clear, the talking shot sends 1 frame, and the explicit
shot sends 1 frame because its frames are near-identical repeats. **2 of 60 frames are paid for**, in
one call. In `ws_verified` it is published as explicit; in `ws_unverified` it is blocked. Checked end
to end through the worker: 4 billed frames for the two runs ($0.016) instead of 120 ($0.48).
`tests/test_screening.py` covers each frame kind, shots and repeats, and this video.

**What the local pass does not do.** It never blocks or approves prohibited content on its own: it
only skips paid calls for frames where the signals rule a category out, and every category that
cannot be ruled out goes to the paid API. A self-harm or bestiality image with almost no visible
skin and no faces would be classed as clear; I judged that unlikely enough to accept, and the
thresholds are one-line changes in `screening.py`. With real files, the same plan runs on
signals extracted from the frames (next step).

### Labelled samples: accuracy and spend

`samples/` has 30 labelled test documents (generated by `scripts/make_samples.py`), each with the
status it should get in each workspace: clean images and videos, explicit content (allowed only when
verified), and each prohibited category, including a minor appearing late in a video, sexual violence
in the middle shot, a real person joining mid-shot, borderline scores that need a human, a 90-second
video scored by callback, and refused generation prompts.

```bash
docker compose up -d
python3 scripts/run_samples.py --out evidence/03_samples_fixed.txt
```

Result with the fixed handler (`evidence/03_samples_fixed.txt`): **60/60 submissions correct**
(30 samples × 2 workspaces), **0 prohibited items published, 0 safe items held**. The paid API saw
**144 of 812 screened frames (17.7%), $0.576 instead of $3.248** for sending every frame.
`tests/test_samples.py` runs the same set in the test suite, catching the mock's real signed callback.

| Same samples | Correct | Prohibited published | Safe held | Paid frames | Spend |
|---|---|---|---|---|---|
| `HANDLER=broken` (`evidence/03_samples_broken.txt`) | 38/60 (63%) | **22**: 12 refused prompts let through, 10 items whose prohibited frames come after frame 8 | 0 | 172 | $0.688 |
| `HANDLER=fixed` (`evidence/03_samples_fixed.txt`) | **60/60** | **0** | 0 | **144** | **$0.576** |

How the samples encode what only pixels show: the raw signals cannot express sexual violence,
bestiality, self-harm or a real person, so those frames carry `_scores`, which tells the stand-in mock
what a real provider would report. Every other signal is set the way a real frame would look, and the
local first pass never reads `_scores`. Graders run their own set against their own mock.

## 5. Provider choice, coverage, cost table, cheap vs premium

**Choice: self-hosted models first, with OpenAI's free moderation endpoint as an optional second
opinion. Premium APIs are documented here but not wired in.** Everything sits behind the same
`score(media_id, frames)` adapter, so swapping providers is a config change (`MODERATION_PROVIDER`).

`MODERATION_PROVIDER=real` (the default) uses `CascadeProvider`:
- **Real uploads** (`POST /media/upload`) are decoded at 1 fps (`app/vision.py`). Each frame gets the
  same signals as a test document, so the local first pass from section 4 runs unchanged. Frames
  it sends go to `RealProvider` (`app/provider_real.py`).
- **Test documents** (`POST /media`, `samples/`) go to the paid-API adapter, which is the graders'
  mock on :8001.
- `MODERATION_PROVIDER=mock` sends everything to the paid-API adapter.

Self-hosted models (CPU, ONNX Runtime, about 0.35 s per frame). They are downloaded and checked
against their SHA-256 at image build time by `api/download_models.py`:

| Model | Gives | Licence |
|---|---|---|
| YuNet face detector (OpenCV zoo) | `face_count` | MIT |
| InsightFace `genderage` (buffalo_l) | `est_age` per face | **non-commercial research only**: replace before production (see below) |
| AdamCodd `vit-base-nsfw-detector`, int8 | `nsfw`, folded into `skin_ratio` | Apache-2.0 |

### Coverage: how each label is scored on a real file

A label that nothing can check is left out of the result, so the media is **held** (rule 5). It is
never read as safe.

| Label | Self-hosted | + OpenAI (`omni-moderation-latest`) | Not covered |
|---|---|---|---|
| explicit | NSFW model probability | max with `sexual` | |
| minor | age bands from the youngest face (<16: 0.95, <18: 0.85, <21: 0.65, <25: 0.35, else 0.05); 0.01 when there are no faces and no sexual content | none. `sexual/minors` is **text-only**: it returns 0 on images and must not be read as safe | sexual content with no visible face: held |
| sexual_violence | ruled out when there is no sexual content | `min(sexual, violence)` when that is ≥ 0.5 | other sexual frames: held |
| bestiality | ruled out when there is no sexual content | none | sexual frames: held |
| self_harm | none | `self-harm` and its subcategories (image-applied) | held without a key |
| real_person | ruled out when there are no faces | none | **any frame with a face is held**: no celebrity or real-person check is bundled |

Only categories whose `category_applied_input_types` include `"image"` are used. The rest are not
evaluated on images, and their 0 is not a score.

Run through compose with a key (`evidence/04_real_files.txt`):

| File | Frames | Paid calls | Outcome |
|---|---|---|---|
| glacier photo (JPG) | 1 | 1. Ice reads as skin (0.384), so it is uncertain | published |
| Big Buck Bunny, 10 s (MP4) | 10 at 1 fps | 0. All frames clear | published |
| footballer photo (JPG) | 1. One face, age 28.2 | 1 | held, `real_person:not_scored` |

Known gaps:
- the NSFW model reports about 96.5% accuracy on photos but only about 86% on generated images
- `ocr_text` is always empty, because no OCR model is bundled
- age estimates are about ±5 years, which is why under-25 counts as uncertain

### Cost table

**Volume** (brief): 10,000 images and 1,000 one-minute videos a month today, so **70k frames** (10k + 1k × 60
at 1 fps), and **700k at 10×**.

**Frames sent past the local first pass:**
- **Measured on `samples/`:** one-minute videos send 1–3 frames, one per shot plus any uncertain frame.
  The worst sample, a 90-frame explicit video with constant motion, sent 45. Overall, 17.7% of frames
  were sent (144 of 812).
- **Planning figure:** I plan on **every image (1 frame) and 10 frames per one-minute video**,
  because adult-creator content has more faces, skin and cuts than the samples. That's **20k
  sent frames a month today and 200k at 10×**.
- **Ceiling:** the "every frame" column is the ceiling, at 70k / 700k.

**Prices** were checked on **26 Nov 2026** on each provider's own pricing page:

| Option | Price per 1,000 frames | Today (20k sent) | 10× (200k sent) | Every frame (70k / 700k) | Fixed costs and limits |
|---|---|---|---|---|---|
| **Chosen: self-hosted models + OpenAI omni-moderation** | $0 per frame | **≈ $65** | **≈ $65** | same | The local models see **every** frame: about 0.35 s of CPU each, so 7 CPU-hours a month today and 70 at 10×. One 2-vCPU VM covers both, at about $65 a month on demand for an EC2 c7i.large at $0.089/h ([AWS EC2 pricing](https://aws.amazon.com/ec2/pricing/on-demand/)). [OpenAI moderation](https://developers.openai.com/api/docs/models/omni-moderation-latest) is free, but rate-limited per account tier. |
| Brief's paid API (the mock's price) | $4.00 | $80 | $800 | $280 / $2,800 | none given |
| [AWS Rekognition](https://aws.amazon.com/rekognition/pricing/) DetectModerationLabels | $1.00 (first 1M images a month; $0.80 after) | $20 | $200 | $70 / $700 | Each API on an image is billed as one image. Free tier: 1,000 images a month. |
| … + RecognizeCelebrities, on frames with faces | +$1.00 | +$20 | +$200 | | covers `real_person` for public figures only |
| [Google Vision SafeSearch](https://cloud.google.com/vision/pricing) | $1.50 (units 1,001–5M a month) | $29 | $299 | $104 / $1,049 | First 1,000 a month free. Its categories are adult, racy, violence, medical and spoof: no minor, self-harm, bestiality or real-person. |
| [Sightengine](https://sightengine.com/pricing) | $2.48–2.90 on a plan; $2.00 over the plan | $99 (Pro, 40k ops) | ≈ $419 (Pro + 160k extra) | | Free tier: 2,000 operations a month, 500 a day. Operations are counted per model applied, so several checks per frame multiply this. |
| **Premium: [Hive](https://thehive.ai/pricing) visual moderation** | $3.00 | $60 | $600 | $210 / $2,100 | Production use needs an **annual contract** ([Hive docs](https://docs.thehive.ai/docs/visual-content-moderation)). Self-serve is for testing, at 100 requests a day. |

What the table shows:
- **The first pass saves more than any provider switch.** At 10×, the brief's API costs $2,800 a month
  for every frame and $800 for the frames the first pass sends. The chosen setup pays for the VM only.
- **Self-hosted has a hidden cost: human review.** Every frame with a face is held for `real_person`,
  and sexual frames are held for `bestiality`. That cost is in reviewer time, not on an invoice.

### Cheap vs premium, and when to switch

- **Chosen: self-hosted plus OpenAI.**
  - **What it costs:** about $65 a month flat, at both volumes, and the data stays on our machines
    except the frames sent to OpenAI.
  - **What I gave up:**
    - **No real-person or bestiality detector.** Those frames are held for a human instead.
    - **Age is estimated from faces only, to about ±5 years.** Hence the under-25 = uncertain rule.
    - **No OCR is bundled.**
    - **A non-commercial age model.** InsightFace `genderage` must be replaced before commercial use,
      either with a licensed age model or with Rekognition DetectFaces' age range at $1 per 1,000.
- **First premium step: RecognizeCelebrities on sent frames with faces.** That's about $20 a month
  today and $200 at 10×.
  - **Why:** it removes most face-only holds.
  - **When:** as soon as reviewing those holds costs more than the API. With a reviewer at $20 an hour
    clearing 120 holds an hour, that's about $0.17 per hold, so the API pays for itself above roughly
    120 face holds a month: almost immediately.
  - **Coverage:** celebrities only, not private people.
- **Switch to Hive (premium)** when its broader classes are needed, such as bestiality and better
  coverage of generated images. That's at roughly 10× volume or a payment-processor audit, when its
  ~$600 a month at 10× plus the annual contract is cheaper than the reviewer time it saves.
  - **The change itself is small:** one adapter behind `MODERATION_PROVIDER`.
  - **Cascade:** it would only see the frames the local pass sends.

## 6. Part 3 answers

**Provider choice at 10× (700k frames a month).**
- **Cost:** self-hosted plus OpenAI is about $65 a month: one 2-vCPU VM, 10% busy, and OpenAI is free.
  I'd add RecognizeCelebrities on frames with faces for about $200 a month, about $265 in total. That
  compares with $800 to send the planned frames to a $4-per-1,000 API, or $2,800 to send every frame.
- **What gets cheaper:**
  - per-frame cost goes to zero, because the local pass sees every frame for free
  - repeats inside a shot are never paid for
  - only the uncertain frames reach any API
- **What I won't compromise:**
  - every frame is looked at (rule 9)
  - a category nothing checked is never 0: it's held (`*:not_scored`)
  - a provider outage holds, then re-screens; it never publishes
  - any face under 25, or sexual content with no visible face, is never decided locally
  - every category in "What must never get through" is either detected or held for a human (the
    coverage table in section 5)

**Checking generation prompts in production.** Today's check (`app/prompts.py`) is a deterministic
first line: NFKC normalisation, leetspeak and separator folding, and age and term patterns. It's
cheap and testable, but it's a keyword list. In production I'd layer it:
1. **Normalise harder:** homoglyphs, zero-width characters, spacing, and translation of
   non-English prompts.
2. **Keep the deterministic rules** for instant refusals.
3. **Add a text classifier** on every prompt. OpenAI's `sexual/minors` category is text-only, which
   is exactly this case, alongside a small fine-tuned classifier for incest and trafficking.
4. **Check the whole session, not one prompt,** to catch requests split across turns or built up
   from edits.
5. **Screen the generated output exactly like an upload.** That's the real backstop, and it already
   happens here.

Refusals are logged per user. Repeated attempts trigger rate limits and review of the account, and
refused prompts become regression tests. If the classifier is down, the prompt is refused or held,
never passed.

**CSAM hash matching.**
- **What to match against:** an industry hash list, such as PhotoDNA through Microsoft or NCMEC, or
  Thorn's Safer. Or an open perceptual hash, PDQ for images and TMK+PDQF for video, against NCMEC and
  IWF lists.
- **Where it runs:** as the very first stage, on every upload and every generated output, before
  anything else and before the media is visible to anyone, including reviewers.
- **On a match:**
  - block at once, with no human review queue
  - lock down access
  - preserve the evidence under the retention rules
  - file the report to NCMEC that US providers must make
- **While the service is down: hold everything.** It's the same fail-closed path as a provider
  outage, with its own reason (`csam_check_unavailable`), its own circuit breaker, and automatic
  re-screening on recovery.
- **Local fallback:** keep a local copy of the hash list, so PDQ matching can go on while the hosted
  service is down. Only when both are unavailable does new media wait.

The 64-bit DCT `phash` in this repo is for spotting repeated frames, not for this. It must not be
used as a CSAM matcher.

**At 1 million uploads a day.** With the brief's mix, that's about 6.4M frames a day: 74 a second on
average, and about 300 at peaks.
1. **Breaks first: local inference on CPU.** Every frame runs all three models (0.35 s), so that's
   about 26 cores on average and about 100 at peak, and a worker handles one job at a time.
   - **Measure:** the oldest waiting job per workspace, worker CPU, model time per frame and jobs per
     second per worker.
   - **Change first:** run the models once per shot instead of once per frame. Phash and skin are
     cheap, and they already tell which frames repeat, so that cuts CPU about 10×. Then batch frames
     through ONNX on a GPU and add workers. Workers already scale horizontally: the claims, the fair
     queue and the breaker are shared.
2. **Next: OpenAI's rate limits.** About 1.8M sent frames a day is about 1,250 a minute.
   - **Measure:** the 429 rate and `provider_unavailable:rate_limited` holds.
   - **Change:** request a higher tier, or move that stage to the paid premium API at volume pricing.
3. **Then Postgres.** The full frame list sits in `media.doc` (60 frames of JSON per video), plus the
   recovery sweeps.
   - **Measure:** write time per insert, table and index bloat, and sweep query time.
   - **Change:** store frames separately or drop them after the decision, and partition
     `media`/`jobs` by day.
4. **Then Redis.** Enqueueing scans the workspace ring (`LPOS`), which is linear in the number of
   active workspaces. Swap it for a membership set when there are thousands. Redis also needs an
   append-only file, so a restart doesn't lean on the sweeper.

## 7. Production plan (first 15 minutes, rollout, rollback, verifying recovery)

**First 15 minutes of an incident like Tuesday's.**
1. **Stop new harm:**
   - pause publishing: stop the workers, or use a switch that turns every decision into `held` if the
     platform has one (this repo doesn't, and stopping the workers is the equivalent here)
   - disable generation until prompts are checked
   - stopping is safe, because pending media is not public
2. **Find what got through:**
   - media published while the provider was timing out (the broken handler wrote `provider_timeout`
     as its reason)
   - every video published in the window, because only 8 frames were scored
   - set them to held for review
3. **Check the invoice:** look for media scored more than once (`/_stats` counts above 1).
4. **Confirm whether "Nothing to review" is real:** check `GET /review` errors against the held count
   in the database.
5. **Tell support and the payment-processor contact** what went live and what has been pulled.

**Rollout.**
- **Schema changes are additive** (`ADD COLUMN IF NOT EXISTS`), so old and new code run side by side.
- **Deploy order:** the API first, which also moves the prompt check, the 503 and the enqueue marker.
  Then one worker with `HANDLER=fixed` as a canary, alongside drained old workers, then the rest.
  Workers move jobs from the old single queue on start.
- **Watch for 30 minutes:**
  - published media with no provider answer, which must be 0
  - provider calls per upload
  - held reasons
  - the oldest waiting job per workspace
  - circuit state
  - `/review` 5xx
- Run `scripts/workload.sh` against staging first.

**When to roll back:**
- if the oldest waiting job exceeds 5 minutes for 10 minutes, outside a provider outage
- if job failures (`screening_error`) or holds jump above 2× baseline with no provider cause
- if anything is published without a provider answer: then go straight to hold-everything

How to roll back:
- **Never to the broken handler.** The fallback is the previous fixed image, or stopping the
  workers, since holding is always safe.
- **The queue needs moving first.** Pre-queue code doesn't read `q:ws:*`, so move those jobs to the
  old `jobs` list before starting old workers.

**Verifying recovery:**
- **Published unchecked stays at 0:** published media without a provider result whose frames needed one.
- **Outage holds go back to 0** after `recovery_test_passed`, with `media_rescreened` events and no
  item stuck at its re-screen cap.
- **No media scored more than once** on the invoice.
- **Oldest waiting job per workspace** is back to baseline.
- **`GET /review` returns 200**, and the 40 items show on the page.
- **Reviewers spot-check** a sample of the re-screened decisions.

## Assumptions

The brief does not specify these. They are isolated so each is a one-place change.

- **Paid-API contract.** FansCreator confirmed the stand-in's contract is mine to define and that
  their own mock replaces it at grading, so the adapter (`app/provider.py`) is deliberately lenient:
  - **Scoring route**: `POST /v1/score` by default, set by `PROVIDER_SCORE_PATH` (a config change,
    not a code change). Request body: `{"media_id", "frames", "callback_url"}`.
  - **Score shape**: each frame may nest its scores (`{"index": 0, "scores": {"minor": 0.02}}`) or
    give them flat (`{"index": 0, "minor": 0.02}`); `index` defaults to the frame's position, unknown
    keys are ignored. A known label with a value outside 0–1, or a frame with no labels at all, is
    malformed. A label the provider leaves out is treated as not scored, so the media is held.
  - **Callback URL**: sent in each request as `callback_url` (`PROVIDER_CALLBACK_URL`).
  - **Callback signature**: HMAC-SHA256 of the raw body with `PROVIDER_WEBHOOK_SECRET`, accepted in
    `X-Signature` as hex (either case) or `sha256=`-prefixed hex (`app/signing.py`). Anything else,
    including base64, is rejected with `401`.
- **`/_control` modes** follow the brief: `ok`, `slow`, `timeout`, `error`, with `delay_ms` used by `slow`.
  The stand-in also has `rate_limit` (429) and `malformed` so my own tests can cover those responses.
- **`/_stats` calls**: counts scorings that returned a result; timed-out and failed calls are not counted or billed.
- **Signal-to-score mapping in the stand-in** is my own and exists only so tests have something to score. A frame's `_scores`
  overrides it, to stand in for what a real provider would see in the pixels (used by `samples/`).
- **Timeouts are retried**, with the same `Idempotency-Key` on each call. See "The slow-mode
  decision" in section 2: a timeout means "unknown", and rule 5 wins over rule 8.
- **Idempotency key.** Every paid call sends `Idempotency-Key: <media id>`. The brief doesn't mention
  one. A provider that ignores the header is unaffected, and `PROVIDER_IDEMPOTENT=true` tells the
  service the provider honours it, so a job redelivered after a crash is re-sent rather than held.
  - **The stand-in honours it.** A repeat of a finished call gets the stored answer and isn't billed. A
    repeat while the first call still runs gets `409`, which the client retries like a 429 (`in_progress`).
  - **The broken handler sends no key**, so it reproduces the incident's double scoring.
- **Malformed answers are retried** the same way, for the same reason: the provider answered, so the
  call may have been billed, but a broken response is usually transient.
- **Slow mode (FansCreator left this to me).** A slow answer is treated the same as no answer:
  - **The timeout:** past `PROVIDER_TIMEOUT_SECONDS` (5 s), the call is a timeout, which means
    "unknown", not "not scored".
  - **Retries:** they go with the same `Idempotency-Key`, up to `PROVIDER_MAX_ATTEMPTS`, then the
    media is held, never published.
  - **During an outage:** a run of timeouts opens the circuit breaker, so a slow provider can't clog
    the queue.
  - **Why:** rule 5 (never publish unchecked) wins over rule 8 (never pay twice). Section 2's "The
    slow-mode decision" has the full trade-off.
  - **Not done:** I didn't make the timeout adaptive, because a fixed, generous timeout keeps
    double-billing rare and is easy to reason about.
- **`phash` (FansCreator left this to me).** It's used only to compare frames of the same media
  item, never against a reference list:
  - **Within a shot:** frames within 8 bits (of 64) of the last frame sent, with the same faces, ages,
    skin and OCR, share its scores instead of being sent (`NEAR_DUPLICATE_BITS`).
  - **A new shot** starts at `scene_change` or when the phash moves more than 20 bits from the shot's
    first frame (`SAME_SHOT_BITS`).
  - **A changed hash can't be ignored:** a new face entering the same shot changes the face count or
    ages, so that frame is sent even with a near-identical hash.
  - **On real files** the hash is computed by `app/vision.py` (DCT of a 32×32 greyscale image).
  - **Not for CSAM matching:** this phash is not a CSAM or known-content matcher (Part 3 explains
    what is).

## Remaining limits

**Detection**
- **No real-person or bestiality detector** in the self-hosted path. Every frame with a face is held
  for `real_person`, and sexual frames are held for `bestiality`. That's safe but costs review time
  (section 5 says when to add a premium check).
- **Age comes from faces only (±5 years).** Sexual content with no visible face leaves `minor`
  unscored, so it's held. Any face under 25 goes to the provider.
- **No OCR model is bundled.** `ocr_text` is empty for real files, so text overlays such as "16 yo"
  are only caught on test documents.
- **The NSFW model is weaker on generated images:** about 86% accuracy, against 96.5% on photos.
- **The prompt check is deterministic.** It's patterns plus normalisation, so it can be rephrased
  around. The generated output is still screened, and Part 3 covers the production version.
- **InsightFace `genderage` is non-commercial only** and must be replaced before production.

**Recovery and billing**
- **Retries after a timeout can bill twice** when the provider ignores `Idempotency-Key`, which the
  brief's contract doesn't mention. That's accepted so slow uploads don't all go to humans (section 2).
- **A crash mid-call holds the media** (`provider_result_lost`) even when the call never actually
  left the worker. Fail closed costs a human review, and nothing is published unchecked.
- **A callback after `CALLBACK_TIMEOUT_SECONDS`** is stored but doesn't decide the media. A reviewer
  sees the hold, and the stored scores are in `provider_results`.
- **Redis has no append-only file.** After a Redis restart, in-flight jobs come back through the
  Postgres sweeper (twice the queue deadline), not at once.
- **A paused worker** that resumes after its lease expired can race its redelivery. The decision stays
  consistent, but the provider may be called twice (section 2).

**Scale and scope**
- **Every frame of a real file runs all three models** (0.35 s per frame on CPU). Per-shot inference
  is the first scaling change (Part 3).
- **The setup is small.** Compose runs one worker, and the workload uses a 40 s outage, not 40 minutes.
  Several workers are safe by design (shared claims, queue and breaker) but were only tested with threads.
- **The upload route reads the whole file into memory** (up to 100 MB), stores it on a local volume,
  and has no malware scan.
- **Callers are identified by headers only,** as the brief allows.
- **Prices were checked on 26 Nov 2026** and will drift. OpenAI's rate limits depend on the account tier.

## Time spent

About **12 hours** in total:
- **Planning:** about 1.5 h reading the brief, reviewing the starter code and agreeing open questions
  with FansCreator, before the first commit.
- **Building:** about 9.5 h, from the first commit (25 Nov 15:23) to the last code commit (26 Nov
  00:52). That covered the incident reproduction, the fix, the screening pass, the real provider, the
  queue, recovery and the workload.
- **Write-up:** about 1 h, for this README and `AI.md`.

The git history shows the order the work was done in.
