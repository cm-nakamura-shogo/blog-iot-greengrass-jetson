"""AWS Batchで実行する学習ジョブ。S3の特徴量からLOFを学習し、model.joblibを保存する。"""

import json
import os

import boto3
import joblib
import numpy as np
from sklearn.neighbors import LocalOutlierFactor
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

s3 = boto3.client("s3")
bucket = os.environ["BUCKET"]
version = os.environ["MODEL_VERSION"]


def read(key):
    return json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())


# 学習に使う特徴量を読み込む
X = np.array([read(key)["x"] for key in read("inputs/manifest.json")])

# 標準化とLOFをまとめて学習する
pipeline = make_pipeline(
    StandardScaler(),
    LocalOutlierFactor(n_neighbors=15, novelty=True),
).fit(X)

# モデルのバージョンと一緒に保存し、S3にアップロードする
joblib.dump(dict(release=version, pipeline=pipeline), "/tmp/model.joblib")
key = f"models/{version}/model.joblib"
s3.upload_file("/tmp/model.joblib", bucket, key)
print("saved", key, "size", len(X))
