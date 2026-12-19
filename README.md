# Jetsonで動かす異常検知モデルをAWS IoT Greengrass V2で更新する

Jetson内で温度や入力電流を読み取って特徴量を作り、AWS Batchで学習したLOFモデルを使って推論します。Greengrassのデプロイでモデルを 1.0.0 → 1.1.0 → 1.0.0 と切り替えます。

## 保存データから再計算する

リポジトリのルートで次を実行してください。Python 3.10以降の標準ライブラリだけを使います。AWSへの接続は不要です。
```bash
python3 verify.py --example
```

[verify.py](verify.py) は [example.json.gz](example.json.gz) 内のJetsonの計測値、ログから抽出したイベント、モデル、S3の記録を照合します。更新前28回、更新後114回、切り戻し後30回の計172回で、うち67回はAWSとの通信が切れていました。センサー値は実測、温度と電流の異常例はコピーに値を加えたものです。

## 実機で試す場合の前提

以下は実験をAWS CLIで追試できるように組み直した手順です。実機検証時の記録は上記の同梱データで確認できます。公開版のCLI手順全体を実機で再実行したものではありません。

- Mac（端末A）でBash、AWS CLI v2、jq 1.7、Python 3.10以降、SSHを使用。リポジトリのルートで作業します。
- 端末BはSSHでJetson Orin Nano Superに接続したBashです。一般ユーザー、sudo、インターネット接続、時刻同期が必要です。専用の検証機を用意し、既存の gg-demo ディレクトリには上書きしないでください。
- 東京リージョンの検証アカウントを使います。デフォルトVPCとインターネットに出られるデフォルトサブネット、CloudFormation、IAM、IoT、Greengrass、S3、Batch、EC2、CloudWatch Logsの操作権限が必要です。AWSの料金が発生します。手順を終えたらリソースを削除してください。
- 各端末を開いたまま操作します。失敗した場合は次の手順に進まず、作成済みのリソースを確認してください。.run 内の証明書やログは公開しないでください。

## 1. Macで準備

プロファイル名とSSHの接続先を置き換えます。検証を始めるときに一度だけ、`jetson-gg-sample-` の末尾にランダムな12桁の16進数を付けます。スタックとIoTのモノにはその名前を使い、S3バケットには末尾に `-artifacts` を付けた名前を指定します。

```bash
export AWS_PROFILE=my-profile
export AWS_REGION=ap-northeast-1
export AWS_DEFAULT_REGION=$AWS_REGION
export AWS_DEFAULT_OUTPUT=json
export AWS_PAGER=""
JETSON=user@jetson.local
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
echo "$ACCOUNT"
umask 077
mkdir .run
PROJECT_NAME="jetson-gg-sample-$(openssl rand -hex 6)"
BUCKET="${PROJECT_NAME}-artifacts"
printf '%s\n' "$PROJECT_NAME" > .run/name
echo "$PROJECT_NAME $BUCKET"
```

```bash
VPC=$(aws ec2 describe-vpcs --filters Name=is-default,Values=true \
  --query 'Vpcs[0].VpcId' --output text)
SUBNETS=$(aws ec2 describe-subnets \
  --filters "Name=vpc-id,Values=$VPC" Name=default-for-az,Values=true \
  --query 'join(`,`, Subnets[].SubnetId)' --output text)
echo "$VPC $SUBNETS"
```

VPCとサブネットが表示されたら [infra.json](infra.json) をデプロイします。S3、IoTルール、IAMロール、Batch実行環境、ロググループが作成されます。

```bash
aws cloudformation deploy --stack-name "$PROJECT_NAME" --template-file infra.json \
  --parameter-overrides "VpcId=$VPC" "Subnets=$SUBNETS" "BucketName=$BUCKET" \
  --capabilities CAPABILITY_IAM
aws cloudformation describe-stacks --stack-name "$PROJECT_NAME" \
  --query 'Stacks[0].Outputs' --output json |
  jq 'map({key:.OutputKey,value:.OutputValue}) | from_entries' > .run/outputs.json
cat .run/outputs.json
ROLE=$(jq -er .Role .run/outputs.json)
```

## 2. Jetsonで準備

別のターミナルからJetsonにSSH接続し、以下をJetsonのシェルで実行します。VDD_INとtegrastatsの出力形式は [edge.py](edge.py) の read 関数を参照してください。

