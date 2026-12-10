from __future__ import annotations

import asyncio
from types import SimpleNamespace

from astrbot_plugin_angel_heart.tools.image_understanding import (
    AngelViewChatImageTool,
)


def test_image_tool_keeps_registered_schema():
    tool = AngelViewChatImageTool()

    assert tool.name == "view_chat_image"
    # 说明必须交代白名单边界：能查什么、什么会被拒
    assert "白名单" in tool.description
    assert "本会话" in tool.description
    assert "[Image Ref n]" in tool.description
    assert "别的群或别的私聊" in tool.description
    assert "原样复制" in tool.description
    assert tool.parameters == {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": (
                    "本会话聊天记录里给出的图片路径，原样复制。只能填 [Image Ref n] "
                    "后面那一行，或 [Image Attachment: 路径] 里的路径。"
                ),
            },
            "focus": {
                "type": "string",
                "description": (
                    "想从这张图里确认的具体内容，例如“读取右下角的报错文字”。"
                    "只在你不能看图、需要转述时用得上。"
                ),
            },
        },
        "required": ["path"],
    }


def test_image_tool_passes_current_event_dependencies_to_ledger():
    calls = []

    class Ledger:
        async def view_chat_image(self, **kwargs):
            calls.append(kwargs)
            return "图片描述"

    astr_context = object()
    tool = AngelViewChatImageTool(
        conversation_ledger=Ledger(),
        config_manager=SimpleNamespace(image_caption_provider_id="vision"),
        astr_context=astr_context,
    )

    result = asyncio.run(
        tool.run(
            SimpleNamespace(
                unified_msg_origin="synthetic:GroupMessage:fixture",
                get_extra={"selected_provider": "request-model"}.get,
            ),
            path="file:///tmp/ledger-image.png",
            focus="读取右下角文字",
        )
    )

    assert result == "图片描述"
    assert calls == [
        {
            "chat_id": "synthetic:GroupMessage:fixture",
            "path": "file:///tmp/ledger-image.png",
            "focus": "读取右下角文字",
            "caption_provider_id": "vision",
            "astr_context": astr_context,
            "selected_provider_id": "request-model",
        }
    ]
