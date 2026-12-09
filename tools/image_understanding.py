"""On-demand image understanding tool."""

from dataclasses import dataclass, field
from typing import Any

from astrbot.api import FunctionTool
from astrbot.api.event import AstrMessageEvent


@dataclass
class AngelDescribeImageTool(FunctionTool):
    """Describe a ledger image with the configured vision provider."""

    conversation_ledger: Any = field(repr=False, default=None)
    config_manager: Any = field(repr=False, default=None)
    astr_context: Any = field(repr=False, default=None)
    name: str = "angel_describe_image"
    description: str = (
        "查看聊天记录或当前消息里某张图片的内容；path 填 [Image Ref n] 后面的路径，"
        "或当前消息里 [Image Attachment: path ...] 的路径；"
        "有 astrbot_file_read_tool 且它能读出图片时优先用它。"
    )
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "focus": {
                    "type": "string",
                    "description": "希望从图片中确认的具体内容，例如“读取右下角的报错文字”或“比较这张图中的两个数值”。",
                },
                "path": {
                    "type": "string",
                    "description": "本地图片路径（file:// 或绝对路径）或 http(s) 图片 URL。",
                },
            },
        }
    )

    async def run(
        self,
        event: AstrMessageEvent,
        focus: str,
        path: str,
    ) -> str:
        return await self.conversation_ledger.describe_image(
            chat_id=event.unified_msg_origin,
            path=path,
            focus=focus,
            caption_provider_id=self.config_manager.image_caption_provider_id,
            astr_context=self.astr_context,
        )
