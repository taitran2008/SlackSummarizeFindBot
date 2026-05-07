"""Backfill Slack history into the local Chroma index.

Usage:
    python ingest.py                 # last 90 days, all channels the bot is in
    python ingest.py --days 30
    python ingest.py --channel C0123 # single channel only
    python ingest.py --stats         # print index size and exit

Only channels the bot is a member of are indexed (invite the bot first
with `/invite @SummaryBot`).
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from typing import Any

from dotenv import load_dotenv
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

import rag_store

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("ingest")


# ---------- Slack helpers ----------------------------------------------------


def _list_bot_channels(client: WebClient) -> list[dict]:
    """Channels the bot user is a member of (public + private)."""
    auth = client.auth_test()
    bot_user_id = auth["user_id"]
    channels: list[dict] = []
    cursor: str | None = None
    while True:
        kwargs: dict[str, Any] = {
            "user": bot_user_id,
            "types": "public_channel,private_channel",
            "limit": 200,
            "exclude_archived": True,
        }
        if cursor:
            kwargs["cursor"] = cursor
        res = client.users_conversations(**kwargs)
        channels.extend(res.get("channels", []))
        cursor = (res.get("response_metadata") or {}).get("next_cursor") or ""
        if not cursor:
            break
    return channels


def _channel_history(client: WebClient, channel_id: str, days: int) -> list[dict]:
    oldest = time.time() - days * 86400
    out: list[dict] = []
    cursor: str | None = None
    while True:
        kwargs: dict[str, Any] = {
            "channel": channel_id,
            "oldest": f"{oldest:.6f}",
            "limit": 200,
        }
        if cursor:
            kwargs["cursor"] = cursor
        try:
            res = client.conversations_history(**kwargs)
        except SlackApiError as exc:
            if exc.response.get("error") == "ratelimited":
                wait = int(exc.response.headers.get("Retry-After", "5"))
                log.warning("rate-limited, sleeping %ds", wait)
                time.sleep(wait)
                continue
            raise
        out.extend(res.get("messages", []))
        if not res.get("has_more"):
            break
        cursor = (res.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            break
    return out


def _resolve_user_lookup(client: WebClient, messages: list[dict]) -> dict[str, str]:
    ids = {m.get("user") for m in messages if m.get("user")}
    lookup: dict[str, str] = {}
    for uid in ids:
        if not uid:
            continue
        try:
            info = client.users_info(user=uid)["user"]
            profile = info.get("profile", {})
            lookup[uid] = (
                profile.get("display_name")
                or profile.get("real_name")
                or info.get("name")
                or uid
            )
        except SlackApiError as exc:
            log.warning("users_info(%s) failed: %s", uid, exc.response.get("error"))
            lookup[uid] = uid
    return lookup


# ---------- main flow --------------------------------------------------------


def ingest_channel(client: WebClient, channel: dict, days: int) -> int:
    cid = channel["id"]
    cname = channel.get("name") or cid
    log.info("[%s] pulling last %d days...", cname, days)
    messages = _channel_history(client, cid, days)
    if not messages:
        log.info("[%s] no messages found", cname)
        return 0
    lookup = _resolve_user_lookup(client, messages)
    n = rag_store.upsert_messages(
        messages,
        channel_id=cid,
        channel_name=cname,
        user_lookup=lookup,
    )
    log.info("[%s] indexed %d messages", cname, n)
    return n


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Backfill Slack history into Chroma")
    parser.add_argument("--days", type=int, default=90, help="how far back to pull (default 90)")
    parser.add_argument("--channel", help="only index this channel ID")
    parser.add_argument("--stats", action="store_true", help="print index stats and exit")
    args = parser.parse_args(argv)

    if args.stats:
        print(rag_store.stats())
        return 0

    token = os.environ.get("SLACK_BOT_TOKEN")
    if not token:
        print("ERROR: SLACK_BOT_TOKEN is not set", file=sys.stderr)
        return 1

    client = WebClient(token=token)

    if args.channel:
        try:
            info = client.conversations_info(channel=args.channel)["channel"]
        except SlackApiError as exc:
            print(f"ERROR: {exc.response.get('error')}", file=sys.stderr)
            return 1
        channels = [{"id": info["id"], "name": info.get("name") or info["id"]}]
    else:
        channels = _list_bot_channels(client)
        if not channels:
            print(
                "No channels found — invite the bot to channels first:\n"
                "  /invite @SummaryBot",
                file=sys.stderr,
            )
            return 1

    total = 0
    for ch in channels:
        try:
            total += ingest_channel(client, ch, args.days)
        except Exception:
            log.exception("[%s] ingest failed", ch.get("name") or ch.get("id"))

    log.info("Done. Indexed %d messages across %d channel(s).", total, len(channels))
    log.info("Stats: %s", rag_store.stats())
    return 0


if __name__ == "__main__":
    sys.exit(main())