```bash
uname -m
date -u
python3 --version
sudo apt-get update
sudo apt-get install -y openjdk-17-jre-headless python3-venv curl unzip openssl
java -version
timeout 2s tegrastats --interval 100 | head -n 1
grep -lx VDD_IN /sys/class/hwmon/hwmon*/in1_label
```

```bash
umask 077
mkdir -m 700 "$HOME/gg-demo"
cd "$HOME/gg-demo"
python3 -m venv .venv
.venv/bin/python -m pip install awsiotsdk==1.31.2
curl -fsSL https://www.amazontrust.com/repository/AmazonRootCA1.pem -o ca.pem
curl -fsSL https://d2s8p88vqu9w66.cloudfront.net/releases/greengrass-nucleus-latest.zip -o nucleus.zip
unzip -q nucleus.zip -d installer
java -jar installer/lib/Greengrass.jar --version
```

```bash
openssl genrsa -out device.key 2048
openssl req -new -key device.key -out device.csr -subj /CN=gg-demo
openssl req -in device.csr -noout -subject
```

## 3. Macでモノ、証明書、ポリシー、初期設定を作成

[policy.json](policy.json) のプレースホルダーをアカウントとモノの名前に置き換えます。

```bash
ROOT=$(ssh "$JETSON" 'printf "%s/gg-demo" "$HOME"')
scp "$JETSON:$ROOT/device.csr" .run/
aws iot create-thing --thing-name "$PROJECT_NAME" > .run/thing.json
THING_ARN=$(jq -er .thingArn .run/thing.json)
aws iot create-role-alias --role-alias "$PROJECT_NAME" --role-arn "$ROLE" \
  --credential-duration-seconds 900
```

```bash
aws iot create-certificate-from-csr \
  --certificate-signing-request file://.run/device.csr --set-as-active \
  --output json > .run/cert.json
CERT_ARN=$(jq -er .certificateArn .run/cert.json)
jq -er .certificatePem .run/cert.json > .run/device.pem
sed -e "s/__PROJECT_NAME__/$PROJECT_NAME/g" -e "s/__ACCOUNT__/$ACCOUNT/g" policy.json |
  jq -c . > .run/policy.json
aws iot create-policy --policy-name "$PROJECT_NAME" --policy-document file://.run/policy.json
aws iot attach-policy --policy-name "$PROJECT_NAME" --target "$CERT_ARN"
aws iot attach-thing-principal --thing-name "$PROJECT_NAME" --principal "$CERT_ARN"
```

```bash
DATA=$(aws iot describe-endpoint --endpoint-type iot:Data-ATS \
  --query endpointAddress --output text)
CRED=$(aws iot describe-endpoint --endpoint-type iot:CredentialProvider \
  --query endpointAddress --output text)
cat > .run/config.yaml <<EOF
system:
  rootpath: "$ROOT/gg"
  thingName: "$PROJECT_NAME"
  privateKeyPath: "$ROOT/device.key"
  certificateFilePath: "$ROOT/device.pem"
  rootCaPath: "$ROOT/ca.pem"
services:
  aws.greengrass.Nucleus:
    componentType: NUCLEUS
    configuration:
      awsRegion: ap-northeast-1
      iotRoleAlias: "$PROJECT_NAME"
      iotDataEndpoint: "$DATA"
      iotCredEndpoint: "$CRED"
      greengrassDataPlanePort: 443
      mqtt:
        port: 443
      telemetry:
        enabled: false
EOF
scp .run/device.pem .run/config.yaml "$JETSON:$ROOT/"
```

## 4. JetsonでNucleusを起動


```bash
cd "$HOME/gg-demo"
nohup java "-Droot=$PWD/gg" -Dlog.store=FILE \
  -jar "$PWD/installer/lib/Greengrass.jar" \
  --init-config "$PWD/config.yaml" --provision false \
  --setup-system-service false --start true > boot.log 2>&1 < /dev/null &
echo $! > nucleus.pid
sleep 4
tail -n 10 boot.log
```

## 5. MacからCollectorを配布

HEALTHYを確認します。レシピにモノ名、バケット名、Jetsonの作業パスを埋め込みます。

```bash
aws greengrassv2 get-core-device --core-device-thing-name "$PROJECT_NAME" \
  --query '[status,coreVersion,architecture]' --output table
```

