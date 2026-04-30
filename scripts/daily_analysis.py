#!/usr/bin/env python3
"""
Daily analysis script: fetches data from Slack, Notion, and Fellow,
generates a summary via Claude, and posts it to a Slack channel.
"""

import os
import sys
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

import anthropic
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from notion_client import Client as NotionClient
import requests
import yaml

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(__name__)

JST = timezone(timedelta(hours=9))


def load_config(path: str = "config.yaml") -> dict:
    with open(path) as f:
        return yaml.safe_load(f)


# ---------------------------------------------------------------------------
# Slack
# ---------------------------------------------------------------------------

def fetch_slack_messages(client: WebClient, channels: list[str], since_hours: int = 24) -> list[dict]:
    oldest = str((datetime.now(JST) - timedelta(hours=since_hours)).timestamp())
    messages = []

    for channel_id in channels:
        try:
            result = client.conversations_history(channel=channel_id, oldest=oldest, limit=200)
            for msg in result.get("messages", []):
                if msg.get("type") != "message" or msg.get("subtype"):
                    continue
                # Resolve username
                user_id = msg.get("user", "unknown")
                try:
                    info = client.users_info(user=user_id)
                    display_name = info["user"]["profile"].get("display_name") or info["user"]["real_name"]
                except Exception:
                    display_name = user_id

                ts = datetime.fromtimestamp(float(msg["ts"]), tz=JST)
                messages.append({
                    "channel": channel_id,
                    "user": display_name,
                    "text": msg.get("text", ""),
                    "ts": ts.strftime("%Y-%m-%d %H:%M"),
                })
        except SlackApiError as e:
            log.warning("Slack error for channel %s: %s", channel_id, e.response["error"])

    return messages


def fetch_slack_channel_names(client: WebClient, channel_ids: list[str]) -> dict[str, str]:
    names = {}
    for cid in channel_ids:
        try:
            info = client.conversations_info(channel=cid)
            names[cid] = "#" + info["channel"]["name"]
        except Exception:
            names[cid] = cid
    return names


# ---------------------------------------------------------------------------
# Notion
# ---------------------------------------------------------------------------

def fetch_notion_updates(client: NotionClient, database_ids: list[str], since_hours: int = 24) -> list[dict]:
    since = (datetime.now(timezone.utc) - timedelta(hours=since_hours)).isoformat()
    pages = []

    for db_id in database_ids:
        try:
            results = client.databases.query(
                database_id=db_id,
                filter={
                    "timestamp": "last_edited_time",
                    "last_edited_time": {"after": since},
                },
                sorts=[{"timestamp": "last_edited_time", "direction": "descending"}],
                page_size=50,
            )
            for page in results.get("results", []):
                title = _extract_notion_title(page)
                edited = page.get("last_edited_time", "")
                url = page.get("url", "")
                pages.append({"title": title, "last_edited": edited, "url": url, "db": db_id})
        except Exception as e:
            log.warning("Notion error for db %s: %s", db_id, e)

    return pages


def _extract_notion_title(page: dict) -> str:
    props = page.get("properties", {})
    for prop in props.values():
        if prop.get("type") == "title":
            titles = prop.get("title", [])
            return "".join(t.get("plain_text", "") for t in titles)
    return "(無題)"


def fetch_notion_recent_pages(client: NotionClient, since_hours: int = 24) -> list[dict]:
    since = (datetime.now(timezone.utc) - timedelta(hours=since_hours)).isoformat()
    try:
        results = client.search(
            filter={"value": "page", "property": "object"},
            sort={"direction": "descending", "timestamp": "last_edited_time"},
            page_size=30,
        )
        pages = []
        for page in results.get("results", []):
            edited = page.get("last_edited_time", "")
            if edited < since:
                continue
            title = _extract_notion_title(page)
            url = page.get("url", "")
            pages.append({"title": title, "last_edited": edited, "url": url})
        return pages
    except Exception as e:
        log.warning("Notion search error: %s", e)
        return []


# ---------------------------------------------------------------------------
# Fellow
# ---------------------------------------------------------------------------

FELLOW_API_BASE = "https://api.fellow.app/v2"


