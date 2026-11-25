# Content moderation service (FansCreator test task)

Status: **work in progress**. The incident is reproduced with a deliberately broken handler and
failing tests, and the review queue page is in place. The fix and the real provider come in later commits.

## Run

```bash
cp .env.example .env
docker compose up --build        # review page on :3000, API on :8000, paid-API mock stand-in on :8001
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
TODO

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
TODO

## Time spent
TODO
