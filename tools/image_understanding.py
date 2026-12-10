"""On-demand group chat image viewer."""

from dataclasses import dataclass, field
from typing import Any

from astrbot.api import FunctionTool
from astrbot.api.event import AstrMessageEvent


@dataclass
class AngelViewChatImageTool(FunctionTool):
    """查看本会话聊天记录中出现过的图片。"""

    conversation_ledger: Any = field(repr=False, default=None)
    config_manager: Any = field(repr=False, default=None)
    astr_context: Any = field(repr=False, default=None)
    name: str = "view_chat_image"
    description: str = (
        "需要看本会话某段记录里那张图的具体内容时调用——图不在你这次请求的上下文里，"
        "或你看不清细节。代价：可看图模型多收一张原图，数百至一千多 token；"
        "纯文本模型多一次转述调用，多等几秒。\n"
        "何时不用：(1) 图已在你这次请求的上下文里且看得清；(2) 图旁边的文字描述已够回答；"
        "(3) 路径不是从上下文标记里原样复制来的。\n"
        "白名单只有本会话登记过的图片，来源两种，原样复制：\n"
        "- [Image Ref n] 后面那一行完整路径\n"
        "- [Image Attachment: 路径] 里的路径\n"
        "反例：加 file:// 前缀、自己拼接或猜测的路径、别的群或别的私聊里的路径——都会被拒绝。\n"
        "path 按上面原样填；focus 只在纯文本模型需要转述时生效，可看图时忽略。\n"
        "被拒绝或缓存失效时，别再换路径试，改用已有文字描述作答，或说明这张图看不了。\n"
        "工具返回只有你看得到，用户看不到；给用户的回复里不要复述路径。"
    )
    parameters: dict = field(
        default_factory=lambda: {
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
    )

    async def run(
        self,
        event: AstrMessageEvent,
        path: str,
        focus: str = "",
    ) -> Any:
        return await self.conversation_ledger.view_chat_image(
            chat_id=event.unified_msg_origin,
            path=path,
            focus=focus,
            caption_provider_id=self.config_manager.image_caption_provider_id,
            astr_context=self.astr_context,
            selected_provider_id=event.get_extra("selected_provider"),
        )
