# AWS IoT Greengrass V2でJetsonに異常検知モデルを配布するサンプル

Jetson Orin Nano Superの内蔵センサーの値をGreengrassのコンポーネントで集め、AWS Batchで学習した異常検知モデル（LOF）をJetsonに配布して推論するサンプルです。

手順はブログ記事を参照してください。

## ファイル

| ファイル | 内容 |
| --- | --- |
| `infra.yaml` | S3バケット、IoTルール、IAMロール、AWS Batchの環境を作成するCloudFormationテンプレート |
| `policy.json` | Jetsonのデバイス証明書に関連付けるIoTポリシーのテンプレート |
| `recipes/` | Collector、Inference、Modelの各コンポーネントのレシピのテンプレート |
| `edge.py` | CollectorとInferenceのプログラム。起動引数（`collect`、`infer`）で動作を切り替える |
| `train.py` | AWS Batchで実行する学習コード |
| `pyproject.toml`、`uv.lock` | Jetsonでの推論とAWS Batchでの学習で共有する依存ライブラリの定義 |

テンプレート内の`__PROJECT_NAME__`、`__ACCOUNT__`、`__BUCKET__`は、手順の中で環境に合わせて置き換えます。

## コンポーネント

| コンポーネント | 役割 |
| --- | --- |
| Collector | 約100msごとにセンサー値を読み、10点ごとに特徴量を作って、AWS IoT CoreとInferenceに送信する |
| Inference | 起動時にモデルを読み、特徴量を受け取るたびに異常度を計算してAWS IoT Coreに送信する |
| Model | 学習済みモデル（`model.joblib`）をJetsonに配置する |
