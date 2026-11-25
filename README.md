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
TODO

## 3. Before and after
TODO: media published unchecked, provider calls per upload, age of the oldest waiting job.

## 4. Screening decision path (one image, one 60-second video)
TODO

## 5. Provider choice, coverage, cost table, cheap vs premium
TODO

## 6. Part 3 answers
TODO

## 7. Production plan (first 15 minutes, rollout, rollback, verifying recovery)
TODO

## Assumptions

The brief does not specify these. They are isolated so each is a one-place change.

- **Paid-API scoring route**: `POST /v1/score` with `{"media_id", "frames", "callback_url"}`
  (`api/app/provider.py`, `mock_provider/main.py`).
- **`/_control` modes** follow the brief: `ok`, `slow`, `timeout`, `error`, with `delay_ms` used by `slow`.
  The stand-in also has `rate_limit` (429) and `malformed` so my own tests can cover those responses.
- **`/_stats` calls**: counts scorings that returned a result; timed-out and failed calls are not counted or billed.
- **Signal-to-score mapping in the stand-in** is my own and exists only so tests have something to score.

## Remaining limits
TODO

## Time spent
TODO
