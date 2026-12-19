"""Jetson-only collection and paired evaluation. No PLC or external sensors."""

import hashlib
import json
import math
import re
import statistics as st
import subprocess
import sys
import time
from pathlib import Path


def compact(x):
    return json.dumps(x, separators=(",", ":"), allow_nan=False)


def read(line, rail):
    def num(pattern):
        return float(re.search(pattern, line)[1])

    cpus = re.findall(r"(\d+)%", re.search(r"CPU \[(.*?)\]", line)[1])
    return dict(
        t=time.monotonic_ns(),
        cpu_c=num(r" cpu@([\d.]+)C"),
        gpu_c=num(r" gpu@([\d.]+)C"),
        cpu_pct=round(st.mean(map(int, cpus)), 3),
        gpu_pct=num(r"GR3D_FREQ (\d+)%"),
        ram_mb=num(r"RAM (\d+)/"),
        vin_mv=int((rail / "in1_input").read_text()),
        iin_ma=int((rail / "curr1_input").read_text()),
        in_mw=num(r"VDD_IN (\d+)mW"),
        compute_mw=num(r"VDD_CPU_GPU_CV (\d+)mW"),
        soc_mw=num(r"VDD_SOC (\d+)mW"),
    )


def aggregate(rows):
    fields = [k for k in rows[0] if k != "t"]
    means = {k: round(st.mean(r[k] for r in rows), 5) for k in fields}
    cols = ["cpu_c", "gpu_c", "iin_ma", "cpu_pct"]
    return {
        "mean": means,
        "x": [means[k] for k in cols]
        + [max(r[k] for r in rows) for k in ["cpu_c", "iin_ma"]],
    }


def paired(rows):
    # Copies only. The temperature and current are separate sensor anomalies,
    # not a simulation of a consistent board-wide change in power or heat.
    temp = [dict(r, cpu_c=r["cpu_c"] + 2) for r in rows]
    spike = [r.copy() for r in rows]
    spike[5]["iin_ma"] += 500
    return {
        "measured": aggregate(rows)["x"],
        "cpu_plus_2C": aggregate(temp)["x"],
        "current_plus_500mA": aggregate(spike)["x"],
    }


def collect(root, local, cloud):
    rail = next(
        p.parent
        for p in Path("/sys/class/hwmon").glob("hwmon*/in1_label")
        if p.read_text().strip() == "VDD_IN"
    )
    proc = subprocess.Popen(
        ["stdbuf", "-oL", "tegrastats", "--interval", "100"],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        with (root / "samples.jsonl").open("a", buffering=1) as file:
            rows = []
            for line in proc.stdout:
                row = read(line, rail)
                rows.append(row)
                if len(rows) < 10:
                    continue
                ts = time.time_ns() // 1000
                file.write(compact(dict(ts=ts, rows=rows)) + "\n")
                data = dict(
                    ts=ts,
                    count=len(rows),
                    span_ms=round((rows[-1]["t"] - rows[0]["t"]) / 1e6, 4),
                    **aggregate(rows),
                )
                local(dict(ts=ts, cases=paired(rows)))
                cloud("features", data)
                rows = []
    finally:
        proc.terminate()
        proc.wait()


def score(model, x):
    q = [(a - m) / s for a, m, s in zip(x, model["mean"], model["scale"])]
    dist = sorted((math.dist(q, v), i) for i, v in enumerate(model["points"]))[
        : model["k"]
    ]
    radius = st.mean(max(d, model["radius"][i]) for d, i in dist)
    return st.mean(model["density"][i] for d, i in dist) * (radius + 1e-10)


def run():
    from awsiot.greengrasscoreipc.clientv2 import GreengrassCoreIPCClientV2
    from awsiot.greengrasscoreipc.model import QOS, BinaryMessage, PublishMessage

    mode, prefix, arg = sys.argv[1:]
    ipc = GreengrassCoreIPCClientV2()

    def cloud(kind, data):
        print(compact(data), flush=True)
        ipc.publish_to_iot_core(
            topic_name=prefix + "/" + kind,
            qos=QOS.AT_LEAST_ONCE,
            payload=compact(data).encode(),
        )

    def publish(data):
        ipc.publish_to_topic(
            topic="local/features",
            publish_message=PublishMessage(
                binary_message=BinaryMessage(message=compact(data).encode())
            ),
        )

    if mode == "collect":
        collect(Path(arg), publish, cloud)
    else:
        blob = Path(arg).read_bytes()
        digest = hashlib.sha256(blob).hexdigest()
        artifact = json.loads(blob)
        model = artifact["model"]
        version = artifact["release"]
        print("activated", version, model["version"], digest, flush=True)

        def callback(event):
            r = json.loads(event.binary_message.message)
            assert r["ts"] > model["end"]
            start = time.perf_counter_ns()
            values = {k: round(score(model, x), 7) for k, x in r["cases"].items()}
            cloud(
                "scores",
                dict(
                    ts=r["ts"],
                    release=version,
                    model=model["version"],
                    sha256=digest,
                    scores=values,
                    usec=(time.perf_counter_ns() - start) // 1000,
                ),
            )

        sub = ipc.subscribe_to_topic(topic="local/features", on_stream_event=callback)
        print("loaded", version, flush=True)
        while True:
            time.sleep(30)


if __name__ == "__main__":
    run()
