"""AWS Batchで実行する学習ジョブ。S3の特徴量からLOFを学習し、model.jsonを保存する。"""

import json
import os

import boto3
import numpy as np
from sklearn.neighbors import LocalOutlierFactor
from sklearn.preprocessing import StandardScaler

s3 = boto3.client("s3")
bucket = os.environ["BUCKET"]
version = os.environ["MODEL_VERSION"]


def read(key):
    return json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())


# 学習に使う特徴量を読み込む
X = np.array([read(key)["x"] for key in read("inputs/manifest.json")])

# 標準化してからLOFを学習する
scaler = StandardScaler()
Xs = scaler.fit_transform(X)
lof = LocalOutlierFactor(n_neighbors=15, novelty=True).fit(Xs)

# Jetsonでの異常度の計算に必要な値を書き出す
model = dict(
    release=version,
    size=len(X),
    k=lof.n_neighbors_,
    mean=scaler.mean_.tolist(),
    scale=scaler.scale_.tolist(),
    points=Xs.tolist(),
    radius=lof.kneighbors()[0][:, -1].tolist(),
    density=lof._lrd.tolist(),
)
key = f"models/{version}/model.json"
s3.put_object(Bucket=bucket, Key=key, Body=json.dumps(model).encode())
print("saved", key, "size", len(X))
