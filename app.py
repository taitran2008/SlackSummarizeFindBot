"""Slack bot: time-window summaries + RAG-powered search and topic summaries.

Triggers:
  • /summarize              → last 24 days in this channel (default)
  • /summarize 7            → last 7 days  (max 90)
  • /summarize <topic>      → semantic-search threads matching <topic>, then summarize
  • /find <query>           → top semantic matches across indexed channels, with permalinks
  • @SummaryBot [DAYS]      → same as /summarize; in a thread it summarizes the thread
  • DM the bot              → chat-style: "summarize #channel 7", "find auth", "help"

The bot DMs the summary back to whoever asked, so summaries stay private.
Live message events keep the Chroma index in sync as people post.

Run locally with Socket Mode:
    python app.py
"""
from __future__ import annotations

import logging
import os
import re
import time
from typing import Any

from dotenv import load_dotenv
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk.errors import SlackApiError

import rag_store
from summarizer import summarize_messages, summarize_transcript

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("slackbot")

DEFAULT_DAYS = int(os.getenv("DEFAULT_DAYS", "24"))
MAX_DAYS = 90
# Hard ceiling on messages we'll pull per request — protects against runaway
# pagination on very busy channels and keeps prompts within the model's
# context budget.
MAX_MESSAGES = 5000

# RAG retrieval knobs
FIND_K = int(os.getenv("FIND_K", "8"))            # /find result count
TOPIC_K = int(os.getenv("TOPIC_K", "30"))         # initial seed hits for topic-summarize

# Lazily initialize the Slack app so this module can be imported (e.g. for
# tests) without requiring real credentials or network access.
_app: App | None = None


def _get_app() -> App:
    global _app
    if _app is None:
        _app = App(token=os.environ["SLACK_BOT_TOKEN"])
        _register_handlers(_app)
    return _app


# ---------- helpers ----------------------------------------------------------

_user_name_cache: dict[str, str] = {}


def _display_name(client, user_id: str) -> str:
    """Resolve a Slack user ID to a display name, with caching."""
    if not user_id:
        return "unknown"
    if user_id in _user_name_cache:
        return _user_name_cache[user_id]
    try:
        info = client.users_info(user=user_id)["user"]
        profile = info.get("profile", {})
        name = (
            profile.get("display_name")
            or profile.get("real_name")
            or info.get("name")
            or user_id
        )
    except Exception as exc:  # pragma: no cover - network
        log.warning("users_info failed for %s: %s", user_id, exc)
        name = user_id
    _user_name_cache[user_id] = name
    return name


def _build_user_lookup(client, messages: list[dict]) -> dict[str, str]:
    ids = {m.get("user") for m in messages if m.get("user")}
    return {uid: _display_name(client, uid) for uid in ids if uid}


_channel_name_cache: dict[str, str] = {}


def _channel_name(client, channel_id: str) -> str:
    if channel_id in _channel_name_cache:
        return _channel_name_cache[channel_id]
    try:
        info = client.conversations_info(channel=channel_id)["channel"]
        name = info.get("name") or channel_id
    except Exception:
        name = channel_id
    _channel_name_cache[channel_id] = name
    return name


_permalink_cache: dict[tuple[str, str], str] = {}


def _permalink(client, channel_id: str, ts: str) -> str:
    key = (channel_id, ts)
    if key in _permalink_cache:
        return _permalink_cache[key]
    try:
        link = client.chat_getPermalink(channel=channel_id, message_ts=ts)["permalink"]
    except Exception:
        link = ""
    _permalink_cache[key] = link
    return link