```bash
for f in recipes/*.json; do
  sed -e "s/__PROJECT_NAME__/$PROJECT_NAME/g" -e "s/__BUCKET__/$BUCKET/g" -e "s|__ROOT__|$ROOT|g" "$f" > ".run/$(basename "$f")"
done
cat .run/Collector-1.0.1.json
```

```bash
aws s3 cp edge.py "s3://$BUCKET/code/Collector/1.0.1/edge.py"
aws greengrassv2 create-component-version \
  --inline-recipe fileb://.run/Collector-1.0.1.json \
  --output json > .run/registered-Collector.json
aws greengrassv2 describe-component \
  --arn "$(jq -er .arn .run/registered-Collector.json)" --query status
```

DEPLOYABLEになるまで describe-component を再実行します。デプロイ後はIDが一致する行の完了とCollectorのRUNNINGを確認してください。

```bash
jq -n --arg name "example.$PROJECT_NAME.Collector" \
  '{($name):{componentVersion:"1.0.1"}}' > .run/collector-only.json
aws greengrassv2 create-deployment --target-arn "$THING_ARN" \
  --components file://.run/collector-only.json \
  --deployment-policies '{"failureHandlingPolicy":"ROLLBACK"}' \
  --output json > .run/deploy-collector.json
cat .run/deploy-collector.json
```

```bash
aws greengrassv2 list-effective-deployments --core-device-thing-name "$PROJECT_NAME" \
  --query 'effectiveDeployments[].[deploymentId,coreDeviceExecutionStatus]' --output table
aws greengrassv2 list-installed-components --core-device-thing-name "$PROJECT_NAME" \
  --query 'installedComponents[].[componentName,componentVersion,lifecycleState]' --output table
```

```bash
aws s3 sync "s3://$BUCKET/events/features/" .run/features/ --only-show-errors
jq -s 'unique_by(.ts) | length, .[0]' .run/features/*.json
```

## 6. Macから学習ジョブを投入

異なる計測時刻が66件以上になるまで直前のsyncとjqを繰り返します。[train.py](train.py) はBatchで実行します。ジョブ投入は1度だけです。

```bash
python3 - <<'PY'
import json
from pathlib import Path
by_time = {}
for f in Path(".run/features").glob("*.json"):
    row = json.loads(f.read_text())
    if row["count"] == 10 and "cases" not in row:
        by_time[row["ts"]] = "events/features/" + f.name
if len(by_time) < 66:
    raise SystemExit("Run aws s3 sync again")
keys = [by_time[t] for t in sorted(by_time)[:66]]
Path(".run/manifest.json").write_text(json.dumps(keys))
PY
aws s3 cp .run/manifest.json "s3://$BUCKET/inputs/manifest.json"
aws s3 cp train.py "s3://$BUCKET/inputs/train.py"
aws batch submit-job --job-name "$PROJECT_NAME" \
  --job-queue "$(jq -er .Queue .run/outputs.json)" \
  --job-definition "$(jq -er .Job .run/outputs.json)" \
  --output json > .run/job.json
```

```bash
aws batch describe-jobs --jobs "$(jq -er .jobId .run/job.json)" \
  --query 'jobs[0].[status,statusReason,container.logStreamName]' --output table
```

SUCCEEDEDを確認したら、学習結果を2つのバージョンに分けます。

```bash
aws s3 cp "s3://$BUCKET/models/trained.json" .run/trained.json
python3 - <<'PY'
import json
from pathlib import Path
models = {m["version"]: m for m in json.loads(Path(".run/trained.json").read_text())}
for v, key in [("1.0.0", "means"), ("1.1.0", "means_max")]:
    artifact = {"release": v, "model": models[key]}
    Path(f".run/{v}.json").write_text(json.dumps(artifact, separators=(",", ":")))
PY
for v in 1.0.0 1.1.0; do
  shasum -a 256 ".run/$v.json"
  aws s3 cp ".run/$v.json" "s3://$BUCKET/models/$v/model.json" || break
done
```

```bash
aws s3 cp edge.py "s3://$BUCKET/code/Inference/1.0.1/edge.py"
for c in Model-1.0.0 Model-1.1.0 Inference-1.0.1; do
  aws greengrassv2 create-component-version --inline-recipe "fileb://.run/$c.json" \
    --output json > ".run/registered-$c.json" || break
done
```

