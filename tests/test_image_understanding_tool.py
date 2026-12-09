from __future__ import annotations

import asyncio
from types import SimpleNamespace

from astrbot_plugin_angel_heart.tools.image_understanding import (
    AngelViewGroupChatImageTool,
)


def test_image_tool_keeps_registered_schema():
    tool = AngelViewGroupChatImageTool()

    assert tool.name == "view_group_chat_image"
    assert tool.description == (
        "查看聊天记录里某张图片的内容；path 填 [Image Ref n] 后面的路径，"
        "或当前消息里 [Image Attachment: path ...] 的路径，原样填入。"
        "只接受本群聊聊天记录中出现过的图片，其他路径会被拒绝。"
        "有 astrbot_file_read_tool 且它能读出图片时优先用它。"
    )
    assert tool.parameters == {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "聊天记录里给出的图片路径，原样填入，不要自行拼接或改写。",
            },
            "focus": {
                "type": "string",
                "description": "想从这张图里确认的具体内容，例如“读取右下角的报错文字”。模型自身能看图时该参数会被忽略。",
            },
        },
        "required": ["path"],
    }


def test_image_tool_passes_current_event_dependencies_to_ledger():
    calls = []

    class Ledger:
        async def view_group_chat_image(self, **kwargs):
            calls.append(kwargs)
            return "图片描述"

    astr_context = object()
    tool = AngelViewGroupChatImageTool(
        conversation_ledger=Ledger(),
        config_manager=SimpleNamespace(image_caption_provider_id="vision"),
        astr_context=astr_context,
    )

    result = asyncio.run(
        tool.run(
            SimpleNamespace(unified_msg_origin="aiocqhttp:GroupMessage:10000"),
            path="file:///tmp/ledger-image.png",
            focus="读取右下角文字",
        )
    )

    assert result == "图片描述"
    assert calls == [
        {
            "chat_id": "aiocqhttp:GroupMessage:10000",
            "path": "file:///tmp/ledger-image.png",
            "focus": "读取右下角文字",
            "caption_provider_id": "vision",
            "astr_context": astr_context,
        }
    ]