def fetch_fellow_meetings(api_key: str, since_hours: int = 24) -> list[dict]:
    since = (datetime.now(timezone.utc) - timedelta(hours=since_hours)).isoformat()
    headers = {"Authorization": f"Bearer {api_key}"}
    meetings = []

    try:
        resp = requests.get(
            f"{FELLOW_API_BASE}/meetings",
            headers=headers,
            params={"updated_since": since, "per_page": 50},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        for m in data.get("meetings", data if isinstance(data, list) else []):
            meeting_id = m.get("id")
            title = m.get("title", "(無題)")
            start_time = m.get("start_time") or m.get("date", "")

            # Fetch notes/action items for each meeting
            notes = ""
            action_items = []
            try:
                notes_resp = requests.get(
                    f"{FELLOW_API_BASE}/meetings/{meeting_id}/notes",
                    headers=headers,
                    timeout=15,
                )
                if notes_resp.ok:
                    notes_data = notes_resp.json()
                    notes = notes_data.get("content", "") or str(notes_data)
            except Exception:
                pass

            try:
                ai_resp = requests.get(
                    f"{FELLOW_API_BASE}/meetings/{meeting_id}/action_items",
                    headers=headers,
                    timeout=15,
                )
                if ai_resp.ok:
                    action_items = [
                        a.get("title", a.get("content", ""))
                        for a in (ai_resp.json().get("action_items", []) or [])
                    ]
            except Exception:
                pass

            meetings.append({
                "id": meeting_id,
                "title": title,
                "start_time": start_time,
                "notes": notes[:1000] if notes else "",
                "action_items": action_items,
            })
    except Exception as e:
        log.warning("Fellow API error: %s", e)

    return meetings


# ---------------------------------------------------------------------------
# Claude analysis
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """あなたは社内情報アナリストです。
Slack・Notion・Fellowから収集した情報をもとに、以下の観点で日次サマリを作成してください：

1. **今日の重要トピック** — 注目すべき議論・決定事項・発表
2. **進行中のプロジェクト** — 動きのあったプロジェクトと状況
3. **アクションアイテム** — 誰が何をすべきか
4. **共有・確認が必要な情報** — 見落とし注意な情報
5. **明日以降の予定・フォローアップ**

Slackはチャンネルごとにまとめ、Notionは更新されたページを列挙し、Fellowは会議ごとの要点を記載してください。
絵文字を適度に使い、読みやすいSlack投稿フォーマット（`*太字*`、`_斜体_`、箇条書き `-`）で出力してください。
"""


def build_analysis_prompt(
    slack_messages: list[dict],
    channel_names: dict[str, str],
    notion_pages: list[dict],
    fellow_meetings: list[dict],
    date_str: str,
) -> str:
    parts = [f"# {date_str} 社内情報サマリ生成リクエスト\n"]

    # Slack
    parts.append("## Slack メッセージ（過去24時間）")
    if slack_messages:
        by_channel: dict[str, list] = {}
        for m in slack_messages:
            ch = channel_names.get(m["channel"], m["channel"])
            by_channel.setdefault(ch, []).append(m)
        for ch, msgs in by_channel.items():
            parts.append(f"\n### {ch}")
            for m in msgs[-30:]:  # limit per channel
                parts.append(f"[{m['ts']}] {m['user']}: {m['text'][:300]}")
    else:
        parts.append("（メッセージなし）")

    # Notion
    parts.append("\n## Notion 更新ページ（過去24時間）")
    if notion_pages:
        for p in notion_pages:
            parts.append(f"- {p['title']}  {p['last_edited']}  {p.get('url', '')}")
    else:
        parts.append("（更新なし）")

    # Fellow
    parts.append("\n## Fellow 会議メモ（過去24時間）")
    if fellow_meetings:
        for m in fellow_meetings:
            parts.append(f"\n### {m['title']} ({m['start_time']})")
            if m["notes"]:
                parts.append(f"メモ: {m['notes']}")
            if m["action_items"]:
                parts.append("アクションアイテム:")
                for ai in m["action_items"]:
                    parts.append(f"  - {ai}")
    else:
        parts.append("（会議なし）")

    return "\n".join(parts)


def generate_summary(anthropic_client: anthropic.Anthropic, prompt: str, model: str) -> str:
    message = anthropic_client.messages.create(
        model=model,
        max_tokens=4096,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": prompt}],
    )
    return message.content[0].text


# ---------------------------------------------------------------------------
# Post to Slack
# ---------------------------------------------------------------------------

def resolve_dm_channel(client: WebClient, display_name: str) -> str:
    """Look up a user by display name / real name and open a DM channel."""
    try:
        result = client.users_list()
        members = result.get("members", [])
        target_lower = display_name.lower().replace(" ", "")
        for member in members:
            profile = member.get("profile", {})
            candidates = [
                profile.get("display_name", ""),
                profile.get("real_name", ""),
                profile.get("display_name_normalized", ""),
                profile.get("real_name_normalized", ""),
            ]
            for c in candidates:
                if c.lower().replace(" ", "") == target_lower:
                    dm = client.conversations_open(users=member["id"])
                    return dm["channel"]["id"]
    except SlackApiError as e:
        log.error("Failed to resolve DM for %s: %s", display_name, e.response["error"])
    raise ValueError(f"Slack user not found: {display_name!r}")


def post_summary(client: WebClient, channel: str, date_str: str, summary: str) -> None:
    header = f":bar_chart: *{date_str} 日次サマリ*\n"
    full_text = header + summary

    # Split if > 3000 chars (Slack block limit)
    chunks = [full_text[i:i+3000] for i in range(0, len(full_text), 3000)]

    ts = None
    for i, chunk in enumerate(chunks):
        if i == 0:
            result = client.chat_postMessage(channel=channel, text=chunk, mrkdwn=True)
            ts = result["ts"]
        else:
            client.chat_postMessage(channel=channel, text=chunk, thread_ts=ts, mrkdwn=True)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--since-hours", type=int, default=0, help="Override since_hours from config")
    parser.add_argument("--config", default=None, help="Path to config.yaml")
    args = parser.parse_args()

    config_path = args.config or os.environ.get("CONFIG_PATH", "config.yaml")
    cfg = load_config(config_path)

    slack_token = os.environ["SLACK_BOT_TOKEN"]
    notion_token = os.environ.get("NOTION_TOKEN", "")
    fellow_token = os.environ.get("FELLOW_API_KEY", "")
    anthropic_key = os.environ["ANTHROPIC_API_KEY"]

    slack_client = WebClient(token=slack_token)
    notion_client = NotionClient(auth=notion_token) if notion_token else None
    anthropic_client = anthropic.Anthropic(api_key=anthropic_key)

    model = cfg.get("claude_model", "claude-sonnet-4-6")
    slack_cfg = cfg["slack"]
    watch_channels: list[str] = slack_cfg.get("watch_channels", [])

    # Resolve posting destination: DM takes priority over channel
    dm_target: Optional[str] = slack_cfg.get("post_dm_to")
    if dm_target:
        log.info("Resolving DM channel for user: %s", dm_target)
        post_channel = resolve_dm_channel(slack_client, dm_target)
        log.info("  -> DM channel: %s", post_channel)
    else:
        post_channel = slack_cfg["post_channel"]
    notion_db_ids: list[str] = cfg.get("notion", {}).get("database_ids", [])
    since_hours: int = args.since_hours if args.since_hours > 0 else cfg.get("since_hours", 24)

    now_jst = datetime.now(JST)
    date_str = now_jst.strftime("%Y年%m月%d日")

    log.info("Fetching Slack messages from %d channels...", len(watch_channels))
    messages = fetch_slack_messages(slack_client, watch_channels, since_hours)
    channel_names = fetch_slack_channel_names(slack_client, watch_channels)
    log.info("  -> %d messages", len(messages))

    notion_pages: list[dict] = []
    if notion_client:
        log.info("Fetching Notion updates...")
        if notion_db_ids:
            notion_pages = fetch_notion_updates(notion_client, notion_db_ids, since_hours)
        else:
            notion_pages = fetch_notion_recent_pages(notion_client, since_hours)
        log.info("  -> %d pages", len(notion_pages))

    fellow_meetings: list[dict] = []
    if fellow_token:
        log.info("Fetching Fellow meetings...")
        fellow_meetings = fetch_fellow_meetings(fellow_token, since_hours)
        log.info("  -> %d meetings", len(fellow_meetings))

    log.info("Generating summary with Claude (%s)...", model)
    prompt = build_analysis_prompt(messages, channel_names, notion_pages, fellow_meetings, date_str)
    summary = generate_summary(anthropic_client, prompt, model)

    log.info("Posting summary to Slack channel %s...", post_channel)
    post_summary(slack_client, post_channel, date_str, summary)
    log.info("Done.")


if __name__ == "__main__":
    main()
