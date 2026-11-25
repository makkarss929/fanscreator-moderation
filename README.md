# Content moderation service (FansCreator test task)

Status: **work in progress**. This commit reproduces the incident with a deliberately broken
handler and failing tests. The fix, the real provider and the review page come in later commits.

## Run

```bash
cp .env.example .env
docker compose up --build        # API on :8000, paid-API mock stand-in on :8001
```

Seeded on startup: `ws_verified` (admin_v, member_v) and `ws_unverified` (admin_u, member_u).
Callers are identified by the `X-User-Id` and `X-Workspace-Id` headers.

## Tests

```bash
# against Postgres and the mock service, inside compose
docker compose run --rm api python -m pytest -q

# fast loop without Docker (in-memory store, mock stand-in started on a free port)
cd api && uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements.txt
.venv/bin/python -m pytest -q
```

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
