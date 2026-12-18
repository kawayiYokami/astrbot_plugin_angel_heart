from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from astrbot_plugin_angel_heart.roles.front_desk import FrontDesk
from astrbot_plugin_angel_heart.core.work_ledger import WorkLedger


def _front_desk():
    config = MagicMock()
    config.for_chat.return_value = config
    config.alias = "fairy"
    config.image_caption_provider_id = ""
    config.focus_instructions = "分析 总结 好好想想 为什么 到底"
    config.normal_reply_max_chars = 20
    config.focus_reply_max_chars = 200
    angel = MagicMock()
    angel.work_ledger = WorkLedger()
    angel.astr_context = MagicMock()
    fd = FrontDesk(config, angel)
    fd._provider_supports_images = MagicMock(return_value=False)
    fd.filter_images_for_provider = MagicMock(
        side_effect=lambda _chat_id, contexts, **_kwargs: contexts
    )
    return fd, angel


def _event(message_id: str):
    class E:
        unified_msg_origin = "aiocqhttp:GroupMessage:10000"
        message_str = ""
        message_obj = SimpleNamespace(message_id=message_id)

        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    return E()


async def _run_group_rewrite(fd, event, req, recent_dialogue, historical_context):
    event.set_extra(
        "angelheart_decision_context",
        {
            "recent_dialogue": recent_dialogue,
            "historical_context": historical_context,
            "boundary_ts": 3.0,
        },
    )
    await fd.rewrite_prompt_for_llm("aiocqhttp:GroupMessage:10000", event, req)


def test_split_recent_dialogue_uses_message_id_boundary():
    fd, _ = _front_desk()
    before, current = fd._split_recent_dialogue_at_current_message(
        [
            {"source_message_id": "m1", "content": "第一条"},
            {"source_message_id": "m2", "content": "第二条"},
            {"source_message_id": "m3", "content": "第三条"},
        ],
        "m3",
    )

    assert [m["source_message_id"] for m in before] == ["m1", "m2"]
    assert [m["source_message_id"] for m in current] == ["m3"]


def test_work_ledger_context_does_not_repeat_current_work_text():
    fd, angel = _front_desk()
    angel.work_ledger.start_work(
        chat_id="aiocqhttp:GroupMessage:10000",
        work_id="current",
        trigger_message_id="m3",
        trigger_summary="第三条原文",
    )
    angel.work_ledger.start_work(
        chat_id="aiocqhttp:GroupMessage:10000",
        work_id="other",
        trigger_message_id="m1",
        trigger_summary="别的工作",
    )

    class E:
        def get_extra(self, key, default=None):
            if key == "angelheart_work_id":
                return "current"
            return default

    ctx = fd._build_temporary_work_ledger_context("aiocqhttp:GroupMessage:10000", E())
    text = ctx["content"][0]["text"]

    assert ctx["role"] == "user"
    assert ctx["_no_save"] is True
    assert "<system_reminder>" in text
    assert "第三条原文" not in text
    assert "别的工作" in text


