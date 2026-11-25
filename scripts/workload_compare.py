"""Side-by-side summary of two workload results (scripts/workload.sh)."""
import json
import sys

before, after = (json.load(open(p)) for p in sys.argv[1:3])


def get(d, path):
    for k in path.split("."):
        d = d.get(k) if isinstance(d, dict) else None
    return "-" if d is None else d


ROWS = [
    ("Media published unchecked (all uploads)", "all.published_unchecked"),
    ("  prohibited content published", "all.prohibited_published"),
    ("  published with no provider answer", "all.published_without_answer"),
    ("Provider calls per upload (all)", "all.provider_calls_per_upload"),
    ("  per video", "videos.provider_calls_per_upload"),
    ("  per image", "images_during_outage.provider_calls_per_upload"),
    ("Billed frames per upload (all)", "all.billed_frames_per_upload"),
    ("Spend for the whole run ($)", "billed_total"),
    ("Oldest waiting job, videos, during outage (s)", "oldest_waiting_s.videos_during_outage"),
    ("Oldest waiting job, videos, after outage (s)", "oldest_waiting_s.videos_after_outage"),
    ("Oldest waiting job, images, during outage (s)", "oldest_waiting_s.images_during_outage"),
    ("Oldest waiting job, images, after outage (s)", "oldest_waiting_s.images_after_outage"),
    ("Image upload -> first decision, during outage, p95 (s)", "image_wait_during_outage.first_decision_s.p95"),
    ("Image upload -> screened decision, during outage, p95 (s)", "image_wait_during_outage.screened_s.p95"),
    ("Images held in the outage: provider back -> screened, p95 (s)",
     "image_wait_during_outage.screened_after_provider_back_s.p95"),
    ("Image upload -> screened decision, after outage, p95 (s)", "image_wait_after_outage.screened_s.p95"),
    ("Videos published / held / blocked", None),
    ("Images (all) published / held / blocked", None),
]


def triple(d, *groups):
    vals = [sum(d[g][k] for g in groups) for k in ("published", "held", "blocked")]
    return " / ".join(map(str, vals))


print(f"Workload: {before['videos']['uploads']} videos (ws_unverified) + "
      f"{before['images_during_outage']['uploads'] + before['images_after_outage']['uploads']} images (ws_verified), "
      f"provider down for the first {before['timeline']['provider_back_s']:.0f} s")
print()
w = max(len(r[0]) for r in ROWS) + 2
print(f"{'':{w}}{'before (broken)':>18}{'after (fixed)':>16}")
for label, path in ROWS:
    if path:
        b, a = get(before, path), get(after, path)
    elif label.startswith("Videos"):
        b, a = triple(before, "videos"), triple(after, "videos")
    else:
        b = triple(before, "images_during_outage", "images_after_outage")
        a = triple(after, "images_during_outage", "images_after_outage")
    print(f"{label:{w}}{str(b):>18}{str(a):>16}")
print()
print(f"Run length (s): before {before['timeline']['ended_s']}, after {after['timeline']['ended_s']}")
