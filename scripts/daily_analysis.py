#!/usr/bin/env python3
"""
毎日19時に Slack・Notion・Fellow を分析して、AsahiTamayama のDMにサマリを投稿するスクリプト。
GitHub Actions から自動実行されます（手動実行も可能）。
"""

import os
import logging
from datetime import datetime, timedelta, timezone

import anthropic
import requests
import yaml
from notion_client import Client as NotionClient
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

# ログ設定（実行状況をターミナルに表示）
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger(__name__)

# 日本時間
JST = timezone(timedelta(hours=9))

# ===========================================================================
# 設定読み込み
# ===========================================================================

def load_config():
    path = os.environ.get("CONFIG_PATH", "config.yaml")
    with open(path) as f:
        return yaml.safe_load(f)

# ===========================================================================
# Slack：メッセージ取得
# ===========================================================================

def get_slack_messages(slack, channel_ids, hours=24):
    """指定チャンネルの過去 N 時間のメッセージを取得する"""
    oldest = str((datetime.now(JST) - timedelta(hours=hours)).timestamp())
    all_messages = []

    for channel_id in channel_ids:
        try:
            resp = slack.conversations_history(channel=channel_id, oldest=oldest, limit=100)
            channel_name = "#" + slack.conversations_info(channel=channel_id)["channel"]["name"]
        except SlackApiError as e:
            log.warning("Slackチャンネル %s の取得失敗: %s", channel_id, e.response["error"])
            continue

        for msg in resp.get("messages", []):
            # 通常のメッセージのみ（ボットや通知を除く）
            if msg.get("type") != "message" or msg.get("subtype"):
                continue

            # ユーザー名を取得
            try:
                user_info = slack.users_info(user=msg.get("user", ""))
                user_name = user_info["user"]["profile"].get("display_name") or user_info["user"]["real_name"]
            except Exception:
                user_name = msg.get("user", "不明")

            time_str = datetime.fromtimestamp(float(msg["ts"]), tz=JST).strftime("%H:%M")
            all_messages.append(f"[{channel_name} {time_str}] {user_name}: {msg.get('text', '')[:200]}")

    return all_messages


def find_dm_channel(slack, display_name):
    """表示名からユーザーを探してDMチャンネルIDを返す"""
    members = slack.users_list().get("members", [])
    name_lower = display_name.lower().replace(" ", "")

    for member in members:
        profile = member.get("profile", {})
        for candidate in [profile.get("display_name", ""), profile.get("real_name", "")]:
            if candidate.lower().replace(" ", "") == name_lower:
                dm = slack.conversations_open(users=member["id"])
                return dm["channel"]["id"]

    raise ValueError(f"Slackユーザーが見つかりません: {display_name!r}")

# ===========================================================================
# Notion：更新ページ取得
# ===========================================================================

def get_notion_pages(notion, hours=24):
    """過去 N 時間に更新されたページを取得する"""
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()

    try:
        results = notion.search(
            filter={"value": "page", "property": "object"},
            sort={"direction": "descending", "timestamp": "last_edited_time"},
            page_size=20,
        )
    except Exception as e:
        log.warning("Notion取得失敗: %s", e)
        return []

    pages = []
    for page in results.get("results", []):
        if page.get("last_edited_time", "") < since:
            continue
        # タイトルを取得
        title = "(無題)"
        for prop in page.get("properties", {}).values():
            if prop.get("type") == "title":
                texts = prop.get("title", [])
                title = "".join(t.get("plain_text", "") for t in texts)
                break
        pages.append(f"- {title}  （{page.get('last_edited_time', '')[:10]}）  {page.get('url', '')}")

    return pages

# ===========================================================================
# Fellow：会議メモ取得
# ===========================================================================