```bash
for f in .run/registered-*.json; do
  aws greengrassv2 describe-component --arn "$(jq -er .arn "$f")" \
    --query '[componentName,componentVersion,status.componentState]' --output text
done
```

## 7. Macから推論を開始

4件ともDEPLOYABLEになったらデプロイし、先ほどと同じコマンドで状態を確認します。

```bash
jq -n --arg p "example.$PROJECT_NAME." '{
  ($p+"Collector"): {componentVersion:"1.0.1"},
  ($p+"Inference"): {componentVersion:"1.0.1"},
  ($p+"Model"):     {componentVersion:"1.0.0"}
}' > .run/v1.json
aws greengrassv2 create-deployment --target-arn "$THING_ARN" \
  --components file://.run/v1.json --deployment-policies '{"failureHandlingPolicy":"ROLLBACK"}' \
  --output json > .run/deploy-v1.json
cat .run/deploy-v1.json
```

```bash
aws greengrassv2 list-effective-deployments --core-device-thing-name "$PROJECT_NAME" \
  --query 'effectiveDeployments[].[deploymentId,coreDeviceExecutionStatus]' --output table
aws greengrassv2 list-installed-components --core-device-thing-name "$PROJECT_NAME" \
  --query 'installedComponents[].[componentName,componentVersion,lifecycleState]' --output table
```

```bash
aws s3 sync "s3://$BUCKET/events/scores/" .run/scores/ --only-show-errors
jq -s 'max_by(.ts)' .run/scores/*.json
```

## 8. Macからモデルを更新

1.0.0の推論結果が届いてから実行します。

```bash
jq --arg key "example.$PROJECT_NAME.Model" '.[$key].componentVersion="1.1.0"' \
  .run/v1.json > .run/v2.json
aws greengrassv2 create-deployment --target-arn "$THING_ARN" \
  --components file://.run/v2.json --deployment-policies '{"failureHandlingPolicy":"ROLLBACK"}' \
  --output json > .run/deploy-v2.json
cat .run/deploy-v2.json
```

```bash
aws greengrassv2 list-effective-deployments --core-device-thing-name "$PROJECT_NAME" \
  --query 'effectiveDeployments[].[deploymentId,coreDeviceExecutionStatus]' --output table
aws greengrassv2 list-installed-components --core-device-thing-name "$PROJECT_NAME" \
  --query 'installedComponents[].[componentName,componentVersion,lifecycleState]' --output table
```

```bash
aws s3 sync "s3://$BUCKET/events/scores/" .run/scores/ --only-show-errors
jq -s 'max_by(.ts)' .run/scores/*.json
```

## 9. 通信断と再接続

1.1.0で推論している間、検証機だけを一時的にオフラインにします。例えば手元のJetsonを有線LANだけに接続し、ケーブルを外します。Macの接続は維持します。Macから次を実行し、件数の変化を確認します。

```bash
aws s3 ls "s3://$BUCKET/events/" --recursive --summarize | tail -n 2
```

Jetsonが切断を検知しても推論を続けている時間を確保します。約70秒を目安に接続を戻し、S3の件数が再び増えたことを確認してください。再接続後、JetsonにSSHで入り直してログを確認します。

```bash
tail -n 6 "$HOME"/gg-demo/gg/logs/*Inference.log
```

## 10. Macからモデルを切り戻す

初回と同じコンポーネント指定を再度デプロイします。最新の推論結果が1.0.0に戻るまで待ちます。

```bash
aws greengrassv2 create-deployment --target-arn "$THING_ARN" \
  --components file://.run/v1.json --deployment-policies '{"failureHandlingPolicy":"ROLLBACK"}' \
  --output json > .run/deploy-back.json
cat .run/deploy-back.json
```

```bash
aws greengrassv2 list-effective-deployments --core-device-thing-name "$PROJECT_NAME" \
  --query 'effectiveDeployments[].[deploymentId,coreDeviceExecutionStatus]' --output table
aws greengrassv2 list-installed-components --core-device-thing-name "$PROJECT_NAME" \
  --query 'installedComponents[].[componentName,componentVersion,lifecycleState]' --output table
```

```bash
aws s3 sync "s3://$BUCKET/events/scores/" .run/scores/ --only-show-errors
jq -s 'sort_by(.ts) | to_entries[] |
  [.key+1, .value.release, .value.sha256[0:8]] | @tsv' -r .run/scores/*.json
```