def test_group_rewrite_keeps_assistant_history_in_contexts_and_only_current_message_in_prompt():
    import asyncio

    fd, angel = _front_desk()
    angel.work_ledger.start_work(
        chat_id="aiocqhttp:GroupMessage:10000",
        work_id="current",
        trigger_message_id="m3",
        trigger_summary="第三条当前消息",
    )
    angel.work_ledger.start_work(
        chat_id="aiocqhttp:GroupMessage:10000",
        work_id="other",
        trigger_message_id="m0",
        trigger_summary="已有其他工作",
    )

    req = SimpleNamespace(
        contexts=[],
        prompt="",
        image_urls=[],
        extra_user_content_parts=[],
        system_prompt="BASE SYSTEM",
    )
    event = _event("m3")
    event.set_extra("angelheart_work_id", "current")

    recent_dialogue = [
        {
            "role": "user",
            "content": "第一条用户",
            "sender_name": "甲",
            "sender_id": "1001",
            "timestamp": 1.0,
            "chat_id": "aiocqhttp:GroupMessage:10000",
            "source_message_id": "m1",
        },
        {
            "role": "assistant",
            "content": "第二条助理",
            "sender_name": "assistant",
            "sender_id": "bot",
            "timestamp": 2.0,
            "chat_id": "aiocqhttp:GroupMessage:10000",
            "source_message_id": "m2",
        },
        {
            "role": "user",
            "content": "第三条当前消息",
            "sender_name": "丙",
            "sender_id": "1003",
            "timestamp": 3.0,
            "chat_id": "aiocqhttp:GroupMessage:10000",
            "source_message_id": "m3",
        },
    ]

    asyncio.run(_run_group_rewrite(fd, event, req, recent_dialogue, historical_context=[]))

    assert "第三条当前消息" in req.prompt
    assert "第一条用户" not in req.prompt
    assert "第二条助理" not in req.prompt

    context_texts = []
    for message in req.contexts:
        content = message.get("content", "")
        if isinstance(content, str):
            context_texts.append(content)
        elif isinstance(content, list):
            context_texts.append("".join(item.get("text", "") for item in content if isinstance(item, dict)))

    joined_context = "\n".join(context_texts)
    assert "第一条用户" in joined_context
    assert "第二条助理" in joined_context
    assert "第三条当前消息" not in joined_context
    assert any(message.get("role") == "assistant" for message in req.contexts)
    temporary_contexts = [message for message in req.contexts if message.get("_no_save")]
    assert len(temporary_contexts) == 2
    assert temporary_contexts[0]["sender_id"] == "angelheart-work-ledger"
    assert temporary_contexts[1]["sender_id"] == "angelheart-reply-length"
    assert "已有其他工作" in temporary_contexts[0]["content"][0]["text"]
    assert "第三条当前消息" not in temporary_contexts[0]["content"][0]["text"]
    assert "回复尽量简短，通常一两句话、20 字左右即可说清。" in temporary_contexts[1]["content"][0]["text"]
    assert "不要正反面讲解，直接给出你认为的最佳结论，不需要推理过程。" in temporary_contexts[1]["content"][0]["text"]
    assert temporary_contexts[1]["angelheart_focus"] is False
    assert req.system_prompt.startswith("BASE SYSTEM")
    assert FrontDesk.FORMAT_INSTRUCTION in req.system_prompt


def test_group_rewrite_uses_focus_reply_length_when_focus_instruction_hits():
    import asyncio

    fd, _ = _front_desk()
    req = SimpleNamespace(
        contexts=[],
        prompt="",
        image_urls=[],
        extra_user_content_parts=[],
        system_prompt="BASE SYSTEM",
    )
    event = _event("m3")
    recent_dialogue = [
        {
            "role": "user",
            "content": "帮我好好想想这个问题",
            "sender_name": "甲",
            "sender_id": "1001",
            "timestamp": 3.0,
            "chat_id": "aiocqhttp:GroupMessage:10000",
            "source_message_id": "m3",
            "metadata": {
                "body_text": "帮我好好想想这个问题",
                "hits": [{"type": "focus", "phrase": "好好想想"}],
            },
        }
    ]

    asyncio.run(_run_group_rewrite(fd, event, req, recent_dialogue, historical_context=[]))

    length_context = next(
        message
        for message in req.contexts
        if message.get("sender_id") == "angelheart-reply-length"
    )
    assert length_context["angelheart_focus"] is True
    assert "请认真回答：先给结论，再给必要依据，长度以 200 字左右为宜。" in length_context["content"][0]["text"]
    assert "如果是分析的，不要正反面讲解，直接给出你认为的最佳结论，只给出必要的关键推理。" in length_context["content"][0]["text"]


def test_private_rewrite_does_not_inject_reply_length_reminder():
    import asyncio

    fd, _ = _front_desk()
    chat_id = "aiocqhttp:FriendMessage:10000"
    req = SimpleNamespace(
        contexts=[],
        prompt="",
        image_urls=[],
        extra_user_content_parts=[],
        system_prompt="BASE SYSTEM",
    )
    event = _event("m1")
    event.unified_msg_origin = chat_id
    fd._get_decision_context_for_rewrite = MagicMock(
        return_value=(
            [
                {
                    "role": "user",
                    "content": "帮我好好想想这个问题",
                    "sender_name": "甲",
                    "sender_id": "1001",
                    "timestamp": 1.0,
                    "chat_id": chat_id,
                    "source_message_id": "m1",
                }
            ],
            [],
            1.0,
        )
    )
    fd._ensure_minimum_context = AsyncMock()

    async def _run():
        await fd.rewrite_prompt_for_llm(chat_id, event, req)

    asyncio.run(_run())

    assert all(
        message.get("sender_id") != "angelheart-reply-length" for message in req.contexts
    )
    assert "回复尽量简短" not in req.prompt
    assert "长度以" not in req.prompt


