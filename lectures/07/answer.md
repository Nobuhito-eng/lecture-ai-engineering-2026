# 第7回 解答

## 演習

- STEP 3 の plan の最後の行：`Plan: 36 to add, 0 to change, 0 to destroy.`
- STEP 3 の `aws_lambda_function.chat` のブロック：[lambda-plan-redacted.txt](lambda-plan-redacted.txt) に記録。共有ロールの ARN は匿名化した。
- STEP 4 の apply の最後の行：`Apply complete! Resources: 36 added, 0 changed, 0 destroyed.`
- STEP 4 の `cloudfront_distribution_id`：`E3O6ZCPIAXEMCY`。
- STEP 5 のログイン前の API の結果：HTTP 401。
- STEP 5 の Lambda ログ：モデル、Bedrock の応答、REPORT の3行を [baseline-log-redacted.txt](baseline-log-redacted.txt) に記録した。リクエスト ID は匿名化し、Bedrock 応答の JSON は実測の回答と使用量から再構成した。時刻は UTC のまま掲載。2026-12-01 00:33:32（JST）の応答は入力 25、出力 401、合計 426 トークン、終了理由 `end_turn`、Lambda 実行時間 4711.90 ms。リクエスト ID を含むログ原本は非公開の作業環境に保存した。
- 気づき・疑問：画面は公開されていても、認証なしの POST は拒否された。公開範囲を画面、API、保存先に分けて確かめる必要がある。

## 宿題

- どこまで進んだか：発展1（基礎・実装・発展1）。発展2は未実施。
- やったこと：チャットアプリをデプロイして認証と回答を確認し、回答の最大トークン数の変更前後を比較した。さらに接続先を Bedrock から Gemini に切り替え、会話と会話履歴を確認してから元の設定へ戻した。

### 基礎の記録

**動作**：Amazon Bedrock の `us.amazon.nova-lite-v1:0` を使用。新しい会話で「AIエージェントの役割と利用上の注意点を、初学者向けに3つずつ説明してください。」と質問し、回答が表示された。2026-12-01 00:33:32（JST）のログでは入力 25、出力 401、合計 426 トークン、Lambda の実行時間 4711.90 ms だった。

**公開範囲**：CloudFront が配信する画面はインターネットからアクセスできる。一方、チャットの POST は Cognito 認証が必要で、認証なしのリクエストは HTTP 401 となった。画面からの新規登録はなく、設定した利用者がログインする。画面ファイルの S3 は CloudFront 経由で利用する構成で、一般公開しない。Terraform の state は別の S3 バケットに保存する。

**構成**：CloudFront は画面配信、S3 は画面ファイルと state の保存、Cognito は利用者認証、API Gateway は認証付き API の入口、Lambda はリクエスト処理、Bedrock は回答生成、CloudWatch Logs は実行記録を担う。IAM は Lambda に必要な権限を付与する。配布設定には Bedrock 呼び出しの対象をワイルドカードとする権限と、講座用共有ロールの引き受け権限が含まれる。

**月額試算**：利用者 100 人 × 1 日 10 回 × 20 日 ＝ 月 20,000 回を仮定し、上記の 1 回分（入力 25、出力 401 トークン）が毎回同じとする。AWS 公式 Price List の us-east-1、Nova Lite 入力 1,000 トークン当たり 0.000060 米ドル、出力 1,000 トークン当たり 0.000240 米ドル（公開日 2026-11-29）を使用した。

```text
20,000 × (25 ÷ 1,000 × 0.000060 + 401 ÷ 1,000 × 0.000240)
= 月 1.9548 米ドル
```

