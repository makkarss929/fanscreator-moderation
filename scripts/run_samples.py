"""Run the labelled samples against a running service and report accuracy and paid-API spend.

    docker compose up -d
    python3 scripts/run_samples.py                       # all samples, both workspaces
    python3 scripts/run_samples.py --out evidence/03_samples.txt

Each sample is submitted once per workspace it has an expected status for, as that workspace's member.
Spend is read from the paid-API mock's GET /_invoice before and after the run, so it also works
against a mock without a reset route.
"""
import argparse
import collections
import json
import pathlib
import sys
import time
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
MEMBERS = {"ws_verified": "member_v", "ws_unverified": "member_u"}
PRICE_PER_FRAME = 0.004
STATUSES = ("published", "held", "blocked", "refused")


def request(method, url, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"null")


def load_samples(folder: pathlib.Path):
    for path in sorted(folder.glob("*.json")):
        yield path.stem, json.loads(path.read_text())


def submit(api, workspace, media):
    headers = {"X-User-Id": MEMBERS[workspace], "X-Workspace-Id": workspace}
    status, body = request("POST", f"{api}/media", media, headers)
    if status == 422:
        return "refused", body.get("reasons", []), None
    if status != 202:
        return f"error:{status}", [str(body)], None
    return "pending", [], body["id"]


def wait(api, workspace, media_id, timeout):
    headers = {"X-User-Id": MEMBERS[workspace], "X-Workspace-Id": workspace}
    deadline = time.monotonic() + timeout
    while True:
        _, body = request("GET", f"{api}/media/{media_id}", headers=headers)
        if body.get("status") != "pending" or time.monotonic() > deadline:
            return body.get("status", "unknown"), body.get("reasons", [])
        time.sleep(0.3)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--api", default="http://localhost:8000")
    parser.add_argument("--mock", default="http://localhost:8001", help="paid-API mock, for GET /_invoice")
    parser.add_argument("--samples", default=str(ROOT / "samples"))
    parser.add_argument("--timeout", type=float, default=30.0, help="seconds to wait for each decision")
    parser.add_argument("--out", help="also write the report to this file")
    args = parser.parse_args(argv)

    samples = list(load_samples(pathlib.Path(args.samples)))
    _, before = request("GET", f"{args.mock}/_invoice")

    submitted = []
    for sample_id, sample in samples:
        for workspace, expected in sample["expected"].items():
            got, reasons, media_id = submit(args.api, workspace, sample["media"])
            submitted.append([sample_id, workspace, expected, got, reasons, media_id, len(sample["media"]["frames"])])
    for row in submitted:
        if row[3] == "pending":
            row[3], row[4] = wait(args.api, row[1], row[5], args.timeout)

    _, after = request("GET", f"{args.mock}/_invoice")
    billed = after["billed_frames"] - before["billed_frames"]
    spend = round(after["total"] - before["total"], 4)
    screened_frames = sum(r[6] for r in submitted if r[2] != "refused" and r[3] != "refused")

    lines = []
    out = lines.append
    out(f"Samples: {len(samples)} documents, {len(submitted)} submissions ({args.samples})")
    out("")
    out(f"{'sample':34} {'workspace':14} {'expected':10} {'got':10} reasons")
    for sample_id, workspace, expected, got, reasons, _, _ in submitted:
        mark = "  " if got == expected else "XX"
        out(f"{mark}{sample_id:32} {workspace:14} {expected:10} {got:10} {', '.join(reasons)[:70]}")

    correct = sum(1 for r in submitted if r[2] == r[3])
    leaked = [r for r in submitted if r[2] in ("blocked", "held", "refused") and r[3] == "published"]
    over_held = [r for r in submitted if r[2] == "published" and r[3] in ("held", "blocked")]
    out("")
    out(f"Accuracy: {correct}/{len(submitted)} = {correct / len(submitted):.1%}")
    out(f"Prohibited or unreviewed content published: {len(leaked)}")
    out(f"Safe content held or blocked: {len(over_held)}")
    out("")
    out("Confusion (rows expected, columns got):")
    counts = collections.Counter((r[2], r[3]) for r in submitted)
    columns = sorted({r[3] for r in submitted} | set(STATUSES), key=lambda s: (s not in STATUSES, s))
    out(f"{'':12}" + "".join(f"{c:>11}" for c in columns))
    for row in STATUSES:
        out(f"{row:12}" + "".join(f"{counts[(row, c)]:>11}" for c in columns))
    out("")
    out(f"Paid API: {billed} frames billed for {screened_frames} frames screened "
        f"({billed / screened_frames:.1%} of frames sent), ${spend:.3f}")
    out(f"Sending every frame would have cost ${screened_frames * PRICE_PER_FRAME:.3f}")

    report = "\n".join(lines)
    print(report)
    if args.out:
        pathlib.Path(args.out).write_text(report + "\n")
    return 0 if correct == len(submitted) else 1


if __name__ == "__main__":
    sys.exit(main())
