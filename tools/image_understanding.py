"""On-demand group chat image viewer."""

from dataclasses import dataclass, field
from typing import Any

from astrbot.api import FunctionTool
from astrbot.api.event import AstrMessageEvent


@dataclass
class AngelViewGroupChatImageTool(FunctionTool):
    """查看本群聊聊天记录中出现过的图片。"""

    conversation_ledger: Any = field(repr=False, default=None)
    config_manager: Any = field(repr=False, default=None)
    astr_context: Any = field(repr=False, default=None)
    name: str = "view_group_chat_image"
    description: str = (
        "查看聊天记录里某张图片的内容；path 填 [Image Ref n] 后面的路径，"
        "或当前消息里 [Image Attachment: path ...] 的路径，原样填入。"
        "只接受本群聊聊天记录中出现过的图片，其他路径会被拒绝。"
        "有 astrbot_file_read_tool 且它能读出图片时优先用它。"
    )
    parameters: dict = field(
        default_factory=lambda: {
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
    )

    async def run(
        self,
        event: AstrMessageEvent,
        path: str,
        focus: str = "",
    ) -> Any:
        return await self.conversation_ledger.view_group_chat_image(
            chat_id=event.unified_msg_origin,
            path=path,
            focus=focus,
            caption_provider_id=self.config_manager.image_caption_provider_id,
            astr_context=self.astr_context,
        )
