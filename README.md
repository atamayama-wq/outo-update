# 日次サマリ自動化

毎日 **19:00（日本時間）** に Slack・Notion・Fellow を分析し、Claude がサマリを生成して **AsahiTamayama さんの Slack DM** に自動投稿します。

```
Slack / Notion / Fellow
        ↓ データ収集（過去24時間）
      Claude
        ↓ サマリ生成
  Slack DM（AsahiTamayama）
```

---

## セットアップ手順

### ステップ1: リポジトリを GitHub にプッシュ

このリポジトリをあなたの GitHub アカウントに fork またはクローンして push してください。

### ステップ2: GitHub Secrets を登録する

GitHub の **Settings → Secrets and variables → Actions → New repository secret** から以下の4つを登録します。

| Secret 名 | 内容 | 取得方法 |
|---|---|---|
| `SLACK_BOT_TOKEN` | `xoxb-` で始まるトークン | 下記「Slack の準備」参照 |
| `ANTHROPIC_API_KEY` | Anthropic APIキー | [console.anthropic.com](https://console.anthropic.com) |
| `NOTION_TOKEN` | Notion インテグレーショントークン | 下記「Notion の準備」参照 |
| `FELLOW_API_KEY` | Fellow APIキー | Fellow の設定画面 → API |

### ステップ3: config.yaml のチャンネルIDを設定する

`config.yaml` を開いて `watch_channels` を実際のチャンネルIDに書き換えます。

```yaml
watch_channels:
  - "C01234ABCDE"   # #general のチャンネルID
  - "C05678FGHIJ"   # #engineering のチャンネルID
```

**チャンネルIDの調べ方:**
Slack でチャンネル名を右クリック →「チャンネルの詳細を表示」→ 画面を一番下までスクロール → `C` で始まる英数字がIDです。

### ステップ4: GitHub Actions を有効化する

リポジトリの **Actions タブ** を開いて「I understand my workflows, go ahead and enable them」をクリックします。

これで毎日19時に自動実行されます！

---

## 手動で今すぐ実行したい場合

GitHub の **Actions タブ → Daily Company Analysis → Run workflow** から手動実行できます。

---

## Slack の準備

1. [api.slack.com/apps](https://api.slack.com/apps) にアクセス
2. **Create New App → From scratch** でアプリを作成
3. **OAuth & Permissions → Scopes** に以下を追加:
   - `channels:history` — メッセージ読み取り
   - `channels:read` — チャンネル情報取得
   - `users:read` — ユーザー名取得
   - `chat:write` — メッセージ投稿
   - `im:write` — DM送信
4. **Install to Workspace** → **Bot User OAuth Token** をコピーして GitHub Secret に登録
5. 監視したいチャンネルにボットを招待: `/invite @ボット名`

---

## Notion の準備

1. [notion.so/my-integrations](https://www.notion.so/my-integrations) にアクセス
2. **New integration** を作成
3. **Internal Integration Secret** をコピーして GitHub Secret に登録
4. Notion で監視したいページを開き、右上 **…** → **Connect to** → 作成したインテグレーションを選択

---

## ファイル構成

```
.
├── config.yaml                    # 設定ファイル（チャンネルIDなどをここに書く）
├── requirements.txt               # Python ライブラリ一覧
├── scripts/
│   └── daily_analysis.py          # メインスクリプト
└── .github/workflows/
    └── daily-analysis.yml         # 自動実行スケジュール設定
```

---

## サマリの内容

毎日のサマリには以下が含まれます：

1. **今日のハイライト** — 重要な決定・発表・議論
2. **進行中のプロジェクト** — 動きがあったもの
3. **アクションアイテム** — 誰が何をするか
4. **Notion更新ページ** — 確認が必要なドキュメント
5. **会議まとめ (Fellow)** — 会議の要点