def _friendly_slack_error(exc: Exception, *, channel_id: str | None = None) -> str:
    """Dịch lỗi SlackApiError thành thông điệp dễ hiểu cho người dùng."""
    if not isinstance(exc, SlackApiError):
        return f":warning: Đã xảy ra lỗi: {exc}"
    code = (exc.response or {}).get("error", "unknown_error")
    where = f"<#{channel_id}>" if channel_id else "kênh này"
    if code == "channel_not_found":
        return (
            f":lock: Mình không thể truy cập {where}. Có thể đây là kênh "
            "riêng tư mà mình chưa được mời vào, hoặc kênh không tồn tại "
            "trong workspace này.\n\n"
            "*Cách khắc phục:* vào kênh đó và chạy `/invite @SummaryBot`. "
            "Với kênh riêng tư, bạn phải làm việc này từ bên trong kênh — "
            "mình không thể được thêm từ bên ngoài."
        )
    if code == "not_in_channel":
        return (
            f":no_entry_sign: Mình chưa là thành viên của {where}. "
            "Hãy chạy `/invite @SummaryBot` trong kênh đó rồi thử lại."
        )
    if code in {"missing_scope", "not_allowed_token_type"}:
        return (
            ":key: Token của mình thiếu quyền cần thiết cho thao tác này. "
            "Hãy cài lại app tại <https://api.slack.com/apps> → SummaryBot "
            "→ Install App → *Reinstall to ForesightIQ*, sau đó cập nhật "
            "`SLACK_BOT_TOKEN` trong `.env` và deploy lại."
        )
    if code == "ratelimited":
        retry = (exc.response or {}).headers.get("Retry-After", "vài")
        return (
            f":hourglass: Slack đã giới hạn tần suất gọi. "
            f"Hãy thử lại sau khoảng {retry} giây."
        )
    return f":warning: Lỗi Slack API `{code}`."


def _user_channel_ids(client, user_id: str) -> set[str]:
    """Channels the requester is a member of — used to filter RAG hits.

    This keeps `/find` honest about Slack permissions: even if a private
    channel is in the index, a user who isn't in that channel won't see
    its messages in their results.
    """
    seen: set[str] = set()
    cursor: str | None = None
    while True:
        kwargs: dict[str, Any] = {
            "user": user_id,
            "types": "public_channel,private_channel",
            "limit": 200,
            "exclude_archived": True,
        }
        if cursor:
            kwargs["cursor"] = cursor
        try:
            res = client.users_conversations(**kwargs)
        except Exception:
            break
        for ch in res.get("channels", []):
            if ch.get("id"):
                seen.add(ch["id"])
        cursor = (res.get("response_metadata") or {}).get("next_cursor") or ""
        if not cursor:
            break
    return seen


def _parse_days(text: str | None) -> int:
    """Pull the first integer (days) out of free-form text. Default 24, max 90."""
    if not text:
        return DEFAULT_DAYS
    match = re.search(r"\d+", text)
    if not match:
        return DEFAULT_DAYS
    n = int(match.group(0))
    return max(1, min(n, MAX_DAYS))


