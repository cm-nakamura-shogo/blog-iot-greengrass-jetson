"""Batch trains exclusively on real, pre-evaluation Jetson measurements."""

import json
import os

import boto3
import numpy as np
from sklearn.neighbors import LocalOutlierFactor
from sklearn.preprocessing import StandardScaler

s3 = boto3.client("s3")
bucket = os.environ["BUCKET"]


def read(key):
    return json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())


windows = {}
for key in read("inputs/manifest.json"):
    record = read(key)
    assert record["count"] == 10 and "cases" not in record
    windows[record["ts"]] = record["x"]
assert len(windows) >= 60
data = np.array([windows[t] for t in sorted(windows)])
features = [
    "mean_cpu_c",
    "mean_gpu_c",
    "mean_iin_ma",
    "mean_cpu_pct",
    "max_cpu_c",
    "max_iin_ma",
]
models = []
for version, p in [("means", 4), ("means_max", 6)]:
    scale = StandardScaler()
    X = scale.fit_transform(data[:, :p])
    lof = LocalOutlierFactor(n_neighbors=15, novelty=True, algorithm="brute").fit(X)
    model = dict(
        version=version,
        features=features[:p],
        k=lof.n_neighbors_,
        mean=scale.mean_.tolist(),
        scale=scale.scale_.tolist(),
        threshold=-lof.offset_,
        points=X.tolist(),
        radius=lof.kneighbors()[0][:, -1].tolist(),
        density=lof._lrd.tolist(),
        start=min(windows),
        end=max(windows),
        size=len(windows),
    )
    models.append(model)
    print(version, len(windows), model["threshold"])
s3.put_object(
    Bucket=bucket, Key="models/trained.json", Body=json.dumps(models).encode()
)
