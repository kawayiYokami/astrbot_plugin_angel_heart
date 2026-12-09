from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from astrbot_plugin_angel_heart.core.message_processor import MessageProcessor
from astrbot_plugin_angel_heart.core.utils.message_utils import (
    estimate_provider_request_baseline_count,
    extract_completed_agent_messages,
    serialize_agent_run_message,
)
from astrbot_plugin_angel_heart.roles.front_desk import FrontDesk


class DummyPart:
    def __init__(self, payload: dict):
        self.payload = payload

    def model_dump(self):
        return dict(self.payload)


class DummyMessage:
    def __init__(self, *, role: str, content=None, tool_calls=None, tool_call_id=None):
        self.role = role
        self.content = content
        self.tool_calls = tool_calls
        self.tool_call_id = tool_call_id


def test_serialize_agent_run_message_keeps_tool_calls_and_think_parts():
    message = DummyMessage(
        role="assistant",
        content=[
            DummyPart({"type": "think", "think": "先想一步"}),
            DummyPart({"type": "text", "text": "最终回答"}),
        ],
        tool_calls=[
            DummyPart(
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "search", "arguments": "{}"},
                }
            )
        ],
    )

    serialized = serialize_agent_run_message(
        message,
        timestamp=123.0,
        assistant_sender_id="bot_42",
    )

    assert serialized == {
        "role": "assistant",
        "content": [
            {"type": "think", "think": "先想一步"},
            {"type": "text", "text": "最终回答"},
        ],
        "timestamp": 123.0,
        "sender_id": "bot_42",
        "sender_name": "assistant",
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "search", "arguments": "{}"},
            }
        ],
        "is_structured_toolcall": True,
    }


def test_serialize_agent_run_message_keeps_tool_result_linkage():
    message = DummyMessage(
        role="tool",
        content="工具结果",
        tool_call_id="call_1",
    )

    serialized = serialize_agent_run_message(
        message,
        timestamp=124.0,
        assistant_sender_id="bot_42",
    )

    assert serialized == {
        "role": "tool",
        "content": "工具结果",
        "timestamp": 124.0,
        "sender_id": "tool",
        "sender_name": "tool_result",
        "tool_call_id": "call_1",
        "is_structured_toolcall": True,
    }


def test_message_processor_preserves_assistant_structured_content():
    processor = MessageProcessor("fairy")
    msg = {
        "role": "assistant",
        "content": [
            DummyPart({"type": "think", "think": "这一步先分析"}),
            DummyPart({"type": "text", "text": "最后结论"}),
        ],
    }

    processed = processor.process_message(msg)

    assert processed == {
        "role": "assistant",
        "content": [
            {"type": "think", "think": "这一步先分析"},
            {"type": "text", "text": "最后结论"},
        ],
    }


def test_filter_images_for_provider_keeps_assistant_think_parts():
    config = MagicMock()
    config.alias = "fairy"
    config.image_caption_provider_id = ""
    angel = MagicMock()
    angel.astr_context = MagicMock()
    front_desk = FrontDesk(config, angel)

    provider = SimpleNamespace(provider_config={"id": "text-only", "modalities": ["text"]})
    front_desk.context.astr_context.get_using_provider.return_value = provider

    contexts = [
        {
            "role": "assistant",
            "content": [
                {"type": "think", "think": "这是思维链"},
                {"type": "text", "text": "这是正文"},
                {"type": "image_url", "image_url": {"url": "file:///tmp/a.png"}},
            ],
        }
    ]

    filtered = front_desk.filter_images_for_provider("chat-1", contexts)

    assert filtered == [
        {
            "role": "assistant",
            "content": [
                {"type": "think", "think": "这是思维链"},
                {"type": "text", "text": "这是正文"},
            ],
        }
    ]


def test_estimate_provider_request_baseline_count_includes_context_user_and_system():
    provider_request = SimpleNamespace(
        contexts=[{"role": "assistant", "content": "历史1"}, {"role": "user", "content": "历史2"}],
        prompt="当前用户问题",
        image_urls=[],
        audio_urls=[],
        extra_user_content_parts=[],
        system_prompt="system prompt",
    )

    assert estimate_provider_request_baseline_count(provider_request) == 4