## 11. Jetsonで停止し、ログをまとめる


```bash
cd "$HOME/gg-demo"
pid=$(cat nucleus.pid)
if grep -Fxq -- "-Droot=$PWD/gg" < <(tr '\0' '\n' < "/proc/$pid/cmdline"); then
  kill -TERM "$pid"
  while kill -0 "$pid" 2>/dev/null; do sleep 1; done
fi
grep -hE 'Connection interrupted|Connection resumed|Inference: stdout\. \{|Collector: stdout\. \{' \
  gg/logs/*.log > device.log
```

## 12. Macで結果を照合

データ反映待ちの場合は再度取得してください。短時間の実験を想定しています。ログローテーションや重複でも検査は失敗します。

```bash
scp "$JETSON:$ROOT/samples.jsonl" "$JETSON:$ROOT/device.log" .run/
for k in features scores; do
  aws s3 sync "s3://$BUCKET/events/$k/" ".run/$k/" --only-show-errors
  jq -c . ".run/$k/"*.json > ".run/$k.jsonl"
done
python3 verify.py
```

## 13. MacからAWSリソースを削除

検証名とバケット名、ジョブの終了を確認します。検証バケットの中身もすべて削除します。途中で失敗した場合は作成済みのリソースだけを対象にしてください。

```bash
echo "$PROJECT_NAME $BUCKET"
aws batch describe-jobs --jobs "$(jq -er .jobId .run/job.json)" --query 'jobs[0].status'
aws cloudformation describe-stacks --stack-name "$PROJECT_NAME" --query 'Stacks[0].Outputs'
```

IoT証明書を無効化してデプロイとコンポーネントを削除します。各コマンドのエラーを確認し、競合があれば状態が変わってから該当の操作をやり直してください。

```bash
CERT_ID=$(jq -er .certificateId .run/cert.json)
aws iot update-certificate --certificate-id "$CERT_ID" --new-status INACTIVE
aws iot detach-policy --policy-name "$PROJECT_NAME" --target "$CERT_ARN"
aws iot detach-thing-principal --thing-name "$PROJECT_NAME" --principal "$CERT_ARN"
for f in .run/deploy-*.json; do
  id=$(jq -er .deploymentId "$f") || break
  state=$(aws greengrassv2 get-deployment --deployment-id "$id" \
    --query deploymentStatus --output text) || break
  case "$state" in
    ACTIVE|COMPLETED) aws greengrassv2 cancel-deployment --deployment-id "$id" || break ;;
  esac
  aws greengrassv2 delete-deployment --deployment-id "$id" || break
done
aws greengrassv2 delete-core-device --core-device-thing-name "$PROJECT_NAME"
for f in .run/registered-*.json; do
  aws greengrassv2 delete-component --arn "$(jq -er .arn "$f")" || break
done
aws iot delete-thing --thing-name "$PROJECT_NAME"
aws iot delete-policy --policy-name "$PROJECT_NAME"
aws iot delete-role-alias --role-alias "$PROJECT_NAME"
aws iot delete-certificate --certificate-id "$CERT_ID"
```

```bash
if [[ "$PROJECT_NAME" =~ ^jetson-gg-sample-[0-9a-f]{12}$ && "$PROJECT_NAME" = "$(cat .run/name)" ]] &&
   [[ "$BUCKET" = "${PROJECT_NAME}-artifacts" ]] &&
   [[ "$(aws cloudformation describe-stack-resource --stack-name "$PROJECT_NAME" \
     --logical-resource-id Data --query StackResourceDetail.PhysicalResourceId --output text)" = "$BUCKET" ]]; then
  aws s3 rm "s3://$BUCKET/" --recursive --only-show-errors &&
  aws cloudformation delete-stack --stack-name "$PROJECT_NAME" &&
  aws cloudformation wait stack-delete-complete --stack-name "$PROJECT_NAME" &&
  echo "Deleted $PROJECT_NAME"
fi
```

## 14. Jetsonの検証専用ディレクトリを削除

必要なファイルを退避してから実行します。Macの .run も確認後に削除してください。

```bash
cd "$HOME"
if [ -f gg-demo/nucleus.pid ] && ! kill -0 "$(cat gg-demo/nucleus.pid)" 2>/dev/null; then
  rm -rf -- "$HOME/gg-demo"
fi
```
