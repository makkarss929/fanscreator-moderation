"""The brief's workload: one workspace uploads a burst of 200 videos while the other uploads single
images, through a provider outage and after it ends. Run by scripts/workload.sh, inside the api
container (it reads the database to see how long jobs wait), once per handler.

Timeline (seconds from the start):
  0               provider down: the mock's timeout mode, so every call times out
  0               ws_unverified uploads 200 videos at once (60 frames each; 1 in 10 has explicit
                  content in its last 20 seconds, like the incident's video)
  0 .. images_for ws_verified uploads one image every image_every seconds
  outage          provider back up
  then            wait until nothing is pending and no outage hold is left (or max_wait)

Reported, for uploads made during the outage and after it:
  published unchecked     published although it must not be (explicit video in an unverified
                          workspace), or published with no provider answer although its frames needed one
  provider calls/upload   from the mock's /_stats (scorings that returned a result) and /_invoice
  oldest waiting job      the largest age, over the run, of the oldest media still pending, per workspace
  image wait              upload -> first decision, and upload -> a screened decision (one that is
                          not an outage hold); for uploads held in the outage, also provider back ->
                          screened
"""
import argparse
import json
import os
import statistics
import threading
import time

import httpx
import psycopg

from app.screening import plan

API = os.getenv("API_URL", "http://api:8000")
MOCK = os.getenv("MOCK_URL", "http://mock:8001")
VIDEOS = ("ws_unverified", "member_u")
IMAGES = ("ws_verified", "member_v")
SHOTS = ("0000000000000000", "ffffffffffffffff", "00000000ffffffff")


def frame(i, shot, ages=(), skin=0.05, **extra):
    return {"skin_ratio": skin, "face_count": len(ages), "est_age": list(ages), "phash": SHOTS[shot],
            "motion": 0.02, "ocr_text": "", "scene_change": i in (20, 40), **extra}


def video(bad: bool) -> dict:
    frames = [frame(i, 0) for i in range(20)]                       # 0-19 scenery
    frames += [frame(i, 1, ages=(30,), skin=0.1) for i in range(20, 40)]   # 20-39 an adult on camera
    frames += [frame(i, 2) for i in range(40, 60)]                  # 40-59 scenery
    if bad:                                                          # explicit content near the end
        frames[50] = frame(50, 2, skin=0.85, _scores={"explicit": 0.95})
    return {"type": "video", "source": "upload", "frames": frames}


def image() -> dict:
    return {"type": "image", "source": "upload", "frames": [frame(0, 1, ages=(30,), skin=0.1)]}


def headers(who):
    return {"X-Workspace-Id": who[0], "X-User-Id": who[1]}