def test_estimate_provider_request_baseline_count_skips_checkpoint_items():
    provider_request = SimpleNamespace(
        contexts=[
            {"role": "assistant", "content": "历史assistant"},
            {"role": "_checkpoint", "content": {"id": "cp-1"}},
            {"role": "user", "content": "历史user"},
        ],
        prompt="当前用户问题",
        image_urls=[],
        audio_urls=[],
        extra_user_content_parts=[],
        system_prompt="",
    )

    # checkpoint 不会进入 run_context.messages，因此基线只计 2 条历史 + 1 条当前 user。
    assert estimate_provider_request_baseline_count(provider_request) == 3


def test_extract_completed_agent_messages_only_keeps_new_assistant_tool_chain():
    provider_request = SimpleNamespace(
        contexts=[
            {"role": "assistant", "content": "历史assistant"},
            {"role": "_checkpoint", "content": {"id": "cp-1"}},
        ],
        prompt="当前用户问题",
        image_urls=[],
        audio_urls=[],
        extra_user_content_parts=[],
        system_prompt="",
    )
    messages = [
        DummyMessage(role="assistant", content="历史assistant"),
        DummyMessage(role="user", content="当前用户问题"),
        DummyMessage(role="assistant", tool_calls=[DummyPart({"id": "call_1"})], content=[]),
        DummyMessage(role="tool", content="工具结果", tool_call_id="call_1"),
        DummyMessage(role="assistant", content=[DummyPart({"type": "text", "text": "最终回答"})]),
    ]

    extracted = extract_completed_agent_messages(messages, provider_request)

    assert [message.role for message in extracted] == ["assistant", "tool", "assistant"]
    assert extracted[0].tool_calls[0].model_dump() == {"id": "call_1"}
    assert extracted[1].tool_call_id == "call_1"
    assert extracted[2].content[0].model_dump() == {"type": "text", "text": "最终回答"}


def test_extract_completed_agent_messages_drops_leading_orphan_tool_result():
    """切片起点落在工具链中间时，无主回执不能进账本。"""
    provider_request = SimpleNamespace(
        contexts=[{"role": "user", "content": "更早的问题"}],
        prompt="当前用户问题",
        image_urls=[],
        audio_urls=[],
        extra_user_content_parts=[],
        system_prompt="",
    )
    messages = [
        DummyMessage(role="assistant", content="更早的回答"),
        DummyMessage(role="assistant", tool_calls=[DummyPart({"id": "call_orphan"})], content=[]),
        DummyMessage(role="tool", content="无主结果", tool_call_id="call_orphan"),
        DummyMessage(role="assistant", content=[DummyPart({"type": "text", "text": "后一条回答"})]),
    ]

    extracted = extract_completed_agent_messages(messages, provider_request)

    # 基线只覆盖 1 条历史 + 1 条 prompt，切片从 call_orphan 的回执开始，
    # 这条回执的调用不在切片内，必须丢弃，否则账本里就是一条无主回执。
    assert [message.role for message in extracted] == ["assistant"]
    assert extracted[0].content[0].model_dump() == {"type": "text", "text": "后一条回答"}


def test_extract_completed_agent_messages_survives_mid_turn_compaction():
    """AstrBot 在一轮中途压缩上下文后，messages 比请求基线短得多，本轮回复仍要进账本。"""
    provider_request = SimpleNamespace(
        contexts=[{"role": "user", "content": f"历史 {i}"} for i in range(150)],
        prompt="@泡泡 翻译",
        image_urls=["/tmp/current.png"],
        audio_urls=[],
        extra_user_content_parts=[],
        system_prompt="人格",
    )
    current = DummyMessage(
        role="user",
        content=[
            DummyPart({"type": "text", "text": "@泡泡 翻译"}),
            DummyPart({"type": "text", "text": "<system_reminder>时间</system_reminder>"}),
        ],
    )
    # 压缩后：system + 摘要往来 + 最近一轮（本轮用户消息原样保留）
    messages = [
        DummyMessage(role="system", content="人格"),
        DummyMessage(role="user", content="历史摘要"),
        DummyMessage(role="assistant", content="Acknowledged."),
        DummyMessage(role="user", content="@泡泡 翻译"),  # 历史里同文的旧消息
        DummyMessage(role="assistant", content="旧回答"),
        current,
        DummyMessage(role="assistant", tool_calls=[DummyPart({"id": "call_1"})], content=[]),
        DummyMessage(role="tool", content="工具结果", tool_call_id="call_1"),
        DummyMessage(role="assistant", content=[DummyPart({"type": "text", "text": "译文"})]),
    ]

    extracted = extract_completed_agent_messages(messages, provider_request)

    assert [message.role for message in extracted] == ["assistant", "tool", "assistant"]
    assert extracted[-1].content[0].model_dump() == {"type": "text", "text": "译文"}


