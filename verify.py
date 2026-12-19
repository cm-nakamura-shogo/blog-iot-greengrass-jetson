"""Check the captured Jetson output against S3 without network access."""

from pathlib import Path
import argparse, collections, datetime, gzip, hashlib, itertools, json
from edge import aggregate, paired, score


def check(test, msg):
    if not test:
        raise ValueError(msg)


def load(p):
    def lines(name):
        return [json.loads(line) for line in (p / name).read_text().splitlines()]

    clock = lambda x: datetime.datetime.fromisoformat(x.replace("Z", "+00:00"))
    events = []
    for line in (p / "device.log").read_text().splitlines():
        if "Connection interrupted" in line or "Connection resumed" in line:
            events.append(
                (line.split()[0], "down" if "interrupted" in line else "up", None)
            )
        elif ": stdout. {" in line and ("Inference:" in line or "Collector:" in line):
            payload, _ = json.JSONDecoder().raw_decode(line.split(": stdout. ", 1)[1])
            events.append(
                (
                    line.split()[0],
                    "scores" if "Inference:" in line else "features",
                    payload,
                )
            )
    return dict(
        events=sorted(events, key=lambda x: clock(x[0])),
        samples=lines("samples.jsonl"),
        scores=lines("scores.jsonl"),
        features=lines("features.jsonl"),
        models={v: (p / (v + ".json")).read_text() for v in ("1.0.0", "1.1.0")},
    )


def verify(data):
    def table(rows, label):
        counts = collections.Counter(x["ts"] for x in rows)
        repeated = sum(n - 1 for n in counts.values())
        check(not repeated, f"{label}: {repeated} duplicate timestamps")
        return {r["ts"]: r for r in rows}

    cloud = {k: table(data[k], k) for k in ("features", "scores")}
    raw = table(data["samples"], "samples")
    local = {k: [] for k in cloud}
    intervals = []
    down = None
    for at, k, payload in data["events"]:
        t = datetime.datetime.fromisoformat(at.replace("Z", "+00:00"))
        if k == "down":
            down = t
        elif k == "up":
            if down is not None:
                intervals.append((down, t))
            down = None
        else:
            local[k].append((t, payload))
    scores = cloud["scores"]
    check(scores, "No scores")
    for k in cloud:
        actual = table([r for _, r in local[k]], "local " + k)
        check(
            cloud[k] == actual,
            f"{k}: Jetson / S3 mismatch, check log rotation and retry snapshot",
        )
    ts = sorted(scores)
    missing = [t for t in raw if ts[0] <= t <= ts[-1] and t not in scores]
    print(
        "features", len(cloud["features"]), "scores", len(scores), "gaps", len(missing)
    )
    check(not missing, "Missing inference results between first and last score")
    for t in ts:
        s = scores[t]
        rows = raw[t]["rows"]
        check(aggregate(rows)["x"] == cloud["features"][t]["x"], "features differ")
        blob = data["models"][s["release"]]
        check(
            hashlib.sha256(blob.encode()).hexdigest() == s["sha256"],
            "artifact mismatch",
        )
        artifact = json.loads(blob)
        model = artifact["model"]
        check(
            model["version"] == s["model"]
            and artifact["release"] == s["release"]
            and t > model["end"],
            "wrong model or overlapping data",
        )
        expected = {k: round(score(model, x), 7) for k, x in paired(rows).items()}
        check(expected == s["scores"], f"score mismatch at {t}")
    groups = []
    for v, group in itertools.groupby(ts, key=lambda t: scores[t]["release"]):
        rows = list(group)
        print(v, len(rows), scores[rows[0]]["sha256"][:8])
        groups.append(v)
    valid = False
    for start, end in intervals:
        parts = {k: [r for t, r in seq if start < t < end] for k, seq in local.items()}
        b = parts["scores"]
        if not b:
            continue
        print(
            "offline seconds",
            (end - start).total_seconds(),
            "features",
            len(parts["features"]),
            "scores",
            len(b),
        )
        print(
            "above 1.5",
            {k: sum(r["scores"][k] > 1.5 for r in b) for k in b[0]["scores"]},
        )
        valid |= all(r["release"] == "1.1.0" for r in b)
    check(groups == ["1.0.0", "1.1.0", "1.0.0"], "Expected update and rollback")
    check(valid, "Expected inference while disconnected on 1.1.0")
    print("OK: Jetson logs, S3, hashes and recalculated scores agree")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--example", action="store_true")
    args = parser.parse_args()
    verify(
        json.loads(gzip.decompress(Path("example.json.gz").read_bytes()))
        if args.example
        else load(Path(".run"))
    )
