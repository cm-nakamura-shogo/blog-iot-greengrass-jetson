"""Jetson上で動かすGreengrassコンポーネント。

edge.py collect <トピックの接頭辞>               センサー値を読み、特徴量を送信する
edge.py infer   <トピックの接頭辞> <model.joblib>  特徴量を受け取り、異常度を計算する
"""

import hashlib
import json
import re
import statistics as st
import subprocess
import sys
import time
from pathlib import Path

LOCAL_TOPIC = "local/features"


def read(line, rail):
    """tegrastatsの1行と電力モニターのファイルから、10項目の値を読み取る。"""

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
    """10点の値から特徴量を作る。"""
    fields = [k for k in rows[0] if k != "t"]
    means = {k: round(st.mean(r[k] for r in rows), 5) for k in fields}
    return {
        "mean": means,
        "x": [means[k] for k in ["cpu_c", "gpu_c", "iin_ma", "cpu_pct"]]
        + [max(r[k] for r in rows) for k in ["cpu_c", "iin_ma"]],
    }


def collect(publish_local, publish_cloud):
    """約100msごとにセンサー値を読み、10点たまるたびに特徴量を送信する。"""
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
        rows = []
        for line in proc.stdout:
            rows.append(read(line, rail))
            if len(rows) < 10:
                continue
            features = dict(
                ts=time.time_ns() // 1000,
                count=len(rows),
                span_ms=round((rows[-1]["t"] - rows[0]["t"]) / 1e6, 4),
                **aggregate(rows),
            )
            publish_local(features)
            publish_cloud("features", features)
            rows = []
    finally:
        proc.terminate()
        proc.wait()


def infer(model_path, subscribe_local, publish_cloud):
    """起動時にモデルを読み、特徴量を受け取るたびに異常度を送信する。"""
    import joblib

    digest = hashlib.sha256(Path(model_path).read_bytes()).hexdigest()
    model = joblib.load(model_path)
    pipeline = model["pipeline"]
    print("loaded", model["release"], digest, flush=True)

    def on_features(features):
        # score_samplesは正常なほど大きい値を返すので、符号を反転して異常度にする
        score = -pipeline.score_samples([features["x"]])[0]
        publish_cloud(
            "scores",
            dict(
                ts=features["ts"],
                release=model["release"],
                sha256=digest,
                score=round(float(score), 7),
            ),
        )

    subscribe_local(on_features)
    while True:
        time.sleep(30)


def main():
    from awsiot.greengrasscoreipc.clientv2 import GreengrassCoreIPCClientV2
    from awsiot.greengrasscoreipc.model import QOS, BinaryMessage, PublishMessage

    mode, prefix, *args = sys.argv[1:]
    ipc = GreengrassCoreIPCClientV2()

    def publish_cloud(kind, data):
        """AWS IoT CoreのMQTTトピックに送信する。"""
        payload = json.dumps(data, separators=(",", ":"))
        print(payload, flush=True)
        ipc.publish_to_iot_core(
            topic_name=f"{prefix}/{kind}",
            qos=QOS.AT_LEAST_ONCE,
            payload=payload.encode(),
        )

    def publish_local(data):
        """Jetson内のほかのコンポーネントに送信する。"""
        ipc.publish_to_topic(
            topic=LOCAL_TOPIC,
            publish_message=PublishMessage(
                binary_message=BinaryMessage(message=json.dumps(data).encode())
            ),
        )

    def subscribe_local(callback):
        """Jetson内のほかのコンポーネントから受信する。"""
        ipc.subscribe_to_topic(
            topic=LOCAL_TOPIC,
            on_stream_event=lambda e: callback(json.loads(e.binary_message.message)),
        )

    if mode == "collect":
        collect(publish_local, publish_cloud)
    else:
        infer(args[0], subscribe_local, publish_cloud)


if __name__ == "__main__":
    main()