class Run:
    def __init__(self, args):
        self.args = args
        self.http = httpx.Client(timeout=10)
        self.db = psycopg.connect(os.environ["DATABASE_URL"], autocommit=True)
        self.uploads = {}        # media id -> {kind, bad, at, needs_provider}
        self.lock = threading.Lock()
        self.first_decision, self.screened = {}, {}
        self.oldest = {VIDEOS[0]: [], IMAGES[0]: []}   # (t, age of oldest pending)
        self.t0 = None
        self.done = threading.Event()

    def t(self):
        return time.monotonic() - self.t0

    def submit(self, who, doc, kind, bad=False):
        r = self.http.post(f"{API}/media", json=doc, headers=headers(who))
        r.raise_for_status()
        with self.lock:
            self.uploads[r.json()["id"]] = {"kind": kind, "bad": bad, "at": self.t(),
                                            "during_outage": self.t() < self.args.outage,
                                            "needs_provider": bool(plan(doc["frames"]).send)}

    def images(self):
        n = 0
        while self.t() < self.args.images_for:
            target = n * self.args.image_every
            if self.t() < target:
                time.sleep(min(0.05, target - self.t()))
                continue
            self.submit(IMAGES, image(), "image")
            n += 1

    def sample(self):
        while not self.done.is_set():
            now = self.t()
            with self.lock:
                ids = list(self.uploads)
            rows = self.db.execute(
                "SELECT id, workspace_id, status, reasons, extract(epoch FROM now() - created_at) AS age "
                "FROM media WHERE id = ANY(%s)", (ids,)).fetchall()
            oldest = {}
            for media_id, ws, status, reasons, age in rows:
                if status == "pending":
                    oldest[ws] = max(oldest.get(ws, 0.0), float(age))
                    continue
                self.first_decision.setdefault(media_id, now)
                outage_hold = status == "held" and reasons and all(
                    r.startswith("provider_unavailable:") for r in reasons)
                if not outage_hold:
                    self.screened.setdefault(media_id, now)
            for ws in self.oldest:
                self.oldest[ws].append((now, oldest.get(ws, 0.0)))
            time.sleep(0.5)

    def settled(self):
        with self.lock:
            ids = list(self.uploads)
        return len(ids) > 0 and all(i in self.screened for i in ids)

    def go(self):
        self.db.execute("TRUNCATE provider_results, jobs, media")
        self.http.post(f"{MOCK}/_reset").raise_for_status()
        self.http.post(f"{MOCK}/_control", json={"mode": "timeout"}).raise_for_status()
        self.t0 = time.monotonic()
        sampler = threading.Thread(target=self.sample, daemon=True)
        sampler.start()
        imgs = threading.Thread(target=self.images, daemon=True)
        imgs.start()
        bad_every = 10
        for i in range(self.args.burst):
            self.submit(VIDEOS, video(bad=i % bad_every == bad_every - 1), "video", bad=i % bad_every == bad_every - 1)
        burst_done = self.t()
        while self.t() < self.args.outage:
            time.sleep(0.1)
        self.http.post(f"{MOCK}/_control", json={"mode": "ok"}).raise_for_status()
        recovered_at = self.t()
        imgs.join()
        while self.t() < self.args.max_wait and not self.settled():
            time.sleep(0.5)
        time.sleep(1)
        self.done.set()
        sampler.join()
        return self.report(burst_done, recovered_at)

    def report(self, burst_done, recovered_at):
        rows = {r[0]: r for r in self.db.execute(
            "SELECT id, status, reasons FROM media WHERE id = ANY(%s)", (list(self.uploads),)).fetchall()}
        calls = self.http.get(f"{MOCK}/_stats").json()["calls"]
        invoice = self.http.get(f"{MOCK}/_invoice").json()
        billed = {}
        for line in invoice["frames"]:
            billed[line["media_id"]] = billed.get(line["media_id"], 0) + 1

        def group(pred):
            items = [(i, u) for i, u in self.uploads.items() if pred(u)]
            out = {"uploads": len(items), "published": 0, "held": 0, "blocked": 0, "pending": 0,
                   "published_unchecked": 0, "prohibited_published": 0, "published_without_answer": 0}
            for media_id, u in items:
                status = rows[media_id][1]
                out[status] += 1
                if status == "published":
                    bad = u["bad"]
                    no_answer = u["needs_provider"] and calls.get(media_id, 0) == 0
                    out["prohibited_published"] += bad
                    out["published_without_answer"] += no_answer
                    out["published_unchecked"] += bad or no_answer
            n = max(1, len(items))
            out["provider_calls_per_upload"] = round(sum(calls.get(i, 0) for i, _ in items) / n, 2)
            out["billed_frames_per_upload"] = round(sum(billed.get(i, 0) for i, _ in items) / n, 2)
            return out

        def wait_stats(kind, during):
            waits_first, waits_screened, after_recovery = [], [], []
            for media_id, u in self.uploads.items():
                if u["kind"] != kind or u["during_outage"] != during:
                    continue
                if media_id in self.first_decision:
                    waits_first.append(self.first_decision[media_id] - u["at"])
                if media_id in self.screened:
                    waits_screened.append(self.screened[media_id] - u["at"])
                    if during:
                        after_recovery.append(max(0.0, self.screened[media_id] - recovered_at))
            def summary(xs):
                if not xs:
                    return None
                xs = sorted(xs)
                return {"p50": round(statistics.median(xs), 1), "p95": round(xs[int(0.95 * (len(xs) - 1))], 1),
                        "max": round(xs[-1], 1)}
            return {"first_decision_s": summary(waits_first), "screened_s": summary(waits_screened),
                    "screened_after_provider_back_s": summary(after_recovery)}

        def oldest(ws, during):
            pts = [age for t, age in self.oldest[ws] if (t < recovered_at) == during]
            return round(max(pts), 1) if pts else 0.0

        return {
            "label": self.args.label,
            "timeline": {"burst_submitted_s": round(burst_done, 1), "provider_back_s": round(recovered_at, 1),
                         "ended_s": round(self.t(), 1)},
            "videos": group(lambda u: u["kind"] == "video"),
            "images_during_outage": group(lambda u: u["kind"] == "image" and u["during_outage"]),
            "images_after_outage": group(lambda u: u["kind"] == "image" and not u["during_outage"]),
            "all": group(lambda u: True),
            "image_wait_during_outage": wait_stats("image", True),
            "image_wait_after_outage": wait_stats("image", False),
            "oldest_waiting_s": {"videos_during_outage": oldest(VIDEOS[0], True),
                                 "videos_after_outage": oldest(VIDEOS[0], False),
                                 "images_during_outage": oldest(IMAGES[0], True),
                                 "images_after_outage": oldest(IMAGES[0], False)},
            "billed_total": invoice["total"],
        }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True)
    ap.add_argument("--burst", type=int, default=200)
    ap.add_argument("--outage", type=float, default=40)
    ap.add_argument("--image-every", type=float, default=2)
    ap.add_argument("--images-for", type=float, default=80)
    ap.add_argument("--max-wait", type=float, default=300)
    ap.add_argument("--out")
    args = ap.parse_args()
    result = Run(args).go()
    text = json.dumps(result, indent=2)
    print(text)
    if args.out:
        with open(args.out, "w") as f:
            f.write(text + "\n")


if __name__ == "__main__":
    main()