def test_group_rewrite_replaces_current_astrbot_image_attachment_path_with_ledger_cache_path():
    import asyncio

    fd, _ = _front_desk()
    req = SimpleNamespace(
        contexts=[],
        prompt="",
        image_urls=["/AstrBot/data/temp/compressed_wrong.jpg"],
        extra_user_content_parts=[
            SimpleNamespace(text="[Image Attachment: path /AstrBot/data/temp/compressed_wrong.jpg]"),
            SimpleNamespace(text="[Image Attachment in quoted message: path /AstrBot/data/temp/quoted.jpg]"),
        ],
        system_prompt="BASE SYSTEM",
    )
    event = _event("m-current")
    cache_path = r"E:\github\ai-qq\astrbot\data\plugin_data\astrbot_plugin_angel_heart\media_cache\chat\image.webp"

    recent_dialogue = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "这是真的假的"},
                {
                    "type": "image_url",
                    "image_url": {"url": cache_path},
                    "cache_path": cache_path,
                    "local_file_path": cache_path,
                    "original_url": cache_path,
                    "original_file_url": cache_path,
                },
            ],
            "sender_name": "红豆泥",
            "sender_id": "289104862",
            "timestamp": 3.0,
            "chat_id": "aiocqhttp:GroupMessage:10000",
            "source_message_id": "m-current",
        },
    ]

    asyncio.run(_run_group_rewrite(fd, event, req, recent_dialogue, historical_context=[]))

    assert req.image_urls == []
    assert req.extra_user_content_parts[0].text == f"[Image Attachment: path {cache_path}]"
    assert req.extra_user_content_parts[1].text == "[Image Attachment in quoted message: path /AstrBot/data/temp/quoted.jpg]"
    assert cache_path not in req.prompt
    assert "[图片1]" in req.prompt


def test_quote_instruction_goes_to_system_prompt_not_user_prompt():
    """引用协议必须落在系统提示词里。

    放进 req.prompt 的代价不止是位置难看：上游会把 prompt 写进会话历史，
    每轮重叠一段说明，历史里越叠越多。
    """
    import asyncio

    fd, _ = _front_desk()
    # 绕过平台与宿主设置，只测拼装位置
    fd._should_manage_quote_target = MagicMock(return_value=True)

    req = SimpleNamespace(
        contexts=[],
        prompt="",
        image_urls=[],
        extra_user_content_parts=[],
        system_prompt="BASE SYSTEM",
    )
    event = _event("m1")
    recent_dialogue = [
        {
            "role": "user",
            "content": "当前这一条",
            "sender_name": "甲",
            "sender_id": "1001",
            "timestamp": 1.0,
            "chat_id": "aiocqhttp:GroupMessage:10000",
            "source_message_id": "m1",
        },
    ]

    asyncio.run(_run_group_rewrite(fd, event, req, recent_dialogue, historical_context=[]))

    assert FrontDesk.QUOTE_INSTRUCTION in req.system_prompt
    assert FrontDesk.QUOTE_INSTRUCTION not in req.prompt
    assert "<引用说明>" not in req.prompt
    # 原有系统提示词与场景说明都要保留，且引用协议排在它们后面
    assert req.system_prompt.startswith("BASE SYSTEM")
    assert req.system_prompt.index(FrontDesk.QUOTE_INSTRUCTION) > req.system_prompt.index(
        "BASE SYSTEM"
    )


