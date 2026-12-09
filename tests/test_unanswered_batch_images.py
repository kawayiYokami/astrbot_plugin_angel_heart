"""秘书判过「不回复」的那一批里的图，随后被点名时要随本轮直传。

现场：群友先发一张获奖名单、配一句话，秘书判不回复；半分钟后他只发
「@助理」。这条 @ 自成一个防抖窗口，名单落在窗口外，主模型只拿到一行
``[Image Ref n]`` 路径，回了一句「想聊啥直接说」。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

from astrbot_plugin_angel_heart.core.work_ledger import WorkLedger
from astrbot_plugin_angel_heart.roles import front_desk as front_desk_module
from astrbot_plugin_angel_heart.roles.front_desk import FrontDesk

CHAT_ID = "aiocqhttp:GroupMessage:10000"


def _front_desk() -> FrontDesk:
    config = MagicMock()
    config.for_chat.return_value = config
    config.alias = "fairy"
    config.image_caption_provider_id = ""
    config.focus_instructions = ""
    config.normal_reply_max_chars = 20
    config.focus_reply_max_chars = 200
    angel = MagicMock()
    angel.work_ledger = WorkLedger()
    angel.astr_context = MagicMock()
    fd = FrontDesk(config, angel)
    fd._provider_supports_images = MagicMock(return_value=True)
    fd.filter_images_for_provider = MagicMock(
        side_effect=lambda _chat_id, contexts: contexts
    )
    return fd


def _event(message_id: str):
    class E:
        unified_msg_origin = CHAT_ID
        message_str = ""
        message_obj = SimpleNamespace(message_id=message_id)

        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    return E()


def _image_file(tmp_path, name: str) -> str:
    path = tmp_path / name
    path.write_bytes(b"\x89PNG fake")
    return str(path)


def _user(message_id: str, ts: float, text: str, image: str | None = None) -> dict:
    content = [{"type": "text", "text": text}]
    if image:
        content.append(
            {"type": "image_url", "image_url": {"url": image}, "cache_path": image}
        )
    return {
        "role": "user",
        "content": content,
        "sender_name": "小明",
        "sender_id": "1001",
        "timestamp": ts,
        "chat_id": CHAT_ID,
        "source_message_id": message_id,
    }


def test_bare_mention_after_skipped_batch_attaches_its_images(tmp_path):
    before_reply = _image_file(tmp_path, "before-reply.png")
    award_list = _image_file(tmp_path, "award-list.png")
    recent_dialogue = [
        _user("m0", 1000.0, "[图片]", before_reply),
        {
            "role": "assistant",
            "content": "上一轮回复",
            "timestamp": 1100.0,
            "chat_id": CHAT_ID,
            "source_message_id": "m1",
        },
        _user("m2", 1500.0, "[图片]", award_list),
        _user("m3", 1510.0, "这次比赛我拿了一等奖"),
        _user("m4", 1540.0, "@fairy"),
    ]
    fd = _front_desk()
    event = _event("m4")
    event.set_extra(
        "angelheart_decision_context",
        {
            "recent_dialogue": recent_dialogue,
            "historical_context": [],
            "boundary_ts": 1540.0,
        },
    )
    req = SimpleNamespace(
        contexts=[],
        prompt="",
        image_urls=[],
        extra_user_content_parts=[],
        system_prompt="",
    )

    asyncio.run(fd.rewrite_prompt_for_llm(CHAT_ID, event, req))

    # 名单在助理上次回复之后、还没被回应过，要直传；回复之前的那张不搬
    assert [
        part.image_url.url
        for part in req.extra_user_content_parts
        if hasattr(part, "image_url")
    ] == [award_list]
    # 图前面带路径，模型能对上聊天记录里是谁发的，不会当成 @ 那条的附图
    assert req.extra_user_content_parts[0].text == f"[聊天记录中的图片: {award_list}]"


def test_unanswered_images_are_capped_by_age_and_count(tmp_path, monkeypatch):
    monkeypatch.setattr(front_desk_module, "UNANSWERED_IMAGE_LIMIT", 2)
    monkeypatch.setattr(front_desk_module, "UNANSWERED_IMAGE_MAX_AGE_SECONDS", 600)
    stale = _image_file(tmp_path, "stale.png")
    first, second, third = (
        _image_file(tmp_path, f"recent-{i}.png") for i in range(3)
    )
    missing = str(tmp_path / "cleaned-up.png")
    recent_dialogue = [
        _user("m0", 1000.0, "[图片]", stale),  # 当前消息 700 秒前
        _user("m1", 1200.0, "[图片]", first),
        _user("m2", 1300.0, "[图片]", second),
        _user("m3", 1400.0, "[图片]", missing),  # 缓存已被清理
        _user("m4", 1500.0, "[图片]", third),
        # 同一张图重发：缓存按 dHash 命名，路径相同，按最近这次算
        _user("m5", 1550.0, "[图片]", first),
        _user("m6", 1700.0, "@fairy"),
    ]

    urls = _front_desk()._collect_unanswered_extra_image_urls(recent_dialogue, "m6")

    assert urls == [third, first]