これは無料利用枠を引く前の推論費用の概算であり、Lambda、API Gateway、CloudFront、S3、CloudWatch Logs 等は別料金。会話履歴や回答の長さによってトークン数は変わるため、実際の金額は異なる。参照：[AWS 公式 Price List（us-east-1）](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonBedrock/current/us-east-1/index.json)、[Amazon Bedrock 料金](https://aws.amazon.com/bedrock/pricing/)。


**気づき・疑問**：出力の長さは単価だけでなく回答の完結性にも影響する。ログの終了理由を合わせて見ると、応答が途中で切れたかを確かめられる。

### 実装の記録

- 変更したところと理由：`simplechat/lambda/index.py` の `maxTokens` を 512 から 128 に変更した。出力上限が回答内容とトークン数に与える影響を調べるため。
- plan の差分：[implementation-plan-redacted.txt](implementation-plan-redacted.txt) に記録。`Plan: 0 to add, 1 to change, 0 to destroy.`。変更リソースは `aws_lambda_function.chat` のみ。apply は `0 added, 1 changed, 0 destroyed`。変更箇所の再現用パッチは [implementation.patch](implementation.patch)。
- 変更の前後：同じ質問をそれぞれ新しい会話で送信した。

| 設定 | 入力 | 出力 | 終了理由 | Lambda 実行時間 | 回答の様子 |
|---|---:|---:|---|---:|---|
| 変更前 512 | 25 | 401 | `end_turn` | 4711.90 ms | 役割と注意点をそれぞれ3項目回答 |
| 変更後 128 | 25 | 128 | `max_tokens` | 2956.71 ms | 役割の1項目目の説明途中で終了 |
| 復元後 512 | 25 | 512 | `max_tokens` | 5152.59 ms | 注意点の3項目目の説明途中で終了 |

変更後の回答は上限に達した。復元後の測定でも上限に達しているため、512 なら常に完結するとはいえない。生成にはばらつきがあり、各条件 1 回の時間差から一般的な速度改善は判断できない。3 回の回答全文とトークン数は [measurements.json](measurements.json) に記録した。

- 戻し方と結果：`maxTokens` を 512 に戻し、plan で Lambda 1 件のみの更新を確認して apply（`0 added, 1 changed, 0 destroyed`）。再度の plan は `No changes.`、終了コード 0。復元後も画面から応答が返ることを確認した。

### 発展1 の記録

**接続先と変更点**：Bedrock の `us.amazon.nova-lite-v1:0` から Gemini API の `gemini-3.5-flash-lite` に一時的に切り替えた。Gemini の `generateContent` は、入力を `contents` と `parts` で受け、回答を `candidates`、使用量を `usageMetadata` で返す。画面の会話履歴の `assistant` は Gemini へ送るときに `model` に変換した。まず Codespace から Gemini へ直接、非機密の質問を送り HTTP 200 を確認した。

**キーと権限**：Codespaces のシークレットとして登録されていた API キーを AWS Secrets Manager の `simplechat/gemini-api-key` に保存した。Terraform にキーの値を渡さず、対象のシークレットに限定した `secretsmanager:GetSecretValue` 権限を Lambda に付けた。変更計画の JSON にキーの値が含まれないことを確認した。ログにもキーや質問本文は出さない設計とした。キーの保存・権限追加・検証は本人の承認後に行った。

**計画と適用**：事前に確認した計画は `Plan: 1 to add, 1 to change, 0 to destroy.` で、シークレット読み取り用 IAM ポリシーの追加と Lambda の更新だった。apply は `1 added, 1 changed, 0 destroyed`。再現用の変更は [advanced1.patch](advanced1.patch)、キーや ARN を除いた計画は [advanced1-plan-redacted.txt](advanced1-plan-redacted.txt) に記録した。

**画面からの実測**：2026-12-01 01:42:56（JST）、新しい会話で基礎・実装と同じ「AIエージェントの役割と利用上の注意点を、初学者向けに3つずつ説明してください。」と質問し、役割と注意点を各3点含む回答が返った。ログは入力 23、出力 565、合計 588 トークン、終了理由 `STOP`、Lambda 実行時間 5404.95 ms。続けて「先ほど挙げた2つ目の注意点を、一文で要約してください。」と送り、「機密情報や個人情報の入力は、情報漏洩や不正利用のリスクがあるため避けましょう。」との回答を確認した。続きの質問では入力 607、出力 22、合計 629 トークン、`STOP`、643.24 ms だった。使用量と終了理由のログは [advanced1-log-redacted.txt](advanced1-log-redacted.txt) に記録した。最初の直接接続テストと、この画面経由の測定は別の実行である。

**観測した失敗と修正**：仕様の違いを確かめるため、直接テストで `maxOutputTokens` に意図的に数値ではない文字列を指定すると、HTTP 400・`INVALID_ARGUMENT` となった。出力上限を数値の `1024` にした実装では HTTP 200 で動作した。なお、別の直接テストでは `role` に `assistant` を指定しても HTTP 200 だったため、これをエラーとは扱わない。最初のシークレット登録でも AWS CLI に標準入力経由で渡した JSON が `Invalid JSON` となった。アクセス権限を 0600 にした一時ファイルから読み込む方法で登録し、登録直後に一時ファイルを削除した。

**復元**：変更を戻す計画は `Plan: 0 to add, 1 to change, 1 to destroy.` で、Lambda を元に戻し、追加した読み取りポリシーを除去する内容だった。apply は `0 added, 1 changed, 1 destroyed`。復元後の plan は `No changes.`、終了コード 0。画面から回答が返ることと、ログのモデルが `us.amazon.nova-lite-v1:0` に戻ったことを確認した。Secrets Manager のシークレットは Terraform の管理外であり、この復元とは別に削除予約を行った。

### 発展2 の記録

未実施。

## 片付け

- 片付けの状況：宿題の記録・提出後、AWS を使わなくなった時点で行う予定。日時は未定で、本人が決める。
- `terraform destroy`：未実施。
- state 用バケットの削除：未実施。
- 発展1で保存した Secrets Manager のシークレット：7日間の復旧期間を設定し、2026年12月8日 02:22（日本時間）以降の削除を予約済み。削除予約中は利用できない。元の Gemini API キーと Codespaces のシークレットは削除していない。
- AWS のリソースは現在残っており、Codespace の停止だけでは削除されない。利用状況に応じた料金が発生しうる。