def _fetch_history_since(client, channel: str, days: int) -> list[dict]:
    """Fetch every message in `channel` from the last `days` days.

    Paginates `conversations.history` with the `oldest` parameter and stops
    early at MAX_MESSAGES so a very busy channel doesn't blow up the prompt.
    """
    oldest = time.time() - days * 86400
    collected: list[dict] = []
    cursor: str | None = None
    while True:
        kwargs: dict[str, Any] = {
            "channel": channel,
            "oldest": f"{oldest:.6f}",
            "limit": 200,
        }
        if cursor:
            kwargs["cursor"] = cursor
        res = client.conversations_history(**kwargs)
        collected.extend(res.get("messages", []))
        if len(collected) >= MAX_MESSAGES:
            collected = collected[:MAX_MESSAGES]
            break
        if not res.get("has_more"):
            break
        cursor = (res.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            break
    # Slack returns newest-first; reverse for chronological order.
    return list(reversed(collected))


def _fetch_thread(client, channel: str, thread_ts: str) -> list[dict]:
    res = client.conversations_replies(channel=channel, ts=thread_ts, limit=1000)
    return res.get("messages", [])


def _dm_user(client, user_id: str, text: str) -> None:
    """Open (or reuse) a DM with the user and send the text."""
    im = client.conversations_open(users=user_id)
    channel_id = im["channel"]["id"]
    # Slack messages are capped at ~40k chars; chunk to be safe.
    for chunk in _chunk_text(text, 3500):
        client.chat_postMessage(channel=channel_id, text=chunk)


def _chunk_text(text: str, size: int) -> list[str]:
    if len(text) <= size:
        return [text]
    chunks, buf = [], []
    length = 0
    for line in text.splitlines(keepends=True):
        if length + len(line) > size and buf:
            chunks.append("".join(buf))
            buf, length = [], 0
        buf.append(line)
        length += len(line)
    if buf:
        chunks.append("".join(buf))
    return chunks


def _summarize_and_dm(
    client,
    *,
    requester: str,
    channel: str,
    messages: list[dict],
    header: str,
) -> None:
    if not messages:
        _dm_user(client, requester, f"{header}\n\n_Không tìm thấy tin nhắn nào để tóm tắt._")
        return

    user_lookup = _build_user_lookup(client, messages)
    summary = summarize_messages(messages, user_lookup=user_lookup)
    _dm_user(client, requester, f"{header}\n\n{summary}")


# ---------- /summarize slash command ----------------------------------------


def _is_topic_query(text: str) -> bool:
    """Treat purely numeric input as a day count; anything else is a topic."""
    return bool(text) and not text.strip().isdigit()


def handle_summarize_command(ack, body, client, logger):
    ack()  # acknowledge within 3 seconds
    user_id = body["user_id"]
    channel_id = body["channel_id"]
    text = (body.get("text") or "").strip()

    try:
        if _is_topic_query(text):
            _topic_summarize_and_dm(
                client,
                requester=user_id,
                topic=text,
            )
            return

        days = _parse_days(text)
        messages = _fetch_history_since(client, channel_id, days)
        header = (
            f":memo: *Tóm tắt <#{channel_id}> trong {days} ngày qua* "
            f"({len(messages)} tin nhắn)"
        )
        _summarize_and_dm(
            client,
            requester=user_id,
            channel=channel_id,
            messages=messages,
            header=header,
        )
    except Exception as exc:
        logger.exception("slash command failed")
        try:
            _dm_user(client, user_id, _friendly_slack_error(exc, channel_id=channel_id))
        except Exception:
            pass


# ---------- topic-mode summarize (RAG) --------------------------------------


def _expand_thread(client, channel_id: str, thread_ts: str) -> list[dict]:
    try:
        return _fetch_thread(client, channel_id, thread_ts)
    except Exception:
        return []


def _topic_summarize_and_dm(client, *, requester: str, topic: str) -> None:
    allowed = _user_channel_ids(client, requester)
    hits = rag_store.search(topic, k=TOPIC_K, channel_ids=allowed or None)
    if not hits:
        _dm_user(
            client,
            requester,
            f":memo: *Tóm tắt theo chủ đề — \"{topic}\"*\n\n"
            "_Không có kết quả phù hợp trong chỉ mục. Hãy thử `/summarize 30` "
            "để tóm tắt theo khoảng thời gian, hoặc chạy `python ingest.py` "
            "để nạp lại lịch sử._",
        )
        return

    # Group hits by thread, summarize a deduplicated transcript built from
    # the threads themselves so the model sees the full conversation, not
    # just the matching message.
    seen: set[tuple[str, str]] = set()
    transcripts: list[str] = []
    references: list[str] = []
    for hit in hits:
        ref = rag_store.expand_hit_to_thread(hit)
        if not ref:
            continue
        key = (ref["channel_id"], ref["thread_ts"])
        if key in seen:
            continue
        seen.add(key)

        thread_messages = _expand_thread(client, ref["channel_id"], ref["thread_ts"])
        if not thread_messages:
            # If conversations.replies didn't return anything (rare), fall
            # back to just the matched chunk text.
            thread_messages = [{"user": "", "text": hit.get("document", "")}]

        lookup = _build_user_lookup(client, thread_messages)
        # Build a tiny transcript labelled with the channel name.
        cname = _channel_name(client, ref["channel_id"])
        lines = [f"[#{cname}]"]
        for m in thread_messages:
            text = (m.get("text") or "").strip()
            if not text:
                continue
            author = lookup.get(m.get("user", ""), m.get("user", "unknown"))
            lines.append(f"{author}: {text}")
        transcripts.append("\n".join(lines))

        link = _permalink(client, ref["channel_id"], ref["thread_ts"])
        references.append(f"• <#{ref['channel_id']}> — {link}" if link else f"• <#{ref['channel_id']}>")

    full_transcript = "\n\n---\n\n".join(transcripts)
    summary = summarize_transcript(full_transcript)
    refs_block = "\n".join(references[:10])

    body = (
        f":mag: *Tóm tắt theo chủ đề — \"{topic}\"*\n"
        f"_Tìm thấy {len(seen)} luồng phù hợp trong chỉ mục._\n\n"
        f"{summary}\n\n*Nguồn*\n{refs_block}"
    )
    _dm_user(client, requester, body)


# ---------- /find slash command (semantic search) ---------------------------


def handle_find_command(ack, body, client, logger):
    ack()
    user_id = body["user_id"]
    query = (body.get("text") or "").strip()
    if not query:
        try:
            _dm_user(
                client,
                user_id,
                ":mag: Cách dùng: `/find <từ khóa cần tìm>`",
            )
        except Exception:
            pass
        return

    try:
        allowed = _user_channel_ids(client, user_id)
        hits = rag_store.search(query, k=FIND_K, channel_ids=allowed or None)
        if not hits:
            _dm_user(client, user_id, f":mag: Không tìm thấy kết quả cho *{query}*.")
            return

        lines = [f":mag: *{len(hits)} kết quả phù hợp nhất cho \"{query}\":*\n"]
        for i, hit in enumerate(hits, 1):
            meta = hit.get("metadata") or {}
            ts = meta.get("ts", "")
            cid = meta.get("channel_id", "")
            author = meta.get("author") or "unknown"
            preview = (hit.get("document") or "").replace("\n", " ")
            if len(preview) > 200:
                preview = preview[:197] + "…"
            link = _permalink(client, cid, ts) if cid and ts else ""
            cname = meta.get("channel_name") or cid
            header = f"*{i}.* <#{cid}|{cname}> — _{author}_"
            if link:
                header += f"  <{link}|↗>"
            lines.append(header)
            lines.append(f"> {preview}\n")
        _dm_user(client, user_id, "\n".join(lines))
    except Exception as exc:
        logger.exception("/find failed")
        try:
            _dm_user(client, user_id, f":warning: Find failed: {exc}")
        except Exception:
            pass


# ---------- live indexing: message events -----------------------------------


def handle_message(event, client, logger):
    """Keep the Chroma index in sync with new/edited/deleted messages.

    Also routes DMs to the bot to a separate command handler — DMs are NOT
    indexed (private 1:1 conversations shouldn't end up in everyone's
    searchable history).
    """
    subtype = event.get("subtype")
    channel_id = event.get("channel")
    if not channel_id:
        return

    # 1:1 DM with the bot → handle as a chat command, do not index.
    if event.get("channel_type") == "im":
        try:
            _handle_dm(event, client, logger)
        except Exception:
            logger.exception("DM handler failed")
        return

    # Edits arrive as subtype=message_changed with the new message in `message`.
    if subtype == "message_changed":
        new_msg = event.get("message") or {}
        if not new_msg.get("ts"):
            return
        cname = _channel_name(client, channel_id)
        lookup = _build_user_lookup(client, [new_msg])
        try:
            rag_store.upsert_messages(
                [new_msg],
                channel_id=channel_id,
                channel_name=cname,
                user_lookup=lookup,
            )
        except Exception:
            logger.exception("upsert (edit) failed")
        return

    if subtype == "message_deleted":
        deleted_ts = event.get("deleted_ts")
        if deleted_ts:
            rag_store.delete_message(channel_id, deleted_ts)
        return

    # Skip noisy chrome (joins/leaves) and bot self-messages.
    if subtype in {"channel_join", "channel_leave", "channel_topic",
                   "channel_purpose", "channel_name", "bot_message"}:
        return
    if not event.get("ts") or not (event.get("text") or "").strip():
        return

    cname = _channel_name(client, channel_id)
    lookup = _build_user_lookup(client, [event])
    try:
        rag_store.upsert_messages(
            [event],
            channel_id=channel_id,
            channel_name=cname,
            user_lookup=lookup,
        )
    except Exception:
        logger.exception("upsert (new message) failed")


# ---------- @mention handler -------------------------------------------------


def handle_app_mention(event, client, logger):
    user_id = event.get("user")
    channel_id = event["channel"]
    text = event.get("text", "")
    # Strip the leading "<@BOTID>" so _parse_days only sees user-typed text.
    cleaned = re.sub(r"<@[A-Z0-9]+>", "", text).strip()
    days = _parse_days(cleaned)

    try:
        thread_ts = event.get("thread_ts")
        if thread_ts:
            messages = _fetch_thread(client, channel_id, thread_ts)
            header = (
                f":memo: *Tóm tắt luồng trong <#{channel_id}>* "
                f"({len(messages)} tin nhắn)"
            )
        else:
            messages = _fetch_history_since(client, channel_id, days)
            header = (
                f":memo: *Tóm tắt <#{channel_id}> trong {days} ngày qua* "
                f"({len(messages)} tin nhắn)"
            )

        _summarize_and_dm(
            client,
            requester=user_id,
            channel=channel_id,
            messages=messages,
            header=header,
        )

        # Light ack in-channel so the requester knows it's working.
        try:
            client.chat_postEphemeral(
                channel=channel_id,
                user=user_id,
                text=":incoming_envelope: Mình đã gửi tóm tắt vào tin nhắn riêng của bạn.",
            )
        except Exception:
            pass
    except Exception as exc:
        logger.exception("app_mention failed")
        try:
            _dm_user(client, user_id, _friendly_slack_error(exc, channel_id=channel_id))
        except Exception:
            pass


# ---------- DM-mode chat ----------------------------------------------------


_HELP_TEXT = (
    ":wave: Xin chào! Mình giúp tóm tắt Slack và tìm kiếm trong lịch sử "
    "trò chuyện. Hãy thử:\n"
    "\n"
    "• `summarize #channel 7` — tóm tắt #channel trong 7 ngày qua "
    "(mặc định 24, tối đa 90)\n"
    "• `summarize #channel` — tóm tắt với khoảng thời gian mặc định\n"
    "• `summarize <chủ đề>` — tóm tắt theo chủ đề trên toàn bộ chỉ mục, "
    "ví dụ `summarize kế hoạch xác thực`\n"
    "• `find <từ khóa>` — tìm kiếm ngữ nghĩa, ví dụ `find xoay vòng token`\n"
    "• `help` — hiển thị thông tin này\n"
    "\n"
    "_Mẹo: lệnh `/summarize` và `/find` cũng riêng tư — Slack không bao "
    "giờ hiển thị chúng cho người khác trong kênh._"
)


_CHANNEL_REF_RE = re.compile(r"<#([A-Z0-9]+)(?:\|([^>]+))?>")


def _parse_dm_summarize_args(args: str) -> tuple[str | None, int | None, str]:
    """Pull (channel_id, days, leftover_topic) out of free-form DM text.

    Examples:
        "<#C123|eng> 7"        -> ("C123", 7, "")
        "<#C123|eng>"           -> ("C123", None, "")
        "<#C123|eng> aurora"    -> ("C123", None, "aurora")
        "30 aurora migration"   -> (None, 30, "aurora migration")
        "aurora migration"      -> (None, None, "aurora migration")
        ""                      -> (None, None, "")
    """
    text = args.strip()
    channel_id: str | None = None
    m = _CHANNEL_REF_RE.search(text)
    if m:
        channel_id = m.group(1)
        text = (text[: m.start()] + " " + text[m.end() :]).strip()

    days: int | None = None
    tokens = text.split()
    leftover: list[str] = []
    for tok in tokens:
        if days is None and tok.isdigit():
            days = int(tok)
        else:
            leftover.append(tok)
    return channel_id, days, " ".join(leftover).strip()


def _post_long(client, channel_id: str, text: str) -> None:
    for chunk in _chunk_text(text, 3500):
        client.chat_postMessage(channel=channel_id, text=chunk)


_bot_user_id_cache: str | None = None


def _bot_user_id(client) -> str | None:
    global _bot_user_id_cache
    if _bot_user_id_cache is None:
        try:
            _bot_user_id_cache = client.auth_test()["user_id"]
        except Exception:
            return None
    return _bot_user_id_cache


def _topic_summarize_to_channel(
    client,
    *,
    requester: str,
    out_channel: str,
    topic: str,
    channel_filter: list[str] | None = None,
) -> None:
    """Same as `_topic_summarize_and_dm` but posts to a specified channel
    (the IM channel) instead of opening a new DM. Used by the DM handler."""
    allowed = set(_user_channel_ids(client, requester))
    if channel_filter:
        allowed = (allowed & set(channel_filter)) or set(channel_filter)
    hits = rag_store.search(topic, k=TOPIC_K, channel_ids=allowed or None)
    if not hits:
        client.chat_postMessage(
            channel=out_channel,
            text=(
                f":memo: *Tóm tắt theo chủ đề — \"{topic}\"*\n\n"
                "_Không có kết quả phù hợp trong chỉ mục. Hãy thử "
                "`summarize #channel 30` để tóm tắt theo khoảng thời gian, "
                "hoặc chạy `python ingest.py` để nạp lại lịch sử._"
            ),
        )
        return

    seen: set[tuple[str, str]] = set()
    transcripts: list[str] = []
    references: list[str] = []
    for hit in hits:
        ref = rag_store.expand_hit_to_thread(hit)
        if not ref:
            continue
        key = (ref["channel_id"], ref["thread_ts"])
        if key in seen:
            continue
        seen.add(key)

        thread_messages = _expand_thread(client, ref["channel_id"], ref["thread_ts"])
        if not thread_messages:
            thread_messages = [{"user": "", "text": hit.get("document", "")}]
        lookup = _build_user_lookup(client, thread_messages)
        cname = _channel_name(client, ref["channel_id"])
        lines = [f"[#{cname}]"]
        for m in thread_messages:
            t = (m.get("text") or "").strip()
            if not t:
                continue
            author = lookup.get(m.get("user", ""), m.get("user", "unknown"))
            lines.append(f"{author}: {t}")
        transcripts.append("\n".join(lines))

        link = _permalink(client, ref["channel_id"], ref["thread_ts"])
        references.append(
            f"• <#{ref['channel_id']}> — {link}" if link else f"• <#{ref['channel_id']}>"
        )

    full_transcript = "\n\n---\n\n".join(transcripts)
    summary = summarize_transcript(full_transcript)
    refs_block = "\n".join(references[:10])
    body = (
        f":mag: *Tóm tắt theo chủ đề — \"{topic}\"*\n"
        f"_Tìm thấy {len(seen)} luồng phù hợp._\n\n"
        f"{summary}\n\n*Nguồn*\n{refs_block}"
    )
    _post_long(client, out_channel, body)


def _find_to_channel(client, *, requester: str, out_channel: str, query: str) -> None:
    allowed = _user_channel_ids(client, requester)
    hits = rag_store.search(query, k=FIND_K, channel_ids=allowed or None)
    if not hits:
        client.chat_postMessage(channel=out_channel, text=f":mag: No matches for *{query}*.")
        return
    lines = [f":mag: Top {len(hits)} matches for *{query}*:\n"]
    for i, hit in enumerate(hits, 1):
        meta = hit.get("metadata") or {}
        ts = meta.get("ts", "")
        cid = meta.get("channel_id", "")
        author = meta.get("author") or "unknown"
        preview = (hit.get("document") or "").replace("\n", " ")
        if len(preview) > 200:
            preview = preview[:197] + "…"
        link = _permalink(client, cid, ts) if cid and ts else ""
        cname = meta.get("channel_name") or cid
        header = f"*{i}.* <#{cid}|{cname}> — _{author}_"
        if link:
            header += f"  <{link}|↗>"
        lines.append(header)
        lines.append(f"> {preview}\n")
    _post_long(client, out_channel, "\n".join(lines))


def _handle_dm(event: dict, client, logger) -> None:
    """Parse a DM message as a chat command and respond in the same DM."""
    subtype = event.get("subtype")
    # Don't loop on our own messages, and skip noisy edits/deletes.
    if subtype in {"bot_message", "message_changed", "message_deleted"}:
        return
    if event.get("bot_id"):
        return
    user_id = event.get("user")
    if not user_id or user_id == _bot_user_id(client):
        return

    im_channel = event["channel"]
    raw = (event.get("text") or "").strip()
    if not raw:
        return

    lower = raw.lower()
    if lower in {"help", "?", "hi", "hello", "/help"}:
        client.chat_postMessage(channel=im_channel, text=_HELP_TEXT)
        return

    parts = raw.split(None, 1)
    cmd = parts[0].lower()
    rest = parts[1] if len(parts) > 1 else ""

    if cmd == "find":
        if not rest.strip():
            client.chat_postMessage(
                channel=im_channel,
                text=":mag: Cách dùng: `find <từ khóa cần tìm>`",
            )
            return
        _find_to_channel(client, requester=user_id, out_channel=im_channel, query=rest.strip())
        return

    if cmd == "summarize":
        target_channel, days, topic = _parse_dm_summarize_args(rest)

        if target_channel and not topic:
            # Time-window summary of a specific channel
            d = max(1, min(days or DEFAULT_DAYS, MAX_DAYS))
            try:
                messages = _fetch_history_since(client, target_channel, d)
            except Exception as exc:
                client.chat_postMessage(
                    channel=im_channel,
                    text=_friendly_slack_error(exc, channel_id=target_channel),
                )
                return
            header = (
                f":memo: *Tóm tắt <#{target_channel}> trong {d} ngày qua* "
                f"({len(messages)} tin nhắn)"
            )
            if not messages:
                client.chat_postMessage(
                    channel=im_channel,
                    text=f"{header}\n\n_Không có tin nhắn nào trong khoảng thời gian này._",
                )
                return
            lookup = _build_user_lookup(client, messages)
            summary = summarize_messages(messages, user_lookup=lookup)
            _post_long(client, im_channel, f"{header}\n\n{summary}")
            return

        if target_channel and topic:
            # Topic-scoped summary, restricted to one channel
            _topic_summarize_to_channel(
                client,
                requester=user_id,
                out_channel=im_channel,
                topic=topic,
                channel_filter=[target_channel],
            )
            return

        if topic:
            # Topic-scoped summary across all indexed channels
            _topic_summarize_to_channel(
                client, requester=user_id, out_channel=im_channel, topic=topic
            )
            return

        # No channel, no topic — guide the user.
        client.chat_postMessage(
            channel=im_channel,
            text=(
                ":memo: Cần thông tin cụ thể. Hãy thử:\n"
                "• `summarize #channel 7`\n"
                "• `summarize <từ khóa chủ đề>`\n"
                "• `help` để xem danh sách lệnh đầy đủ"
            ),
        )
        return

    # Unrecognized first word — treat the whole message as a search query.
    _find_to_channel(client, requester=user_id, out_channel=im_channel, query=raw)


# ---------- handler registration --------------------------------------------


def _register_handlers(app: App) -> None:
    app.command("/summarize")(handle_summarize_command)
    app.command("/find")(handle_find_command)
    app.event("app_mention")(handle_app_mention)
    app.event("message")(handle_message)


# ---------- entrypoint -------------------------------------------------------


def main() -> None:
    app_token = os.environ["SLACK_APP_TOKEN"]
    log.info("Starting Slack summarizer bot in Socket Mode")
    SocketModeHandler(_get_app(), app_token).start()


if __name__ == "__main__":
    main()
