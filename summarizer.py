"""OpenAI-backed summarizer for Slack conversations."""
from __future__ import annotations

import os
from typing import Iterable, Mapping

from openai import OpenAI

_DEFAULT_MODEL = os.getenv("OPENAI_MODEL", "MiniMax-M2.7")
_DEFAULT_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.minimax.io/v1")

_SYSTEM_PROMPT = (
    "Bạn là trợ lý tóm tắt cuộc trò chuyện Slack một cách rõ ràng và súc tích. "
    "Hãy tạo bản tóm tắt có cấu trúc với các mục sau (bỏ qua mục nào không "
    "phù hợp):\n"
    "  • *Tổng quan* — 1-2 câu về nội dung được thảo luận.\n"
    "  • *Điểm chính* — các ý quan trọng nhất, mỗi ý một dòng.\n"
    "  • *Quyết định* — bất kỳ điều gì đã được thống nhất.\n"
    "  • *Việc cần làm* — ai phụ trách việc gì, hạn khi nào (nếu có).\n"
    "  • *Câu hỏi còn bỏ ngỏ* — bất kỳ vấn đề nào chưa được giải quyết.\n"
    "Gọi mọi người bằng tên hiển thị của họ. Viết ngắn gọn; không bịa ra "
    "thông tin không có trong tin nhắn. Trả lời HOÀN TOÀN bằng tiếng Việt, "
    "kể cả tiêu đề các mục."
)


_client: OpenAI | None = None


def _get_client() -> OpenAI:
    global _client
    if _client is None:
        api_key = os.environ.get("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY is not set")
        _client = OpenAI(api_key=api_key, base_url=_DEFAULT_BASE_URL)
    return _client


def format_messages(
    messages: Iterable[Mapping],
    user_lookup: Mapping[str, str] | None = None,
) -> str:
    """Render Slack message dicts into a plain-text transcript.

    `user_lookup` maps user IDs to display names so the transcript reads
    naturally instead of "U01ABC123: ...".
    """
    user_lookup = user_lookup or {}
    lines: list[str] = []
    for msg in messages:
        # Skip joins/leaves and other channel chrome
        if msg.get("subtype") in {
            "channel_join",
            "channel_leave",
            "channel_topic",
            "channel_purpose",
            "channel_name",
        }:
            continue
        text = (msg.get("text") or "").strip()
        if not text:
            continue
        user_id = msg.get("user") or msg.get("bot_id") or "unknown"
        name = user_lookup.get(user_id, user_id)
        lines.append(f"{name}: {text}")
    return "\n".join(lines)


def summarize_transcript(transcript: str, *, model: str | None = None) -> str:
    """Send a transcript to OpenAI-compatible LLM and return the summary."""
    if not transcript.strip():
        return "_Không có tin nhắn để tóm tắt._"

    client = _get_client()
    response = client.chat.completions.create(
        model=model or _DEFAULT_MODEL,
        messages=[
            {"role": "system", "content": _SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    "Hãy tóm tắt cuộc trò chuyện Slack sau đây bằng tiếng Việt:"
                    f"\n\n{transcript}"
                ),
            },
        ],
        temperature=0.3,
    )
    return response.choices[0].message.content.strip()


def summarize_messages(
    messages: Iterable[Mapping],
    user_lookup: Mapping[str, str] | None = None,
    *,
    model: str | None = None,
) -> str:
    """Convenience: format raw Slack messages then summarize."""
    transcript = format_messages(messages, user_lookup=user_lookup)
    return summarize_transcript(transcript, model=model)