def get_fellow_meetings(api_key, hours=24):
    """過去 N 時間の会議メモを取得する"""
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    headers = {"Authorization": f"Bearer {api_key}"}

    try:
        resp = requests.get(
            "https://api.fellow.app/v2/meetings",
            headers=headers,
            params={"updated_since": since, "per_page": 30},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        meetings_raw = data.get("meetings", data) if isinstance(data, dict) else data
    except Exception as e:
        log.warning("Fellow取得失敗: %s", e)
        return []

    meetings = []
    for m in meetings_raw:
        title = m.get("title", "(無題)")
        start = (m.get("start_time") or m.get("date", ""))[:16]

        # アクションアイテムを取得
        action_items = []
        try:
            ai_resp = requests.get(
                f"https://api.fellow.app/v2/meetings/{m.get('id')}/action_items",
                headers=headers,
                timeout=15,
            )
            if ai_resp.ok:
                for item in ai_resp.json().get("action_items", []):
                    action_items.append("  ・" + item.get("title", item.get("content", "")))
        except Exception:
            pass

        text = f"【{title}】{start}"
        if action_items:
            text += "\n" + "\n".join(action_items)
        meetings.append(text)

    return meetings

# ===========================================================================
# Claude：サマリ生成
# ===========================================================================

SYSTEM_PROMPT = """あなたは社内情報アナリストです。
Slack・Notion・Fellowから収集した情報をもとに、読みやすい日次サマリをSlack投稿形式で作成してください。

構成：
1. *今日のハイライト* — 重要な決定・発表・議論
2. *進行中のプロジェクト* — 動きがあったもの
3. *アクションアイテム* — 誰が何をするか
4. *Notion更新ページ* — 確認が必要なドキュメント
5. *会議まとめ (Fellow)* — 会議の要点

Slackの書式（*太字* / _斜体_ / 箇条書き -）と絵文字を使って見やすく仕上げてください。"""


def generate_summary(api_key, model, slack_msgs, notion_pages, fellow_meetings, date_str):
    """Claude にデータを渡してサマリを生成する"""
    client = anthropic.Anthropic(api_key=api_key)

    content = f"# {date_str} 社内情報サマリ\n\n"
    content += "## Slack メッセージ（過去24時間）\n"
    content += "\n".join(slack_msgs) if slack_msgs else "（メッセージなし）"
    content += "\n\n## Notion 更新ページ\n"
    content += "\n".join(notion_pages) if notion_pages else "（更新なし）"
    content += "\n\n## Fellow 会議メモ\n"
    content += "\n".join(fellow_meetings) if fellow_meetings else "（会議なし）"

    resp = client.messages.create(
        model=model,
        max_tokens=4096,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": content}],
    )
    return resp.content[0].text

# ===========================================================================
# Slack：サマリ投稿
# ===========================================================================

def post_to_slack(slack, channel_id, date_str, summary):
    """サマリをSlackに投稿する（3000文字超は続きをスレッドに投稿）"""
    header = f":bar_chart: *{date_str} 日次サマリ*\n\n"
    full_text = header + summary

    chunks = [full_text[i:i+3000] for i in range(0, len(full_text), 3000)]
    thread_ts = None

    for i, chunk in enumerate(chunks):
        if i == 0:
            result = slack.chat_postMessage(channel=channel_id, text=chunk, mrkdwn=True)
            thread_ts = result["ts"]
        else:
            slack.chat_postMessage(channel=channel_id, text=chunk, thread_ts=thread_ts, mrkdwn=True)

# ===========================================================================
# メイン処理
# ===========================================================================

def main():
    cfg = load_config()

    # 環境変数からAPIキーを読み込む（GitHub Secrets に設定したもの）
    slack_token   = os.environ["SLACK_BOT_TOKEN"]
    anthropic_key = os.environ["ANTHROPIC_API_KEY"]
    notion_token  = os.environ.get("NOTION_TOKEN", "")
    fellow_key    = os.environ.get("FELLOW_API_KEY", "")

    slack = WebClient(token=slack_token)

    date_str  = datetime.now(JST).strftime("%Y年%m月%d日")
    hours     = cfg.get("since_hours", 24)
    model     = cfg.get("claude_model", "claude-sonnet-4-6")
    channels  = cfg["slack"].get("watch_channels", [])
    dm_target = cfg["slack"].get("post_dm_to", "")

    # --- データ取得 ---
    log.info("Slack メッセージを取得中...")
    slack_msgs = get_slack_messages(slack, channels, hours)
    log.info("  → %d 件", len(slack_msgs))

    notion_pages = []
    if notion_token:
        log.info("Notion ページを取得中...")
        notion = NotionClient(auth=notion_token)
        notion_pages = get_notion_pages(notion, hours)
        log.info("  → %d 件", len(notion_pages))

    fellow_meetings = []
    if fellow_key:
        log.info("Fellow 会議メモを取得中...")
        fellow_meetings = get_fellow_meetings(fellow_key, hours)
        log.info("  → %d 件", len(fellow_meetings))

    # --- Claude でサマリ生成 ---
    log.info("Claude でサマリを生成中...")
    summary = generate_summary(anthropic_key, model, slack_msgs, notion_pages, fellow_meetings, date_str)

    # --- DM で送信 ---
    log.info("%s さんのDMにサマリを投稿中...", dm_target)
    channel_id = find_dm_channel(slack, dm_target)
    post_to_slack(slack, channel_id, date_str, summary)
    log.info("完了！")


if __name__ == "__main__":
    main()
