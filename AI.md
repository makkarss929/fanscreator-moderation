# AI use

## Tools

| Tool | Used for |
|---|---|
| **Microsoft Copilot** (chat) | The starter scaffold: compose file, FastAPI skeleton, the mock stand-in, the deliberately broken handler and the first incident tests. |
| **Claude Code** (Claude Opus, in VS Code) | Reviewing the scaffold and the brief, drafting my questions to FansCreator, then most of the implementation: the fixed handler (one commit per change), the local first pass, the labelled samples, the real provider (self-hosted models + OpenAI), the queue, recovery and circuit breaker, the workload and crash scripts, the review page, and drafts of this README. Commits made with it carry a `Co-Authored-By: Claude` line. |
| **OpenAI `omni-moderation-latest`** | Not a coding tool: it's part of the real provider (section 5 of the README). |

I decided the scope and design: what to ask FansCreator, and the order of the work. I reviewed each
change before it was committed and asked for several to be reverted or redone.

## What I checked

- **Tests, in two places.** I ran the test suite locally (in-memory store, local mock) and inside
  `docker compose` against Postgres, Redis and the mock. It ended at 228 tests.
- **The incident.** I ran `HANDLER=broken` to see the five incident tests fail before the fix, and
  again after later changes, to check they still reproduce (that's how the symptom 4 problem below
  was found).
- **The demos, in the running stack.** I ran each one myself, and the outputs in `evidence/` are from
  those runs:
  - real JPG and MP4 uploads
  - the samples report
  - the SIGKILL burst
  - the crash after scoring
  - the outage recovery
  - the 200-video workload before and after
- **The database itself.** I read the Postgres tables directly, to check that provider results,
  jobs and decisions matched what the API said.
- **The diff before every commit,** plus a check that no API key was in it. The OpenAI key lives only
  in `.env`, which is gitignored.
- **Prices,** on each provider's own pricing page on 26 Nov 2026, not from memory. Several earlier
  figures were wrong (below).

## Incorrect suggestions and mistakes caught

**In the scaffold (Copilot):**
- **The worker died on an empty queue.** redis-py 8 defaults `socket_timeout` to 5 s, the same as
  the 5 s `BRPOP` block, so an idle worker raised `TimeoutError` and exited. With no restart policy,
  every later upload stayed `pending`. I found it by watching the stack, not from a test. Fixed in
  `e061f96`: a longer socket timeout, pop errors logged, and the worker restarting.
- **A missing `explicit` score counted as 0,** so explicit content could be published in an
  unverified workspace by omission. A handler crash also left media `pending` forever. Fixed in
  `093140c`.
- **The mock's control modes didn't match the brief's names** (`fail` instead of `error`). Also fixed
  in `093140c`.

**From Claude Code:**
- **Celery + Flower.** I asked whether to use Celery and Flower as the queue, as a question. The
  answer itself raised the main risk:
  - Celery delivers *at least once*, so the same job can run twice and be billed twice by the paid
    API (rule 8).
  - With `acks_late`, a visibility timeout shorter than a long video job hands it to a second worker
    while the first is still running.
  - Without `acks_late`, a worker crash loses the job.

  It then built the Celery version anyway, without being asked. I had it reverted, and kept a small
  Redis queue with a Postgres claim, where those guarantees are explicit and tested.
- **The first fixed handler was rolled back and redone** as seven separate commits, one per defect,
  so each fix can be reviewed against its rule and symptom.
- **OpenAI's `sexual/minors` returns 0 on images.** It's a text-only category, and reading that 0 as
  "safe" would have cleared minors. Now only categories whose `category_applied_input_types` include
  `image` are used.
- **The idempotency key hid one of the incident's bugs.** Once every call carried the key, the mock
  deduplicated the broken handler's double scoring, and symptom 4 silently stopped reproducing. I
  caught it by re-running the broken tests. The key is now part of the fixed handler only.
- **The mock made a repeated key wait for the still-running call.** That made re-screens time out
  after the provider had recovered, and reopened the circuit. The workload showed it, and the mock
  now answers `409 in progress`, as Stripe-style idempotency does.
- **Recovery design flaws the workload exposed:**
  - every job spent its retries during the outage, clogging the queue
  - re-screens went oldest-first across workspaces
  - the recovery test job was sent while the circuit was open
  - failed test jobs used up an item's re-screens, leaving 10 items stuck

  Each was fixed and the workload re-run: the circuit breaker, fair re-screening and the test-job
  rules.
- **nginx resolved `api` once at startup,** so recreating the api container left the review page on
  `502`. Found by checking the page by hand after the workload runs.
- **Tests wrote into the dev database,** and the test fixture exhausted Postgres connections. The
  Postgres tests now use their own database (`moderation_test`) with small pools.
- **Wrong or unchecked claims in drafts:**
  - prices quoted before they were checked (Hive needs an annual contract for production; SafeSearch
    has no minor or self-harm category)
  - a README line citing a concurrent-claim test that didn't exist in that form
  - a production plan relying on a "hold everything" switch the code doesn't have

  All corrected before committing.

## What I have not verified

- **The graders' mock.** Its scoring route, response shape and signature format may differ from my
  stand-in. The adapter accepts the likely variants (`PROVIDER_SCORE_PATH`, nested or flat scores,
  hex or `sha256=` signatures), but I haven't run against it.
- **Detection accuracy on real prohibited content.** No real explicit, CSAM-like, self-harm or
  sexual-violence images were used. The NSFW model's accuracy comes from its model card (96.5% on
  photos, 86% on generated images). The age model's ±5 years, and YuNet on generated faces, were not
  measured on representative content.
- **OpenAI moderation at volume:** its rate limits for my account tier, and changes behind
  `omni-moderation-latest`.
- **Some crash cases:** two separate worker processes crashing, a Redis restart losing
  `q:processing`, and a host or VM crash. These are covered by in-process tests or reasoning, not by
  a real run.
- **Scale and cost figures.** The 0.35 s per frame was measured on my laptop's CPU, so the
  1M-uploads-a-day figures and the VM sizing are estimates. Prices were checked once, on
  26 Nov 2026.
- **The review page** was tested with Vitest and checked by hand in one browser, not across browsers.
- **No Loom was recorded.** The real-file evidence is the log in `evidence/04_real_files.txt`.
