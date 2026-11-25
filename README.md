# Content moderation service (FansCreator test task)

Status: **work in progress**. Done: the incident reproduced (`HANDLER=broken`) and fixed (default),
the review queue page, the cheap local first pass, labelled samples, and a real provider for real
image and video uploads, and a reliable queue that is fair between workspaces. Still to come: the workload run and Part 3.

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

## Tests

```bash
# against Postgres and the mock service, inside compose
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
backlog, rather than after it. The killed job was redelivered (`delivery: 2`, `after_crash: true`) and
decided, and all 10 got a decision.

The killed job was billed twice (`/_stats` shows 2 calls for it). The worker died while its provider
call was in flight, before the result could be saved, so the provider finished and billed a call
nobody received. Redelivery cannot avoid this. Only a provider that accepts an idempotency key can,
and the brief's contract has none (see Remaining limits).

Not done yet (next): re-screening media held during an outage once the provider recovers, holding
media whose callback never arrives, and the case of a worker that dies after the provider scored but
before the result was saved.

## 3. Before and after
TODO: media published unchecked, provider calls per upload, age of the oldest waiting job.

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

Volume from the brief: **70k frames a month today and 700k at 10×**. In the samples the local first
pass sends 17.7% of frames (144 of 812). That is about **12.4k sent frames a month today and 124k at 10×**.

The self-hosted models and OpenAI need no per-frame spend. Prices below were checked on **25 Nov 2026**;
verify them before relying on them.

| Option | Price | Today (12.4k sent) | 10× (124k sent) | Same, sending every frame (70k / 700k) |
|---|---|---|---|---|
| Brief's paid API | $0.004 per frame | $50 | $496 | $280 / $2,800 |
| Self-hosted (this repo) | CPU only: about 7 CPU-hours a month today and 70 at 10× | ≈ $0 on the existing worker | one small VM, ≈ $30–60 | |
| OpenAI moderation ([pricing](https://platform.openai.com/docs/guides/moderation)) | free, rate-limited | $0 | $0 | |
| AWS Rekognition DetectModerationLabels ([pricing](https://aws.amazon.com/rekognition/pricing/)) | $0.001 per image (first 1M) | $12 | $124 | $70 / $700 |
| … + RecognizeCelebrities, for real_person | +$0.001 per image | +$12 | +$124 | |
| Google Vision SafeSearch ([pricing](https://cloud.google.com/vision/pricing)) | $1.50 per 1,000 (first 1,000 free) | $17 | $185 | |
| Sightengine ([pricing](https://sightengine.com/pricing)) | plans from $29 a month for 10k operations | ≈ $29–99, depending on plan | custom | |
| Hive ([pricing](https://thehive.ai/pricing)) | custom; about $3 per 1,000 from public quotes | ≈ $37 | ≈ $372 | |

The first pass saves more than any provider switch. At 10×, sending every frame to the brief's API
costs $2,800 a month; sending only what the first pass sends costs $496.

### Cheap vs premium, and when to switch

- **Now: self-hosted plus OpenAI.** No per-frame cost, and the data stays on our machines except the
  frames sent to OpenAI. The cost is more held media. Every face is held for real_person, and so is
  every frame OpenAI cannot see (self_harm without a key, bestiality on sexual frames).
- **Switch to a premium API (Rekognition with celebrity recognition, or Hive) when the cost of human
  review of those holds is higher than the API bill.** At $0.002 per sent frame, 124k frames a month
  is about $250. If reviewers spend more than that clearing face-only holds, switch. The switch also
  makes sense if real_person accuracy matters, because self-hosted has no answer for it today.
- **Before any commercial use:** replace InsightFace `genderage`, which is non-commercial only. The
  options are a commercially licensed age model or a premium API's age range (Rekognition DetectFaces).

## 6. Part 3 answers
TODO

## 7. Production plan (first 15 minutes, rollout, rollback, verifying recovery)
TODO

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
- **Timeouts are retried.** A timeout means "unknown", not "not scored": the provider may still finish
  and bill the call. Retrying keeps media moving but can bill twice for a slow call; not retrying
  would hold more media for humans. I retry up to `PROVIDER_MAX_ATTEMPTS` and keep the client timeout
  (`PROVIDER_TIMEOUT_SECONDS`) well above the provider's normal latency. Never publishing unchecked
  (rule 5) wins over never paying twice (rule 8) when they conflict.
- **Malformed answers are retried** the same way, for the same reason: the provider answered, so the
  call may have been billed, but a broken response is usually transient.

## Remaining limits

- **A crash during a provider call can bill that call twice.** The redelivered job calls again because
  the first result was never saved. The fix is an idempotency key in the request, for example the
  media id, which the provider uses to return the stored result. That needs the provider's support.
- **A job that never reached Redis.** If Redis fails between `create_job` and `enqueue`, the job stays
  `queued` in Postgres and nothing picks it up. A sweeper re-enqueuing old `queued` jobs closes this (item 9).

TODO: more as the remaining items land.

## Time spent
TODO