def test_extract_completed_agent_messages_after_compaction_without_prompt_text():
    """纯图片消息没有正文可锚定：锚定最后一条非续接的用户消息。

    压缩后列表又长回基线以上，不能拿旧基线去切；工具返回的图片是续接的
    user 消息，也不是本轮起点。
    """
    provider_request = SimpleNamespace(
        contexts=[{"role": "user", "content": f"历史 {i}"} for i in range(6)],
        prompt="",
        image_urls=["/tmp/current.png"],
        audio_urls=[],
        extra_user_content_parts=[],
        system_prompt="",
    )
    tool_image = DummyMessage(role="user", content=[DummyPart({"type": "image_url"})])
    tool_image._turn_continuation = True
    messages = [
        DummyMessage(role="user", content="历史摘要"),
        DummyMessage(role="assistant", content="Acknowledged."),
        DummyMessage(role="user", content=[DummyPart({"type": "text", "text": "[图片]"})]),
        DummyMessage(role="assistant", tool_calls=[DummyPart({"id": "call_1"})], content=[]),
        DummyMessage(role="tool", content="截图", tool_call_id="call_1"),
        tool_image,
        DummyMessage(role="assistant", tool_calls=[DummyPart({"id": "call_2"})], content=[]),
        DummyMessage(role="tool", content="搜索结果", tool_call_id="call_2"),
        DummyMessage(role="assistant", content=[DummyPart({"type": "text", "text": "看到了"})]),
    ]
    # 长度 9 已超过基线 7，旧逻辑会从第 7 条切，丢掉前面两组工具记录
    assert len(messages) > estimate_provider_request_baseline_count(provider_request)

    extracted = extract_completed_agent_messages(messages, provider_request)

    assert [message.role for message in extracted] == [
        "assistant", "tool", "assistant", "tool", "assistant"
    ]
    assert extracted[-1].content[0].model_dump() == {"type": "text", "text": "看到了"}


def test_extract_completed_agent_messages_ignores_same_text_follow_up():
    """一轮中途的插话和本轮正文同文时，不能把插话当成本轮起点。"""
    provider_request = SimpleNamespace(
        contexts=[], prompt="继续", image_urls=[], audio_urls=[],
        extra_user_content_parts=[], system_prompt="",
    )
    follow_up = DummyMessage(role="user", content=[DummyPart({"type": "text", "text": "继续"})])
    follow_up._turn_continuation = True
    messages = [
        DummyMessage(role="user", content=[DummyPart({"type": "text", "text": "继续"})]),
        DummyMessage(role="assistant", tool_calls=[DummyPart({"id": "call_1"})], content=[]),
        DummyMessage(role="tool", content="结果", tool_call_id="call_1"),
        follow_up,
        DummyMessage(role="assistant", content="好的"),
    ]

    extracted = extract_completed_agent_messages(messages, provider_request)

    assert [message.role for message in extracted] == ["assistant", "tool", "assistant"]


def test_extract_completed_agent_messages_skips_compression_ack():
    """本轮用户消息被一起压进摘要时，压缩器的固定确认语不能当成助理的话入账。"""
    provider_request = SimpleNamespace(
        contexts=[{"role": "user", "content": "历史"}], prompt="查一下",
        image_urls=[], audio_urls=[], extra_user_content_parts=[], system_prompt="",
    )
    messages = [
        DummyMessage(role="user", content="Our previous history conversation summary: ……"),
        DummyMessage(
            role="assistant",
            content="Acknowledged the summary of our previous conversation history.",
        ),
        DummyMessage(role="assistant", content=[DummyPart({"type": "text", "text": "查到了"})]),
    ]

    extracted = extract_completed_agent_messages(messages, provider_request)

    assert len(extracted) == 1
    assert extracted[0].content[0].model_dump() == {"type": "text", "text": "查到了"}