def test_quote_instruction_absent_when_quote_target_not_managed():
    import asyncio

    fd, _ = _front_desk()
    fd._should_manage_quote_target = MagicMock(return_value=False)

    req = SimpleNamespace(
        contexts=[],
        prompt="",
        image_urls=[],
        extra_user_content_parts=[],
        system_prompt="BASE SYSTEM",
    )
    event = _event("m1")
    recent_dialogue = [
        {
            "role": "user",
            "content": "当前这一条",
            "sender_name": "甲",
            "sender_id": "1001",
            "timestamp": 1.0,
            "chat_id": "aiocqhttp:GroupMessage:10000",
            "source_message_id": "m1",
        },
    ]

    asyncio.run(_run_group_rewrite(fd, event, req, recent_dialogue, historical_context=[]))

    assert FrontDesk.QUOTE_INSTRUCTION not in req.system_prompt
    assert FrontDesk.QUOTE_INSTRUCTION not in req.prompt


def test_rewrite_marks_event_as_prompt_rewritten():
    """重写完 prompt 要在事件上留下明确标记，供下游插件判断来源。

    下游（如天使之魂）需要区分「正文已带抬头」和「原生裸正文」。
    靠 angelheart_context 那种旁路上下文去推断，是借来的信号；
    这个标记是专门给的契约。
    """
    import asyncio
    from unittest.mock import MagicMock as _MagicMock

    fd, _ = _front_desk()
    fd._should_manage_quote_target = _MagicMock(return_value=False)

    req = SimpleNamespace(
        contexts=[],
        prompt="",
        image_urls=[],
        extra_user_content_parts=[],
        system_prompt="BASE SYSTEM",
    )
    event = _event("m1")
    recent_dialogue = [
        {
            "role": "user",
            "content": "当前这一条",
            "sender_name": "甲",
            "sender_id": "1001",
            "timestamp": 1.0,
            "chat_id": "aiocqhttp:GroupMessage:10000",
            "source_message_id": "m1",
        },
    ]

    asyncio.run(_run_group_rewrite(fd, event, req, recent_dialogue, historical_context=[]))

    assert event.get_extra("angelheart_prompt_rewritten") is True


def test_no_context_marks_not_rewritten():
    """没有可用上下文、根本没重写时，要留 False 而不是什么都不写。

    只写 True 的话，下游没法区分「本插件明确没重写」和「这个版本的插件
    根本不知道有这回事」，只能退回 angelheart_context 那种旁路判据去猜。
    """
    import asyncio
    from unittest.mock import MagicMock as _MagicMock

    fd, _ = _front_desk()
    fd._should_manage_quote_target = _MagicMock(return_value=False)

    req = SimpleNamespace(
        contexts=[],
        prompt="",
        image_urls=[],
        extra_user_content_parts=[],
        system_prompt="BASE SYSTEM",
    )
    event = _event("m1")

    asyncio.run(_run_group_rewrite(fd, event, req, recent_dialogue=[], historical_context=[]))

    assert event.get_extra("angelheart_prompt_rewritten") is False


def test_whitelist_rejected_chat_marks_not_rewritten():
    """白名单外被 @ 唤醒：本插件处理了这条消息，但不重写 prompt。

    这一轮必须留 False。@ 唤醒会绕过入口白名单检查直达回复流程，
    如果什么都不写，下游会把 angelheart_context 的存在当成「已重写」，
    把原生裸正文误判成已带抬头，跳过补发言人。
    """
    import asyncio

    from astrbot_plugin_angel_heart.main import AngelHeartPlugin

    plugin = AngelHeartPlugin.__new__(AngelHeartPlugin)
    # 手搓实例：装饰器 track_runtime_handler 要 _runtime_tasks，桩成直接执行
    plugin._runtime_tasks = SimpleNamespace(run=lambda _event, fn, **_kw: fn())
    plugin.config_manager = SimpleNamespace(
        whitelist_enabled=True,
        takeover_private_chat_context=True,
        group_chat_enhancement=True,
    )
    plugin._get_plain_chat_id = lambda chat_id: str(chat_id).split(":")[-1]
    plugin._ensure_whitelist = lambda: {"10000"}
    plugin.front_desk = SimpleNamespace()

    event = _event("m1")
    event.unified_msg_origin = "aiocqhttp:GroupMessage:999002"

    asyncio.run(plugin.delegate_prompt_rewriting(event, SimpleNamespace()))

    assert event.get_extra("angelheart_prompt_rewritten") is False
