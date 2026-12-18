"""
AngelHeart 插件 - 前台角色 (FrontDesk)
负责接收并缓存所有合规消息。
"""

import asyncio
import base64
import copy
import inspect
import json
import os
import re
import time
import uuid
from collections import Counter
from pathlib import Path
from urllib.parse import unquote, urlparse

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.api.provider import Provider
from astrbot.core.message.components import At, File, Image, Plain, Reply

# 这几类组件本身就带着内容，主脑不会被核心当空消息跳过，无需补 message_str。
# 用类名判断：不同 AstrBot 版本对 Record / Video 的导出不一致，直接 import 会崩。
_PROMPT_EXEMPT_COMPONENTS = frozenset({"Record", "Video"})
from typing import Any, List, Dict  # 导入类型提示

# 导入公共工具函数和 ConversationLedger
from ..core.utils import partition_dialogue_raw, format_final_prompt
from ..core.image_processor import ImageProcessor

from ..core.fishing_direct_reply import FishingDirectReply
from ..core.message_processor import MessageProcessor, ensure_tool_call_pairing
from ..core.utils.content_utils import convert_content_to_string
from ..core.utils.image_inline import read_image_as_data_url
from ..core.utils.reply_metadata import (
    build_quote_excerpt,
    normalize_reference_id,
    normalize_reply_targets,
    prune_visible_quote_excerpts,
)
from ..core.utils.message_hits import (
    build_message_metadata,
    extract_plain_body_from_components,
    metadata_has_hit,
    parse_pipe_phrases,
    parse_space_phrases,
)
from ..core.utils.message_utils import (
    drop_invalid_history_tool_blocks,
    message_dedup_key,
    normalize_history_tool_pairs,
    retain_complete_history_blocks,
    serialize_content_parts,
)

# 导入状态枚举
from ..core.angel_heart_status import AngelHeartStatus, StatusChecker
from ..core.debounce_manager import PROCESS, KILL

# 事件上的 prompt 来源标记，供下游插件（如天使之魂）区分正文是否已带抬头。
PROMPT_REWRITTEN_KEY = "angelheart_prompt_rewritten"

# 主模型请求里图片的去向，各层只管自己那一件事：
#
# - 防抖窗口（DebounceManager）：决定把哪些消息攒成一批交给秘书判断、哪一条
#   作为当前消息放行。它本身不处理图片，请求重建只借用它的起止边界。
# - 请求重建（rewrite_prompt_for_llm，挂在 on_llm_request 上，AstrBot 组装请求
#   之前）：按账本重写 req.contexts / req.prompt，图片的去留在这里定：
#   - 当前消息自己的图：走 req.image_urls，由 AstrBot 各 Provider 的
#     assemble_context 读成 base64，这一轮的组装各家都会读本地路径。
#   - 当前消息之前最近 RECENT_IMAGE_MESSAGE_LIMIT 条群友消息里的图，以及本轮防抖
#     窗口里的图（秘书是看过这一批才决定回复的，窗口宽于七条时取并集）：保留本体，
#     由插件自己读成 data URI，格式、尺寸、base64 后体积都先收敛好，收敛不下来的
#     拿掉只留路径行（core/utils/image_inline.py）。不能交给上游：AstrBot 的 Anthropic 适配器
#     转换历史时只认 data URI，其余直接丢弃；OpenAI 兼容适配器读不出本地文件时
#     把路径原样发出去，服务商回 400，坏块留在会话里每轮都炸（#104）。
#   - 更早的图：只留 [Image Ref n] 路径行，模型需要时调 view_chat_image。
#     图片数量因此有上限（#51），历史前缀也只在这条边界上变化，前面的缓存不受影响。
RECENT_IMAGE_MESSAGE_LIMIT = 7


def mark_prompt_rewrite_flag(event: Any, rewritten: bool, chat_id: str = "") -> None:
    """在事件上留下本轮 prompt 是否被本插件重写过的标记。

    三种状态，下游据此判断来源，不用再去猜旁路上下文：

    - ``True``：prompt 确实由本插件重写，正文每行已自带发言人抬头。
    - ``False``：本插件参与了这一轮判断，但决定不重写（白名单外、开关关闭、
      没有可用上下文），正文是原生裸文本。
    - 不写：这个版本没参与判断（旧版插件没有这个标记），下游只能退回旧判据。

    写 False 这一步是必须的：只写 True 时，下游无法区分「明确没重写」和
    「这个版本根本不知道有这回事」。
    """
    try:
        if hasattr(event, "set_extra"):
            event.set_extra(PROMPT_REWRITTEN_KEY, rewritten)
    except Exception as e:
        logger.debug(f"AngelHeart[{chat_id}]: 写入重写标记失败: {e}")


class FrontDesk:
    """
    前台角色 - 专注的消息接收与缓存员
    """

    ASTRBOT_HISTORY_MESSAGE_LIMIT = 7
    ASTRBOT_HISTORY_TEXT_TOKEN_LIMIT = 10000
    SUPPORTED_TEXT_FILE_EXTENSIONS = {".txt", ".md"}
    MAX_TEXT_FILE_BYTES = 100 * 1024
    MAX_IMAGE_SOURCE_BYTES = 20 * 1024 * 1024
    BLANK_SENDER_NAME = "空白"

    # 引用目标协议：只提示编号用法，不改人格，不注入秘书决策
    QUOTE_INSTRUCTION = (
        "<引用说明>\n"
        "需要引用上面某一条具体消息时，在正文最前面写 [#编号]，例如 [#3] 你要说的话。\n"
        "编号就是每条消息开头 # 后面的数字。\n"
        "只是顺着话题继续说，不要写。\n"
        "不要写不存在的编号。\n"
        "</引用说明>"
    )
    # 格式说明：只禁止复述上下文标记，引用前缀仍按 QUOTE_INSTRUCTION 说明
    FORMAT_INSTRUCTION = (
        "<格式说明>\n"
        "对话里的时间戳、发言人抬头和消息 ID 都是上下文标记，不是你的回复内容。\n"
        "回答时只写你要说的话，不要复述或模仿这些标记；需要引用时按引用说明写 [#编号]。\n"
        "</格式说明>"
    )
    QUOTE_SUPPORTED_PLATFORM = "aiocqhttp"

    # OneBot 群成员角色 → 展示标签
    SENDER_ROLE_LABELS = {
        "owner": "群主",
        "admin": "管理",
        "member": "群友",
    }
    INVALID_SENDER_IDS = {
        "",
        "0",
        "unknown",
        "none",
        "null",
        "user",
        "history_user",
        "assistant",
        "tool",
    }

    def __init__(self, config_manager, angel_context):
        """
        初始化前台角色。

        Args:
            config_manager: 配置管理器实例。
            angel_context: AngelHeart全局上下文实例。
        """
        self._config_manager = config_manager
        self.context = angel_context
        self.astr_context = angel_context.astr_context  # AstrBot 主上下文

        # 移除本地缓存：存储每个会话的未处理用户消息
        # self.unprocessed_messages: Dict[str, List[Dict]] = {}

        # 闭嘴状态已迁移到 angel_context.silenced_until

        # 初始化图片处理器
        self.image_processor = ImageProcessor()

        # 初始化混脸熟直接回复处理器（兼容保留，进场不再依赖）
        self.fishing_reply = FishingDirectReply(config_manager, angel_context)

        # 唤醒判定复用 StatusChecker
        self.status_checker = StatusChecker(config_manager, angel_context)

        # 来源登记（见过的人群/私聊，供 WebUI 认群）；由 main.py 注入
        self.chat_sources = None

        # 冷启动补种的幂等标记：同一会话在本次进程生命周期内只补一次。
        # 账本是内存态，重启即丢，所以进程重启后这个集合也清空，正好对应
        # 「重启失忆 → 重新补一次」的语义，不需要额外的失效逻辑。
        self._supplemented_chats: set[str] = set()

        # 最近决策存储（每群最近一条，供 WebUI 状态栏）；由 main.py 注入
        self.last_decisions = None

        # secretary 引用将由 main.py 设置
        self.secretary = None

        # 私聊摘要是插件自建后台任务，必须登记，供去重与 terminate 完整取消。
        self._private_compression_tasks: Dict[str, asyncio.Task] = {}

        # 回复时戳触发者：按群记录上次戳时间，做冷却防刷。
        self._last_poke_time: Dict[str, float] = {}

    def _get_event_message_id(self, event: AstrMessageEvent) -> str:
        """读取 AstrBot 当前入站消息 ID。"""
        try:
            return str(getattr(event.message_obj, "message_id", "") or "")
        except Exception:
            return ""

    def _ensure_message_id(self, event: AstrMessageEvent) -> str:
        """确保 AstrBotMessage 带有消息 ID；仅在上游缺失时生成兜底 UUID。"""
        message_id = self._get_event_message_id(event)
        if message_id:
            return message_id
        try:
            message_id = uuid.uuid4().hex
            event.message_obj.message_id = message_id
            return message_id
        except Exception:
            return ""

    def _normalize_sender_name(self, sender_id: Any, *name_candidates: Any) -> str:
        """规范化发送者显示名。"""
        for candidate in name_candidates:
            if candidate is None:
                continue
            name = str(candidate).strip()
            if name:
                return name

        normalized_sender_id = str(sender_id or "").strip()
        if normalized_sender_id.lower() not in self.INVALID_SENDER_IDS:
            return self.BLANK_SENDER_NAME
        return ""

    def _extract_sender_role(self, sender: Any) -> str:
        """从上游 sender 提取群成员角色标签（群主/管理/群友）。

        字段缺失或取值未知时返回空串，不做猜测。
        """
        if not sender:
            return ""
        if isinstance(sender, dict):
            raw_role = sender.get("role")
        else:
            raw_role = getattr(sender, "role", None)
        if not isinstance(raw_role, str):
            return ""
        return self.SENDER_ROLE_LABELS.get(raw_role.strip().lower(), "")

    def _extract_event_sender_role(self, event: Any) -> str:
        """从实时事件提取发送者角色，只认上游同步字段，不额外调 API。"""
        try:
            message_obj = getattr(event, "message_obj", None)
            raw = getattr(message_obj, "raw_message", None)
            if isinstance(raw, dict):
                return self._extract_sender_role(raw.get("sender"))
            return self._extract_sender_role(getattr(raw, "sender", None))
        except Exception:
            return ""

    def _file_name_from_url(self, url: str) -> str:
        try:
            parsed = urlparse(str(url or ""))
            return Path(unquote(parsed.path)).name
        except Exception:
            return ""

    def _normalize_local_file_path(self, path: str) -> str:
        path = str(path or "")
        if path.startswith("file://"):
            path = path[7:]
            if os.name == "nt" and len(path) > 2 and path[0] == "/" and path[2] == ":":
                path = path[1:]
        return path

    def _get_file_component_name(self, component: File) -> str:
        file_path = self._normalize_local_file_path(
            getattr(component, "file_", None) or ""
        )
        file_url = getattr(component, "url", None) or ""
        return (
            getattr(component, "name", None)
            or Path(file_path).name
            or self._file_name_from_url(file_url)
            or "未知文件"
        )

    async def _read_image_component_bytes(self, component: Image) -> tuple[bytes, str]:
        source_ref = (
            getattr(component, "url", None) or getattr(component, "file", None) or ""
        )
        try:
            local_path = await component.convert_to_file_path()
            local_path = self._normalize_local_file_path(local_path)
            if local_path and os.path.exists(local_path):
                size = os.path.getsize(local_path)
                if size <= self.MAX_IMAGE_SOURCE_BYTES:
                    return Path(local_path).read_bytes(), source_ref or local_path
                logger.warning(f"AngelHeart: 图片文件过大，跳过缓存: {local_path}")
        except Exception as e:
            logger.debug(f"AngelHeart: convert_to_file_path 读取图片失败: {e}")

        try:
            base64_data = await component.convert_to_base64()
            if base64_data:
                encoded = base64_data.removeprefix("base64://")
                return base64.b64decode(encoded), source_ref
        except Exception as e:
            logger.debug(f"AngelHeart: convert_to_base64 读取图片失败: {e}")

        return b"", source_ref

    async def _build_cached_image_item(
        self, chat_id: str, component: Image
    ) -> dict | None:
        raw_bytes, source_ref = await self._read_image_component_bytes(component)
        if not raw_bytes:
            return None

        image_cache = self.context.conversation_ledger.image_cache
        dhash = await image_cache.put(chat_id, raw_bytes)
        if dhash:
            cache_path = str(image_cache.get_cached_path(chat_id, dhash))
            return {
                "type": "image_url",
                "image_url": {"url": cache_path},
                "cache_path": cache_path,
                "cache_dhash": dhash,
                "local_file_path": cache_path,
                "original_url": cache_path,
                "original_file_url": cache_path,
                "source_url": source_ref,
            }

        encoded = base64.b64encode(raw_bytes).decode("utf-8")
        data_url = f"data:image/jpeg;base64,{encoded}"
        return {
            "type": "image_url",
            "image_url": {"url": data_url},
            "original_url": data_url,
            "original_file_url": data_url,
            "source_url": source_ref,
        }

    async def _resolve_file_component_path(self, component: File) -> str:
        file_path = self._normalize_local_file_path(
            getattr(component, "file_", None) or ""
        )
        if file_path and os.path.exists(file_path):
            return os.path.abspath(file_path)

        try:
            resolved = await component.get_file()
            resolved = self._normalize_local_file_path(resolved)
            if resolved and os.path.exists(resolved):
                return os.path.abspath(resolved)
        except Exception as e:
            logger.debug(f"AngelHeart: get_file() 获取文件失败: {e}")

        return ""

    async def _build_cached_file_text_item(self, chat_id: str, component: File) -> dict:
        name = self._get_file_component_name(component)
        ext = Path(name).suffix.lower()
        if ext not in self.SUPPORTED_TEXT_FILE_EXTENSIONS:
            logger.debug(
                f"AngelHeart[{chat_id}]: 不支持的文件类型 {ext}，已跳过: {name}"
            )
            return {"type": "text", "text": f"[不支持的文件类型: {name}]"}

        local_path = await self._resolve_file_component_path(component)
        if not local_path:
            return {"type": "text", "text": f"[文件已失效: {name}]"}

        try:
            size = os.path.getsize(local_path)
        except OSError:
            return {"type": "text", "text": f"[文件已失效: {name}]"}

        if size > self.MAX_TEXT_FILE_BYTES:
            logger.debug(
                f"AngelHeart[{chat_id}]: 文本文件过大({size}bytes)，已跳过: {name}"
            )
            return {"type": "text", "text": f"[文件过大，不支持: {name}]"}

        cached_path = await self.context.conversation_ledger.image_cache.put_text_file(
            chat_id,
            local_path,
            name,
            max_bytes=self.MAX_TEXT_FILE_BYTES,
        )
        if not cached_path:
            return {"type": "text", "text": f"[文件缓存失败: {name}]"}

        try:
            content = cached_path.read_text(encoding="utf-8", errors="replace")
            return {
                "type": "text",
                "text": f"[文件: {name}]\n{content}",
                "cache_path": str(cached_path),
                "file_name": name,
            }
        except Exception as e:
            logger.debug(f"AngelHeart[{chat_id}]: 读取缓存文件内容失败: {e}")
            return {
                "type": "text",
                "text": f"[文件读取失败: {name}]",
                "cache_path": str(cached_path),
                "file_name": name,
            }

    async def cache_message(self, chat_id: str, event: AstrMessageEvent):
        """
        前台职责：缓存消息，并在入库时对正文做一次命中判定。

        Args:
            chat_id (str): 会话ID。
            event (AstrMessageEvent): 消息事件对象。
        """
        # 1. 展示正文：Plain + @显示名 + 文件名；匹配正文：只取 Plain
        outline = event.get_message_outline()
        message_chain = event.get_messages() or []
        body_text = extract_plain_body_from_components(message_chain)
        text_parts = []
        for component in message_chain:
            if isinstance(component, Plain) and component.text:
                text_parts.append(component.text)
            elif isinstance(component, At):
                # @消息的显示名也是消息内容的一部分，人类看到的就是 "@昵称"
                name = (
                    getattr(component, "name", None)
                    or getattr(component, "display", None)
                    or ""
                )
                if name:
                    # 补空格，避免昵称和正文粘成一段看不出边界
                    text_parts.append(f"@{name} ")
            elif isinstance(component, File):
                file_name = self._get_file_component_name(component)
                if file_name:
                    text_parts.append(f"[文件: {file_name}]")
        text_content = "".join(text_parts).strip()
        if not text_content:
            # 展示兜底仍可用 outline；关键词匹配绝不回退 outline
            text_content = outline if outline and outline.strip() else ""

        logger.debug(
            f"AngelHeart[{chat_id}]: 缓存消息，展示正文: '{text_content}', 匹配正文: '{body_text}'"
        )

        # 2. 构建标准多模态 content 列表
        content_list = []
        if text_content:
            content_list.append({"type": "text", "text": text_content})

        # 3. 处理图片与文件组件。
        # 未接管上下文的会话只记文本占位：图片下载与转述是主要开销，缓存还会在
        # URL 过期后变成喂给模型的失效内容，而这份历史本来也没有重写消费方。
        collect_media = self._collect_media(chat_id)
        for component in message_chain:
            if isinstance(component, Image):
                if not collect_media:
                    # outline 对纯图片消息本身就是「[图片]」，别重复追加
                    if "[图片]" not in text_content:
                        content_list.append({"type": "text", "text": "[图片]"})
                    continue
                try:
                    item = await self._build_cached_image_item(chat_id, component)
                    if item:
                        content_list.append(item)
                    else:
                        content_list.append({"type": "text", "text": "[图片处理失败]"})
                except Exception as e:
                    original_url = component.url or component.file or "未知URL"
                    logger.debug(
                        f"AngelHeart[{chat_id}]: 图片处理跳过，URL: {original_url}, 原因: {str(e)[:100]}"
                    )

            elif isinstance(component, File):
                if not collect_media:
                    # 只留文件名，不读文件正文：正文要下载并缓存拷贝，正是这里要省的
                    continue
                try:
                    content_list.append(
                        await self._build_cached_file_text_item(chat_id, component)
                    )
                except Exception as e:
                    logger.debug(f"AngelHeart[{chat_id}]: File 组件处理异常: {e}")
                    content_list.append(
                        {
                            "type": "text",
                            "text": f"[文件处理异常: {getattr(component, 'name', '')}]",
                        }
                    )

        # 4. 如果没有内容，创建一个空文本
        if not content_list:
            content_list.append({"type": "text", "text": ""})

        # 5. 构建完整的消息字典
        source_message_id = self._get_event_message_id(event)

        # 检测是否为@自己的消息（引用自己消息也算点名，与 main._should_process 口径一致）
        is_at_self = False
        try:
            self_id = str(event.get_self_id())
            for component in message_chain:
                if isinstance(component, At) and str(component.qq) == self_id:
                    is_at_self = True
                    break
                # 引用自己发的消息视为点名（QQ 上比 @ 更常用的召唤方式）
                if (
                    isinstance(component, Reply)
                    and str(component.sender_id or "") == self_id
                ):
                    is_at_self = True
                    break
                # 兼容非 strict At 类型
                qq = getattr(component, "qq", None)
                cls_name = component.__class__.__name__
                if (
                    qq is not None
                    and str(qq) == self_id
                    and ("At" in cls_name or "at" in cls_name.lower())
                ):
                    is_at_self = True
                    break
        except Exception:
            pass

        metadata = build_message_metadata(
            body_text=body_text,
            alias_phrases=parse_pipe_phrases(
                getattr(self.config_manager.for_chat(chat_id), "alias", "")
            ),
            focus_phrases=parse_space_phrases(
                getattr(self.config_manager.for_chat(chat_id), "focus_instructions", "")
            ),
            is_at_self=is_at_self,
        )
        # 给当前事件挂一份，供调度点名立刻读取，避免再扫 outline
        try:
            if hasattr(event, "set_extra"):
                event.set_extra("angelheart_message_metadata", metadata)
                event.set_extra("angelheart_body_text", body_text)
        except Exception:
            pass

        new_message = {
            "role": "user",
            "echo_eligible": bool(body_text.strip())
            and all(
                isinstance(component, (Plain, Reply)) for component in message_chain
            ),
            # 纯文字判定（第三种离场应答用）：组件全是文字，没有引用、没有 @、没有图片表情。
            # 与 echo_eligible 的区别是这里连 Reply 也不放行——要求字面意义上的纯文字。
            "lone_eligible": bool(body_text.strip())
            and all(isinstance(component, Plain) for component in message_chain),
            "content": content_list,  # 标准多模态列表
            "sender_id": event.get_sender_id(),
            "sender_name": self._normalize_sender_name(
                event.get_sender_id(),
                event.get_sender_name(),
            ),
            "sender_role": self._extract_event_sender_role(event),
            # 当前消息 ID：用于精确定位 ledger 边界并排除请求中的重复当前消息
            "source_message_id": source_message_id,
            "is_at_self": is_at_self,
            "metadata": metadata,
            "timestamp": (
                event.get_timestamp()
                if hasattr(event, "get_timestamp") and event.get_timestamp()
                else time.time()
            ),
        }
        # 只保存上游显式引用的 ID，不下载被引用的图片、不递归展开引用链。
        reply_components = [
            component for component in message_chain if isinstance(component, Reply)
        ]
        reply_targets = normalize_reply_targets(
            [getattr(component, "id", None) for component in reply_components]
        )
        if reply_targets:
            new_message["reply_to_message_ids"] = reply_targets
            # 被引用的消息模型不一定能按 ID 找到（引用助理自己的话：助理消息不渲染
            # 编号；或目标早于上下文、之后被整理掉），总是存一行摘要；目标在最终
            # 上下文里可按 ID 找到时，请求重建再把它去掉（prune_visible_quote_excerpts）。
            excerpts = {}
            for component in reply_components:
                target = normalize_reference_id(getattr(component, "id", None))
                if not target or target not in reply_targets or target in excerpts:
                    continue
                excerpt = build_quote_excerpt(
                    getattr(component, "sender_nickname", ""),
                    getattr(component, "message_str", ""),
                    has_other_content=bool(getattr(component, "chain", None)),
                )
                if excerpt:
                    excerpts[target] = excerpt
            if excerpts:
                new_message["reply_quote_excerpts"] = excerpts
        # 6. 将消息添加到 Ledger。上下文清理由压缩策略统一控制，不再因离场状态触发。
        self.context.conversation_ledger.add_message(chat_id, new_message)

        # 7. 登记来源（供 WebUI 认群）：群聊取群名，私聊取发送者昵称，均为上游同步字段。
        self._record_chat_source(chat_id, event)

    def _record_chat_source(self, chat_id: str, event) -> None:
        """登记来源显示名，供绑定页认群。

        显示名全部取上游同步字段，不走异步 API：
        - 群聊：event.message_obj.group.group_name（aiocqhttp 已从 OneBot 事件填入）
        - 私聊：event.message_obj.sender.nickname
        """
        store = self.chat_sources
        if store is None:
            return
        try:
            message_obj = getattr(event, "message_obj", None)
            display_name = ""
            kind = "unknown"
            group = getattr(message_obj, "group", None) if message_obj else None
            if group is not None and getattr(group, "group_id", None):
                kind = "group"
                display_name = str(getattr(group, "group_name", "") or "")
            else:
                sender = getattr(message_obj, "sender", None) if message_obj else None
                if sender is not None and getattr(sender, "user_id", None):
                    kind = "private"
                    display_name = str(getattr(sender, "nickname", "") or "")
            store.record(chat_id, display_name, kind)
        except Exception as e:
            logger.debug(f"AngelHeart[{chat_id}]: 来源登记失败: {e}")

    def _interrupt_running_agent(self, chat_id: str, event) -> int:
        """打断该会话正在跑的 agent 执行。

        闭嘴不能只终止入站事件：已经生成中的执行还会继续调工具、继续烧模型。
        框架的 active_event_registry 给每个执行留了停止回调，这里按会话发起
        停止请求，工具循环会在下一个检查点抛 _ToolExecutionInterrupted 退出。
        当前事件本身排除在外，它由调用方自己 stop_event 收尾。
        """
        try:
            from astrbot.core.utils.active_event_registry import active_event_registry
        except ImportError:
            logger.debug(
                f"AngelHeart[{chat_id}]: 框架无 active_event_registry，跳过打断进行中的执行。"
            )
            return 0

        try:
            stopped = active_event_registry.request_agent_stop_all(
                chat_id, exclude=event
            )
        except (AttributeError, TypeError) as e:
            logger.warning(f"AngelHeart[{chat_id}]: 打断进行中的执行失败: {e}")
            return 0

        if stopped:
            logger.info(
                f"AngelHeart[{chat_id}]: 已请求打断 {stopped} 个进行中的 agent 执行。"
            )
        return stopped

    async def handle_event(self, event: AstrMessageEvent):
        """
        处理新消息事件 - 集成4状态机制重构版
        根据状态系统智能分流：不在场→缓存，混脸熟→直接回复，被呼唤/观测期→秘书分析
        """
        chat_id = event.unified_msg_origin
        current_time = time.time()
        message_content = event.get_message_outline()

        try:
            self._ensure_message_id(event)

            # 优先进行超时检查
            await self._check_and_handle_timeout(chat_id, current_time)

            # 1. 基本合法性检查 (最高优先级)
            if not message_content.strip():
                logger.debug(f"AngelHeart[{chat_id}]: 空消息，跳过处理")
                return

            # 2. 闭嘴状态检查
            muted = (
                chat_id in self.context.silenced_until
                and current_time < self.context.silenced_until[chat_id]
            )
            unmuted_now = False
            cm = self.config_manager.for_chat(chat_id)
            if muted:
                speak_words_str = cm.speak_words
                if speak_words_str:
                    speak_words = [
                        word.strip()
                        for word in speak_words_str.split("|")
                        if word.strip()
                    ]
                    for word in speak_words:
                        if word in message_content:
                            self.context.silenced_until.pop(chat_id, None)
                            logger.info(
                                f"AngelHeart[{chat_id}]: 检测到张嘴词 '{word}'，解除闭嘴模式。"
                            )
                            unmuted_now = True
                            muted = False
                            break
                if muted:
                    remaining = self.context.silenced_until[chat_id] - current_time
                    logger.info(
                        f"AngelHeart[{chat_id}]: 处于闭嘴状态 (剩余 {remaining:.1f} 秒)，事件已终止。"
                    )
                    self._interrupt_running_agent(chat_id, event)
                    await self.context.debounce_manager.clear_chat(
                        chat_id, reason="silenced"
                    )
                    event.stop_event()
                    return

            # 3. 掌嘴词检测
            if not unmuted_now:
                slap_words_str = cm.slap_words
                if slap_words_str:
                    slap_words = [
                        word.strip()
                        for word in slap_words_str.split("|")
                        if word.strip()
                    ]
                    for word in slap_words:
                        if word in message_content:
                            silence_duration = cm.silence_duration
                            self.context.silenced_until[chat_id] = (
                                current_time + silence_duration
                            )
                            logger.info(
                                f"AngelHeart[{chat_id}]: 检测到掌嘴词 '{word}'，启动闭嘴模式 {silence_duration} 秒，事件已终止。"
                            )
                            self._interrupt_running_agent(chat_id, event)
                            await self.context.debounce_manager.clear_chat(
                                chat_id, reason="slap_words"
                            )
                            event.stop_event()
                            return

            # 4. 【核心】缓存消息
            await self.cache_message(chat_id, event)

            if event.get_extra("angelheart_blocked_by_provider_wake_prefix", False):
                logger.debug(
                    f"AngelHeart[{chat_id}]: 事件未命中额外聊天唤醒前缀，已缓存但跳过秘书分析。"
                )
                if cm.block_unapproved_wake_non_command:
                    logger.debug(
                        f"AngelHeart[{chat_id}]: 已启用未批准非命令消息阻断，停止后续主 LLM 处理。"
                    )
                    event.stop_event()
                return

            # 私聊由主框架直接响应，这里只负责缓存，不走秘书/双防抖链路
            # 根因：AstrBot 无法在子代理中注入消息，私聊忙碌时只能队列
            if self._is_private_chat(chat_id):
                logger.debug(
                    f"AngelHeart[{chat_id}]: 私聊消息已缓存，跳过秘书与双防抖，等待主框架队列/直接响应。"
                )
                # 私聊摘要后台跑，不阻塞前台返回；同会话只保留一个已登记任务。
                try:
                    if self.context.conversation_ledger._should_compress(chat_id):
                        self._schedule_private_compression(chat_id)
                except Exception as e:
                    logger.warning(f"AngelHeart[{chat_id}]: 调度私聊摘要失败: {e}")
                return

            # 5. 群聊：双防抖（目的）+ 扣押事件（实现）
            await self._schedule_group_debounce(event)

        except Exception as e:
            logger.error(f"AngelHeart[{chat_id}]: 前台事件处理异常: {e}", exc_info=True)
            # 发生异常时，终止事件传播
            event.stop_event()

    async def _schedule_group_debounce(self, event: AstrMessageEvent):
        """群聊双防抖调度：账本自管，等待挂在事件上。"""
        chat_id = event.unified_msg_origin
        sender_id = str(event.get_sender_id() or "")
        message_id = self._ensure_message_id(event)

        # 在场超时检查（离场）
        await self._check_and_handle_timeout(chat_id, time.time())

        is_wake = self.status_checker.is_event_wake(event)
        is_present = self.context.is_present(chat_id)
        cm = self.config_manager.for_chat(chat_id)
        # 入场门槛：开启「仅点名入场」时只有点名消息能进场；关闭时任何消息都进场处理
        can_enter = is_wake or not cm.enter_on_mention_only
        leave_reply_trigger = ""
        if not can_enter and not is_present:
            leave_reply_trigger = self.status_checker.get_leave_reply_trigger(
                chat_id, message_id=message_id
            )

        # 离场进场：先标记进场，再进入助理防抖
        if can_enter and not is_present:
            # 入场整理：按上下文预算保留最近一段正文，工具链一律不进。
            # 不传 keep_from_timestamp——传「最后一条的时间戳」等于只留当前这一条，
            # 会把账本清空，后面的补种又因互斥标记跳过，结果永远是空账本。
            try:
                self.context.conversation_ledger.organize_on_group_enter(chat_id)
            except Exception as e:
                logger.warning(f"AngelHeart[{chat_id}]: 入场整理失败: {e}")

            await self.context.transition_to_status(
                chat_id,
                AngelHeartStatus.OBSERVATION,
                "离场唤醒，进入在场",
            )
            is_present = True

        ticket = await self.context.debounce_manager.schedule(
            chat_id=chat_id,
            event=event,
            sender_id=sender_id,
            message_id=message_id,
            is_wake=is_wake,
            is_present=is_present,
            leave_reply_trigger=leave_reply_trigger,
        )

        if ticket is None:
            # 只入库，不激活
            logger.debug(
                f"AngelHeart[{chat_id}]: 消息仅入库，不激活事件 "
                f"(wake={is_wake}, present={is_present}, sender={sender_id})"
            )
            event.stop_event()
            return

        result = await ticket
        if result == KILL:
            logger.debug(f"AngelHeart[{chat_id}]: 防抖旧事件被替换，停止当前事件")
            result_obj = event.get_result()
            if result_obj:
                result_obj.chain = []
            event.stop_event()
            return

        if result != PROCESS:
            logger.warning(f"AngelHeart[{chat_id}]: 未知防抖结果 '{result}'，停止事件")
            event.stop_event()
            return

        # 激活：重建上下文后进入秘书/主脑
        try:
            await self._activate_group_event(event)
        except Exception:
            await self._finish_secretary_dispatch(
                event,
                chat_id,
                cooldown_seconds=0.0,
                reason="activation_error",
            )
            raise

    async def _activate_group_event(self, event: AstrMessageEvent):
        """防抖到期后激活事件：重建上下文，再请求。"""
        chat_id = event.unified_msg_origin
        logger.debug(
            f"AngelHeart[{chat_id}]: 巡检放行后激活 "
            f"(kind={self.context.debounce_manager.get_debounce_kind(event)}, "
            f"must_reply={self.context.debounce_manager.get_must_reply(event)})"
        )

        # 激活时重建上下文
        await self._ensure_minimum_context(chat_id, event)

        # 登记工作账本：本事件对应一套活
        try:
            work_id = self._ensure_message_id(event)
            trigger_message_id = ""
            trigger_summary = ""
            try:
                if hasattr(event, "get_extra"):
                    trigger_message_id = (
                        self.context.debounce_manager.get_end_message_id(event)
                    )
            except Exception:
                trigger_message_id = ""
            if not trigger_message_id:
                trigger_message_id = work_id
            try:
                trigger_summary = (event.get_message_outline() or "").strip()
            except Exception:
                trigger_summary = ""
            if len(trigger_summary) > 80:
                trigger_summary = trigger_summary[:80] + "…"
            kind = self.context.debounce_manager.get_debounce_kind(event) or "assistant"
            self.context.work_ledger.start_work(
                chat_id=chat_id,
                work_id=work_id,
                trigger_message_id=trigger_message_id,
                trigger_summary=trigger_summary or "群聊应答",
                kind=kind,
            )
            if hasattr(event, "set_extra"):
                event.set_extra("angelheart_work_id", work_id)
        except Exception as e:
            logger.warning(f"AngelHeart[{chat_id}]: 登记工作账本失败: {e}")

        # 一事件一子代理：激活后直接进入秘书决策。
        # 不再用旧单槽扣押队列收集消息；并发由多个被放行事件自然形成。
        await self._call_secretary_and_execute(event, chat_id)

    def _schedule_private_compression(self, chat_id: str) -> None:
        """登记私聊摘要后台任务；同会话已有任务时不重复创建。"""
        current = self._private_compression_tasks.get(chat_id)
        if current and not current.done():
            return

        task = asyncio.create_task(self._maybe_private_llm_compress(chat_id))
        self._private_compression_tasks[chat_id] = task

        def _done(done_task: asyncio.Task) -> None:
            if self._private_compression_tasks.get(chat_id) is done_task:
                self._private_compression_tasks.pop(chat_id, None)
            try:
                done_task.result()
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.error(
                    f"AngelHeart[{chat_id}]: 私聊摘要后台任务异常: {e}",
                    exc_info=True,
                )

        task.add_done_callback(_done)

    async def cleanup_background_tasks(self) -> None:
        """取消并等待前台创建的全部后台任务退出。"""
        tasks = list(self._private_compression_tasks.values())
        self._private_compression_tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _maybe_private_llm_compress(self, chat_id: str):
        """私聊主动 LLM 摘要压缩。"""
        ledger = self.context.conversation_ledger
        if not ledger._should_compress(chat_id):
            return

        analyzer_model = self.config_manager.analyzer_model
        if not analyzer_model:
            # 无分析模型时安全规则回退
            ledger.organize_context(chat_id, mode="private_fallback")
            return

        provider = None
        try:
            provider = self.astr_context.get_provider_by_id(analyzer_model)
        except Exception:
            provider = None
        if not provider:
            ledger.organize_context(chat_id, mode="private_fallback")
            return

        async def _text_chat(prompt: str) -> str:
            # 超时/取消遵循上游 Provider 配置；异常向外抛给 ledger，触发规则摘要回退。
            token = await provider.text_chat(prompt=prompt)
            return (token.completion_text or "").strip()

        await ledger.maybe_llm_compress_private(chat_id, _text_chat)

    async def _check_and_handle_timeout(self, chat_id: str, current_time: float):
        """检查并处理在场超时 → 离场"""
        try:
            current_status = self.context.get_chat_status(chat_id)
            if current_status not in (
                AngelHeartStatus.OBSERVATION,
                AngelHeartStatus.SUMMONED,
                AngelHeartStatus.GETTING_FAMILIAR,
            ):
                return

            status_start_time = (
                self.context.status_transition_manager.get_status_start_time(chat_id)
            )
            if status_start_time == 0:
                logger.warning(f"AngelHeart[{chat_id}]: 状态缺少开始时间，跳过超时检查")
                return

            timeout = self.config_manager.for_chat(chat_id).observation_timeout
            if current_time - status_start_time >= timeout:
                logger.info(f"AngelHeart[{chat_id}]: 在场超时({timeout}秒)，转为离场")
                await self.context.transition_to_status(
                    chat_id,
                    AngelHeartStatus.NOT_PRESENT,
                    f"在场超时({timeout}秒)自动离场",
                )
                await self.context.debounce_manager.clear_chat(
                    chat_id, reason="present_timeout"
                )

        except Exception as e:
            logger.error(f"AngelHeart[{chat_id}]: 超时检查异常: {e}", exc_info=True)

    async def _finish_secretary_dispatch(
        self,
        event: AstrMessageEvent,
        chat_id: str,
        *,
        cooldown_seconds: float,
        reason: str,
    ) -> bool:
        """按本事件的调度归属收口同会话秘书单飞。

        秘书单飞只覆盖判断阶段；放行助理后应立即调用并令 cooldown_seconds=0。
        助理休息由 DebounceManager.start_assistant_rest 在主脑调用点单独启动。
        """
        dispatch_id = ""
        if hasattr(event, "get_extra"):
            dispatch_id = str(
                event.get_extra("angelheart_secretary_dispatch_id", "") or ""
            )
        if not dispatch_id:
            return False
        return await self.context.debounce_manager.finish_secretary_dispatch(
            chat_id,
            dispatch_id,
            cooldown_seconds=cooldown_seconds,
            reason=reason,
        )

    async def _call_secretary_and_execute(self, event: AstrMessageEvent, chat_id: str):
        """
        调用秘书并执行决策。

        群聊现行模型：
        - 防抖放行后的事件进入秘书决策
        - 同会话秘书单飞只保护“判断是否接话”
        - 秘书放行后立即释放单飞；助理生成/发送不再占用
        - 不能把后到消息注入已运行子代理
        """
        try:
            leave_reply_trigger = self.context.debounce_manager.get_leave_reply_trigger(
                event
            )
            if leave_reply_trigger:
                decision = await self.fishing_reply.generate_reply_strategy(
                    chat_id, event, leave_reply_trigger
                )
            else:
                decision = await self.secretary.handle_message_by_state(event)

            if decision and decision.should_reply:
                logger.info(
                    f"AngelHeart[{chat_id}]: 秘书决策 action=reply "
                    f"reason={decision.reply_strategy or '未说明'}"
                )
                self._record_last_decision(chat_id, True, decision.reply_strategy)
                await self._execute_secretary_decision(decision, event, chat_id)
                return

            if decision:
                logger.info(
                    f"AngelHeart[{chat_id}]: 秘书决策 action=no_reply "
                    f"reason={decision.reply_strategy or '未说明'}"
                )
                self._record_last_decision(chat_id, False, decision.reply_strategy)
            else:
                logger.warning(
                    f"AngelHeart[{chat_id}]: 秘书决策 action=no_decision reason=analysis_failed"
                )
                self._record_last_decision(chat_id, False, "分析失败")

            if (
                event.is_at_or_wake_command
                and self.context.config_manager.for_chat(
                    chat_id
                ).block_unapproved_wake_non_command
            ):
                logger.debug(
                    f"AngelHeart[{chat_id}]: 上游唤醒聊天事件未获批准，已停止后续主 LLM 处理。"
                )
                event.stop_event()

            # 不回复：关闭本轮工作，避免账本一直 running
            try:
                work_id = ""
                if hasattr(event, "get_extra"):
                    work_id = str(event.get_extra("angelheart_work_id", "") or "")
                if not work_id:
                    work_id = self._get_event_message_id(event)
                reason = decision.reply_strategy if decision else "分析失败"
                self.context.work_ledger.complete_work(
                    chat_id,
                    work_id,
                    status="done",
                    result_summary=f"不回复：{reason}",
                    assistant_visible=False,
                )
            except Exception:
                pass
            try:
                self.context.conversation_ledger.flush_pending_cleanup(chat_id)
            except Exception:
                pass

            await self._finish_secretary_dispatch(
                event,
                chat_id,
                cooldown_seconds=0.0,
                reason="no_reply" if decision else "no_decision",
            )

            # 不回复时停止事件，避免继续进入主脑
            event.stop_event()
        except Exception as e:
            message_id = self._get_event_message_id(event)
            logger.error(
                f"AngelHeart[{chat_id}]: 调用秘书异常 (message_id={message_id}): {e}",
                exc_info=True,
            )
            try:
                self.context.work_ledger.complete_work(
                    chat_id,
                    message_id,
                    status="failed",
                    result_summary="秘书处理异常",
                    assistant_visible=False,
                )
            except Exception:
                pass
            await self._finish_secretary_dispatch(
                event,
                chat_id,
                cooldown_seconds=0.0,
                reason="secretary_error",
            )
            # 秘书兜底：秘书链路异常时放行，让主脑无脑处理，而不是 stop 导致不回复。
            # 秘书是"拦"的角色；秘书死了，助理应该照常干活，不能陪葬。
            event.is_at_or_wake_command = True
            logger.debug(f"AngelHeart[{chat_id}]: 秘书异常，放行主脑无脑处理")

    def _record_last_decision(
        self, chat_id: str, should_reply: bool, summary: str
    ) -> None:
        """记录该群最近一次秘书决策（供 WebUI 状态栏）；store 未注入或失败只 debug 不打断。"""
        if self.last_decisions is None:
            return
        try:
            self.last_decisions.record(chat_id, should_reply, summary)
        except Exception as e:
            logger.debug(f"AngelHeart[{chat_id}]: 记录最近决策失败: {e}")

    async def _execute_secretary_decision(
        self, decision, event: AstrMessageEvent, chat_id: str
    ):
        """
        执行秘书的决策

        Args:
            decision: 秘书的决策对象
            event: 消息事件
            chat_id: 会话ID
        """
        try:
            frozen_context = self._get_decision_context_for_rewrite(chat_id, event)
            if not frozen_context:
                raise RuntimeError("秘书决策上下文缺失")
            recent_dialogue, historical_context, boundary_ts = frozen_context

            await self._process_decision_result(
                decision,
                recent_dialogue,
                historical_context,
                boundary_ts,
                event,
                chat_id,
            )
        except Exception as e:
            logger.error(f"AngelHeart[{chat_id}]: 执行秘书决策异常: {e}", exc_info=True)
            raise

    async def _process_decision_result(
        self, decision, recent_dialogue, historical_context, boundary_ts, event, chat_id
    ):
        """处理决策结果 - 复用秘书的逻辑"""
        if decision and decision.should_reply:
            logger.debug(
                f"AngelHeart[{chat_id}]: 执行秘书决策 action=reply "
                f"reason={decision.reply_strategy or '未说明'}"
            )

            # 旁路上下文：聊天记录 + 决策 挂到本事件，供日志/下游钩子读
            # 不写会话共享缓存；主脑 req 临时注入仍只留工作账本
            from ..core.utils import json_serialize_context

            full_snapshot = historical_context + recent_dialogue
            try:
                event.angelheart_context = json_serialize_context(
                    full_snapshot, decision
                )
                logger.debug(
                    f"AngelHeart[{chat_id}]: 上下文已注入 event.angelheart_context"
                )
            except Exception as e:
                logger.error(f"AngelHeart[{chat_id}]: 注入上下文失败: {e}")
                event.angelheart_context = json.dumps(
                    {
                        "chat_records": [],
                        "secretary_decision": {
                            "should_reply": False,
                            "error": "注入失败",
                        },
                        "error": "注入失败",
                    },
                    ensure_ascii=False,
                )

            # 决策门闩：要回就唤醒主脑
            try:
                if hasattr(event, "set_extra"):
                    event.set_extra("angelheart_assistant_invoked", True)
                await self.context.debounce_manager.start_assistant_rest(
                    chat_id,
                    self.config_manager.for_chat(chat_id).waiting_time,
                    reason="assistant_invoked",
                )
            except Exception as e:
                logger.warning(f"AngelHeart[{chat_id}]: 启动助理休息失败: {e}")

            self._ensure_prompt_text_for_empty_at(event, chat_id)

            await self._maybe_poke_trigger_user(event, chat_id)

            event.is_at_or_wake_command = True
            logger.debug(f"AngelHeart[{chat_id}]: 已设置唤醒主脑标志")
            # 秘书判断结束即释放单飞；助理生成/发送不再占用。
            await self._finish_secretary_dispatch(
                event,
                chat_id,
                cooldown_seconds=0.0,
                reason="reply_handoff",
            )
            # 需要回复时，由主框架继续处理该事件（一事件一子代理）

    def _ensure_prompt_text_for_empty_at(
        self, event: AstrMessageEvent, chat_id: str
    ) -> None:
        """仅 @ 无正文时补上 @显示名，避免主脑被核心跳过（issue #79）。

        核心在「无 provider_request、message_str 为空、无媒体组件、无引用组件」时
        直接返回，既不请求 LLM 也不触发发送回调；AngelHeart 已在放行前登记
        running 工作，于是账本收不了口，assistant_busy 门闩会一直拦同会话的
        后续事件，直到 running_timeout 兜底。这里用与核心同口径的判断，把消息链里
        At 组件的显示名补回 message_str，只改 message_str，不动原始组件链。

        补的是这条消息本来就有的内容（人类看到的就是「@昵称」），不是合成占位串。
        """
        try:
            if (event.message_str or "").strip():
                return
            components = event.get_messages() or []
            if any(
                isinstance(comp, (Image, File, Reply))
                or type(comp).__name__ in _PROMPT_EXEMPT_COMPONENTS
                for comp in components
            ):
                return
            at_parts: List[str] = []
            for component in components:
                if not isinstance(component, At):
                    continue
                name = getattr(component, "name", None) or getattr(
                    component, "display", None
                )
                name = str(name).strip() if name else ""
                qq = str(getattr(component, "qq", "") or "").strip()
                if name:
                    at_parts.append(f"@{name}")
                elif qq:
                    at_parts.append(f"@{qq}")
        except Exception as e:
            logger.debug(f"AngelHeart[{chat_id}]: 补 @ 正文判断失败，跳过: {e}")
            return

        if not at_parts:
            return

        event.message_str = " ".join(at_parts)
        logger.debug(
            f"AngelHeart[{chat_id}]: 仅@无正文，补 message_str='{event.message_str}' 后放行主脑"
        )

    async def _ensure_minimum_context(self, chat_id: str, event: AstrMessageEvent):
        """冷启动补种：连续块过短时从历史库补充。

        调用时机：每次防抖到期激活事件、私聊重建上下文时都会进来，
        **不是只在进程首次启动**。所以函数自己要判断这次需不需要补。

        幂等：同一会话在本次进程生命周期内只补一次，靠 `_supplemented_chats`
        标记。账本是内存态，重启即丢，标记跟着清空，正好对应
        「重启失忆 → 重新补一次」，不需要额外失效逻辑。

        注意账本永远非空：当前轮消息在 `cache_message` 阶段就已入账，走到这里
        时至少有一条。所以判断条件是「当前块够不够厚」，不是「账本是否为空」。

        与入场整理互斥：两者都在建立上下文，同一事件里只能走一条。
        """
        # 已经补过就不再进判断，避免每次激活都重复评估
        if chat_id in self._supplemented_chats:
            return
        try:
            ledger = self.context.conversation_ledger

            try:
                if str(ledger.get_current_summary(chat_id) or "").strip():
                    logger.debug(
                        f"AngelHeart[{chat_id}]: 已有当前摘要，跳过补种（与整理互斥）"
                    )
                    return
            except Exception:
                pass

            current_messages = ledger.get_all_messages(chat_id)

            # 统计总消息数（包括图片等无文本消息）
            # 这里不会把历史条目算成「虚高的消息数」：上面已有 current_summary
            # 就直接 return 了，而有历史条目必有 current_summary（同一次整理一起
            # 写的），所以能走到这行时账本里没有任何历史条目。
            total_messages = len(current_messages)
            text_messages = [
                msg for msg in current_messages if self._has_text_content(msg)
            ]

            # 基于总消息数判断是否需要补充（不只是文本消息）
            if total_messages >= 7:
                logger.debug(
                    f"AngelHeart[{chat_id}]: 消息数量充足({total_messages} >= 7)，无需补充"
                )
                return

            # 固定获取19条历史消息（除了最新那条）
            logger.debug(
                f"AngelHeart[{chat_id}]: 当前有 {len(text_messages)} 条消息，开始获取历史消息"
            )
            supplement_messages = await self._fetch_database_history(chat_id, 19, event)
            if supplement_messages is None:
                # 拉取失败（网络/协议异常）：不打标记，下次激活还能重试。
                # 只有「确实查过、结果为空」才算这个群没有可补的历史。
                return

            if supplement_messages:
                # 按消息身份合并；无 ID 的重复发言按批内出现次数保留。
                # is_processed 已退役：冷启动补种直接进入当前连续块。
                messages_by_key = {}
                for batch in (supplement_messages, current_messages):
                    occurrences = Counter()
                    for msg in batch:
                        msg.pop("is_processed", None)
                        key = message_dedup_key(msg)
                        occurrences[key] += 1
                        occurrence = (
                            1 if msg.get("source_message_id") else occurrences[key]
                        )
                        messages_by_key[(key, occurrence)] = msg

                all_messages = sorted(
                    messages_by_key.values(), key=lambda m: m.get("timestamp", 0)
                )

                # 使用公共方法更新消息列表
                ledger.set_messages(chat_id, all_messages)

            # 走到这里说明本次评估过要不要补：拉到了就并进去了，没拉到也说明
            # 这个群没有可补的历史。两种情况都标记，避免后续每次激活重复试。
            self._supplemented_chats.add(chat_id)

        except Exception as e:
            logger.error(f"AngelHeart[{chat_id}]: 补充历史消息失败: {e}")

    def _has_text_content(self, message: Dict) -> bool:
        """检查消息是否包含文本内容"""
        content = message.get("content", "")
        if isinstance(content, str):
            return bool(content.strip())
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    text = item.get("text", "")
                    if text.strip():
                        return True
        return False

    async def _fetch_database_history(
        self, chat_id: str, needed_count: int, event: AstrMessageEvent
    ) -> List[Dict] | None:
        """优先从 QQ API 获取历史消息；失败则回退到 AstrBot 官方会话历史。

        返回 `None` 表示拉取过程出错（网络、协议、上游异常），调用方据此跳过
        补种标记，下次激活还能重试；返回空列表表示确实查过、没有历史。
        """
        try:
            if not self._is_group_chat(chat_id):
                logger.debug(
                    f"AngelHeart[{chat_id}]: 非群聊会话，直接从 AstrBot 官方会话历史补充"
                )
                return await self._fetch_astrbot_conversation_history(
                    chat_id, needed_count
                )

            converted_messages = await self._fetch_qq_history(
                chat_id, needed_count, event
            )
            if converted_messages:
                return converted_messages

            logger.debug(
                f"AngelHeart[{chat_id}]: QQ 历史获取为空或失败，回退到 AstrBot 官方会话历史"
            )
            return await self._fetch_astrbot_conversation_history(chat_id, needed_count)

        except Exception as e:
            logger.error(
                f"AngelHeart[{chat_id}]: 获取QQ API历史失败: {e}", exc_info=True
            )
            return None

    async def _fetch_qq_history(
        self, chat_id: str, needed_count: int, event: AstrMessageEvent
    ) -> List[Dict]:
        """从 QQ API 获取历史消息并转换为 AngelHeart 格式。"""
        # 解析群号
        group_id = self._extract_group_id(chat_id)

        # 获取bot实例
        bot = self._get_bot_instance(event)
        if not bot:
            logger.error(f"AngelHeart[{chat_id}]: 无法获取bot实例")
            return []

        raw_messages = await self._get_qq_history_direct(bot, group_id, needed_count)

        converted_messages = []
        for raw_msg in raw_messages:
            msg = self._convert_raw_qq_message_to_angelheart_format(raw_msg)
            if msg:
                converted_messages.append(msg)
        return converted_messages

    async def _fetch_astrbot_conversation_history(
        self, chat_id: str, needed_count: int
    ) -> List[Dict]:
        """从 AstrBot 官方 conversation history 回退补充历史消息。"""
        try:
            conv_mgr = getattr(self.astr_context, "conversation_manager", None)
            if not conv_mgr:
                logger.warning(
                    f"AngelHeart[{chat_id}]: AstrBot conversation_manager 不可用"
                )
                return []

            conversation_id = await conv_mgr.get_curr_conversation_id(chat_id)
            if not conversation_id:
                logger.debug(f"AngelHeart[{chat_id}]: 当前会话没有官方 conversation id")
                return []

            conversation = await conv_mgr.get_conversation(chat_id, conversation_id)
            if not conversation or not getattr(conversation, "history", None):
                logger.debug(f"AngelHeart[{chat_id}]: 官方 conversation history 为空")
                return []

            try:
                history_records = json.loads(conversation.history)
            except Exception as e:
                logger.warning(
                    f"AngelHeart[{chat_id}]: 解析官方 conversation history 失败: {e}"
                )
                return []

            if not isinstance(history_records, list) or not history_records:
                return []

            fallback_messages = self._convert_astrbot_history_to_angelheart_format(
                history_records,
                needed_count,
            )
            logger.debug(
                f"AngelHeart[{chat_id}]: 已从 AstrBot 官方会话历史回退补充 {len(fallback_messages)} 条消息"
            )
            return fallback_messages
        except Exception as e:
            logger.error(
                f"AngelHeart[{chat_id}]: 回退 AstrBot 官方会话历史失败: {e}",
                exc_info=True,
            )
            return []

    def _convert_astrbot_history_to_angelheart_format(
        self, history_records: List[Dict], needed_count: int
    ) -> List[Dict]:
        """将 AstrBot 官方 conversation history 转为 AngelHeart 内部消息格式。"""
        normalized_records = []
        for record in history_records:
            if not isinstance(record, dict):
                continue
            normalized_record = self._convert_astrbot_history_record(record)
            if normalized_record is not None:
                normalized_records.append(normalized_record)

        selected_records = []
        used_tokens = 0
        message_limit = min(needed_count, self.ASTRBOT_HISTORY_MESSAGE_LIMIT)

        for record in reversed(normalized_records):
            content = self._extract_text_from_astrbot_history_record(record)
            content_tokens = self._estimate_text_tokens(content)
            if used_tokens + content_tokens > self.ASTRBOT_HISTORY_TEXT_TOKEN_LIMIT:
                break

            selected_records.append(record)
            used_tokens += content_tokens

            if len(selected_records) >= message_limit:
                break

        selected_records.reverse()
        selected_records = retain_complete_history_blocks(
            normalized_records, selected_records
        )

        base_timestamp = time.time() - max(len(selected_records), 1)
        for index, message in enumerate(selected_records):
            message["timestamp"] = base_timestamp + index

        return selected_records

    def _convert_astrbot_history_record(self, record: Dict) -> Dict | None:
        role = record.get("role")
        if role == "user":
            content = self._extract_text_from_astrbot_history_record(record)
            if not content:
                return None
            return {
                "role": "user",
                "content": content,
                "sender_id": "history_user",
                "sender_name": "user",
                "source": "astrbot_conversation",
            }

        if role == "assistant":
            content = record.get("content", "")
            # 倒灌不带工具消息：assistant 的 tool_calls 去掉，只留可见文本；
            # 没有文本就整条跳过（工具结果在下面的 tool 分支一律丢弃）。
            normalized_content = serialize_content_parts(content)
            if isinstance(normalized_content, list):
                has_text = any(
                    isinstance(part, dict)
                    and part.get("type") == "text"
                    and str(part.get("text") or "").strip()
                    for part in normalized_content
                )
            else:
                has_text = bool(
                    isinstance(normalized_content, str)
                    and normalized_content.strip()
                )
            if not has_text:
                return None
            return {
                "role": "assistant",
                "content": normalized_content,
                "sender_id": "assistant",
                "sender_name": "assistant",
                "source": "astrbot_conversation",
            }

        if role == "tool":
            # 倒灌不要工具消息：工具回执一律跳过。
            return None

        return None

    def _estimate_text_tokens(self, text: str) -> int:
        """粗略估算文本 token 数，与总账压缩估算保持同一量级。"""
        if not isinstance(text, str) or not text:
            return 0
        chinese_chars = sum(1 for char in text if "\u4e00" <= char <= "\u9fff")
        other_chars = len(text) - chinese_chars
        return int(chinese_chars * 0.6 + other_chars * 0.3)

    def _extract_text_from_astrbot_history_record(self, record: Dict) -> str:
        """从 AstrBot 官方 history record 中提取可用文本。"""
        content = record.get("content", "")
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            text_parts = []
            for item in content:
                if isinstance(item, dict):
                    if item.get("type") == "text":
                        text = item.get("text") or item.get("content") or ""
                        if isinstance(text, str) and text.strip():
                            text_parts.append(text.strip())
                    elif isinstance(item.get("text"), str) and item.get("text").strip():
                        text_parts.append(item.get("text").strip())
                elif isinstance(item, str) and item.strip():
                    text_parts.append(item.strip())
            return " ".join(text_parts).strip()
        return ""

    async def _get_qq_history_direct(
        self, bot, group_id: str, count: int
    ) -> List[Dict]:
        """
        直接调用QQ API获取历史消息
        参考天使之眼的实现
        """
        try:
            # 调用get_group_msg_history API
            payloads = {
                "group_id": int(group_id),
                "message_seq": 0,  # 从最新开始
                "reverseOrder": True,  # 倒序获取（但实际返回仍是正序）
            }
            result = await bot.api.call_action("get_group_msg_history", **payloads)

            if not result or "messages" not in result:
                logger.warning(f"AngelHeart: API返回无效结果: {result}")
                return []

            messages = result.get("messages", [])
            logger.debug(f"AngelHeart: QQ API返回 {len(messages)} 条消息")

            # 返回所有消息，但去掉最新的一条（避免与当前消息重复）
            if len(messages) > 1:
                return messages[:-1]  # 去掉最新的一条
            else:
                return []

        except Exception as e:
            logger.debug(f"AngelHeart: 首次补历史调用QQ API失败（不影响主流程）: {e}")
            return []

    def _extract_group_id(self, chat_id: str) -> str:
        """从chat_id中提取群号"""
        # chat_id格式通常是 "default:GroupMessage:群号"
        parts = chat_id.split(":")
        return parts[-1] if len(parts) >= 3 else chat_id

    def _get_bot_instance(self, event: AstrMessageEvent):
        """从事件对象获取bot实例"""
        try:
            # 参考天使之眼的方式：从event.bot获取
            if hasattr(event, "bot"):
                return event.bot
            else:
                logger.error("AngelHeart: event对象中没有bot实例")
                return None
        except Exception as e:
            logger.error(f"AngelHeart: 获取bot实例失败: {e}")
            return None

    async def _maybe_poke_trigger_user(
        self, event: AstrMessageEvent, chat_id: str
    ) -> None:
        """决定回复时戳一下触发者，仅群聊生效。

        只在 aiocqhttp 群聊下真戳，其他平台自动跳过；
        失败只记 debug，不打断回复主流程。
        """
        try:
            cm = self.config_manager.for_chat(chat_id)
            if not cm.poke_on_reply_enabled:
                return
            if not self._is_group_chat(chat_id):
                return
            try:
                platform_name = str(event.get_platform_name() or "")
            except Exception:
                platform_name = ""
            if platform_name != "aiocqhttp":
                # 元数据可能被改名：真 aiocqhttp 事件按类型名放行，避免误杀。
                event_type = f"{type(event).__module__}.{type(event).__name__}".lower()
                if "aiocqhttp" not in event_type:
                    logger.debug(
                        f"AngelHeart[{chat_id}]: 非 aiocqhttp 平台，跳过戳触发者 "
                        f"(platform_name={platform_name!r}, "
                        f"event_type={type(event).__name__})."
                    )
                    return
                logger.debug(
                    f"AngelHeart[{chat_id}]: 平台名非 aiocqhttp "
                    f"(platform_name={platform_name!r})，但事件类型为真 aiocqhttp，放行。"
                )
            try:
                group_id = str(event.get_group_id() or "") or self._extract_group_id(
                    chat_id
                )
            except Exception:
                group_id = self._extract_group_id(chat_id)
            try:
                sender_id = str(event.get_sender_id() or "")
            except Exception:
                sender_id = ""
            if not sender_id:
                try:
                    raw_sender = getattr(
                        getattr(event, "message_obj", None), "sender", None
                    )
                    sender_id = str(getattr(raw_sender, "user_id", "") or "")
                except Exception:
                    sender_id = ""
            try:
                self_id = str(event.get_self_id() or "")
            except Exception:
                self_id = ""
            if not self_id:
                try:
                    self_id = str(
                        getattr(getattr(event, "message_obj", None), "self_id", "")
                        or ""
                    )
                except Exception:
                    self_id = ""
            if not group_id.isdigit() or not sender_id.isdigit():
                return
            if self_id and sender_id == self_id:
                return
            try:
                cooldown = int(cm.poke_on_reply_cooldown or 0)
            except (TypeError, ValueError):
                cooldown = 0
            now = time.time()
            if cooldown > 0:
                last = self._last_poke_time.get(chat_id, 0.0)
                if now - last < cooldown:
                    logger.debug(f"AngelHeart[{chat_id}]: 戳触发者冷却中，跳过。")
                    return
            bot = self._get_bot_instance(event)
            if bot is None or not hasattr(bot, "group_poke"):
                logger.debug(f"AngelHeart[{chat_id}]: bot 不支持 group_poke，跳过。")
                return
            await bot.group_poke(group_id=int(group_id), user_id=int(sender_id))
            self._last_poke_time[chat_id] = now
            logger.debug(f"AngelHeart[{chat_id}]: 已戳触发者 user_id={sender_id}。")
        except Exception as e:
            logger.debug(f"AngelHeart[{chat_id}]: 戳触发者失败（不影响回复）: {e}")

    def _convert_raw_qq_message_to_angelheart_format(self, raw_msg: Dict) -> Dict:
        """
        将QQ API返回的原始消息转换为天使之心格式
        完全参考天使之眼的format_unified_message逻辑
        """
        try:
            # 1. 获取发送者信息（天使之眼的方式）
            sender = raw_msg.get("sender", {})
            sender_id = str(sender.get("user_id", ""))

            # 2. 判断是否为机器人自己发送的消息
            # 直接对比 sender.user_id 和 self_id
            self_id = str(raw_msg.get("self_id", ""))
            is_self = str(sender_id) == self_id
            role = "assistant" if is_self else "user"
            sender_name = self._normalize_sender_name(
                sender_id,
                sender.get("card"),
                sender.get("nickname"),
            )
            if role == "assistant" and sender_name == self.BLANK_SENDER_NAME:
                sender_name = "assistant"

            # 3. 提取消息内容（只取文本，忽略图片等）
            content = self._extract_text_from_qq_message(raw_msg)

            if not content.strip():
                return None

            # 4. 获取时间戳
            timestamp = raw_msg.get("time", time.time())

            converted = {
                "role": role,
                "content": content,
                "sender_id": sender_id,
                "sender_name": sender_name,
                "sender_role": self._extract_sender_role(sender),
                "source_message_id": str(raw_msg.get("message_id", "") or ""),
                "timestamp": timestamp,
                "source": "qq_api",
            }
            chain = raw_msg.get("message")
            if isinstance(chain, list):
                targets = normalize_reply_targets(
                    [
                        part["data"].get("id")
                        for part in chain
                        if isinstance(part, dict)
                        and part.get("type") == "reply"
                        and isinstance(part.get("data"), dict)
                    ]
                )
                if targets:
                    converted["reply_to_message_ids"] = targets
            return converted

        except Exception as e:
            logger.warning(f"转换QQ消息格式失败: {e}")
            return None

    def _extract_text_from_qq_message(self, raw_msg: Dict) -> str:
        """
        从QQ API返回的原始消息中提取纯文本
        message字段是一个数组，每个元素有type和data
        """
        try:
            message_chain = raw_msg.get("message", [])
            if not isinstance(message_chain, list):
                return str(message_chain)

            text_parts = []
            for component in message_chain:
                if isinstance(component, dict):
                    comp_type = component.get("type", "")
                    data = component.get("data", {})

                    # 只处理文本组件
                    if comp_type == "text":
                        text_content = data.get("text", "")
                        if text_content:
                            text_parts.append(text_content)

            return "".join(text_parts).strip()

        except Exception as e:
            logger.warning(f"提取QQ消息文本失败: {e}")
            return ""

    @property
    def config_manager(self):
        return self._config_manager

    def filter_images_for_provider(
        self, chat_id: str, contexts: List[Dict], provider: Provider | None = None
    ) -> List[Dict]:
        """
        根据 Provider 的 modalities 配置过滤图片内容

        Args:
            chat_id: 聊天ID，用于获取会话默认 provider
            contexts: 消息上下文列表
            provider: 本次请求选中的聊天 provider

        Returns:
            过滤后的消息上下文列表
        """
        try:
            if provider is None:
                provider = self.astr_context.get_using_provider(chat_id)
            if not provider:
                logger.debug(
                    f"AngelHeart[{chat_id}]: 无法获取当前 provider，跳过图片过滤"
                )
                return contexts

            # 检查 provider 的 modalities 配置
            provider_config = provider.provider_config
            modalities = provider_config.get("modalities", None)

            if not modalities or not isinstance(modalities, list):
                logger.debug(
                    f"AngelHeart[{chat_id}]: Provider {provider_config.get('id', 'unknown')} 未声明 modalities，按兼容策略保留图片"
                )
                return contexts

            # 如果支持图片，直接返回
            if "image" in modalities:
                logger.debug(
                    f"AngelHeart[{chat_id}]: Provider {provider_config.get('id', 'unknown')} 支持图片，无需过滤"
                )
                return contexts

            # 不支持图片，需要过滤
            logger.debug(
                f"AngelHeart[{chat_id}]: Provider {provider_config.get('id', 'unknown')} 不支持图片，开始过滤图片内容"
            )

            filtered_contexts = []
            images_filtered_count = 0

            for msg in contexts:
                filtered_msg = copy.deepcopy(msg)  # 深拷贝避免修改原始数据

                if msg.get("role") == "user" and isinstance(
                    filtered_msg.get("content"), list
                ):
                    original_content = filtered_msg["content"]
                    filtered_content = []
                    has_image = False

                    for item in original_content:
                        # 只处理字典类型的组件，保留 Pydantic 模型对象（如 ThinkPart）
                        if isinstance(item, dict) and item.get("type") == "image_url":
                            has_image = True
                            images_filtered_count += 1
                            # 静默移除图片，不添加任何提示
                        else:
                            # 保留非图片的所有组件（文本、ThinkPart、文件等）
                            filtered_content.append(item)

                    filtered_msg["content"] = filtered_content

                    if has_image:
                        logger.debug(
                            f"AngelHeart[{chat_id}]: 已过滤用户消息中的图片内容"
                        )

                elif msg.get("role") == "assistant":
                    # assistant 历史必须保留 think / text / tool_calls 等结构，只移除图片。
                    content = filtered_msg.get("content", [])
                    if isinstance(content, list):
                        filtered_content = []
                        for item in content:
                            if (
                                isinstance(item, dict)
                                and item.get("type") == "image_url"
                            ):
                                images_filtered_count += 1
                                continue
                            filtered_content.append(item)
                        filtered_msg["content"] = filtered_content

                filtered_contexts.append(filtered_msg)

            if images_filtered_count > 0:
                logger.debug(
                    f"AngelHeart[{chat_id}]: 总共过滤了 {images_filtered_count} 个图片组件"
                )

            return filtered_contexts

        except Exception as e:
            logger.error(
                f"AngelHeart[{chat_id}]: 图片过滤时发生错误: {e}", exc_info=True
            )
            # 出错时返回原始上下文，避免破坏流程
            return contexts

    def _is_readable_image_ref(self, ref: str) -> bool:
        """轻量校验图片引用是否可读。

        仅本地路径做存在性与非空检查；data / http(s) / base64 交上游处理。
        """
        if not isinstance(ref, str) or not ref:
            return False
        if ref.startswith(("data:", "http://", "https://", "base64://")):
            return True

        path = ref
        if path.startswith("file://"):
            parsed = urlparse(path)
            path = unquote(parsed.path)
            if re.match(r"^/[A-Za-z]:", path):
                path = path[1:]

        try:
            stat = os.stat(path)
        except OSError:
            return False
        return stat.st_size > 0

    def _summarize_context_message(self, msg: Dict, limit: int = 120) -> str:
        """截取消息文本片段，用于日志追溯失效图片的来源。"""
        content = msg.get("content")
        if isinstance(content, str):
            return content[:limit]
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    text = item.get("text") or ""
                    if text:
                        return text[:limit]
        return "<无文本>"

    def _strip_invalid_context_images(
        self, chat_id: str, contexts: List[Dict]
    ) -> List[Dict]:
        """剔除本地文件已失效的图片块。

        Provider 对无法解析成 base64 的图片块会原样透传，只接受 base64 /
        http(s) 的上游会因此直接 400。这里在请求发出前把引用已失效的块摘掉，
        并记录引用、原始来源与来源消息摘要，便于追溯文件是被谁清掉的。
        """
        if not contexts:
            return contexts

        removed_count = 0
        result = []

        for msg in contexts:
            content = msg.get("content")
            if not isinstance(content, list):
                result.append(msg)
                continue

            kept = []
            for item in content:
                if isinstance(item, dict) and item.get("type") == "image_url":
                    ref = self._image_item_request_url(item)
                    if self._is_readable_image_ref(ref):
                        kept.append(item)
                        continue

                    removed_count += 1
                    logger.warning(
                        f"AngelHeart[{chat_id}]: 图片引用已失效，已从上下文剔除。"
                        f"引用={ref or '<空>'} "
                        f"原始来源={str(item.get('source_url', ''))[:120]} "
                        f"来源消息={self._summarize_context_message(msg)}"
                    )
                    continue
                kept.append(item)

            if len(kept) == len(content):
                result.append(msg)
                continue

            if not kept:
                kept = [{"type": "text", "text": "[图片已失效]"}]

            new_msg = dict(msg)
            new_msg["content"] = kept
            result.append(new_msg)

        if removed_count:
            logger.warning(
                f"AngelHeart[{chat_id}]: 本次请求共剔除 {removed_count} 个失效图片块。"
            )

        return result

    def _is_group_chat(self, chat_id: str) -> bool:
        """根据 unified_msg_origin 判断是否为群聊。"""
        parts = chat_id.split(":")
        return len(parts) >= 3 and parts[1] == "GroupMessage"

    def _is_private_chat(self, chat_id: str) -> bool:
        """根据 unified_msg_origin 判断是否为私聊。"""
        parts = chat_id.split(":")
        return len(parts) >= 3 and parts[1] == "FriendMessage"

    def _collect_media(self, chat_id: str) -> bool:
        """该会话是否下载并缓存图片、文件。

        只有接管上下文的会话才需要媒体原件：未接管时这些缓存没有消费方，
        下载与转述纯属开销，缓存还会在 URL 过期后变成喂给模型的失效内容。
        白名单同样算「没接管」——@ 唤醒的消息会绕过入口白名单检查直接进缓存，
        这里必须再挡一次。
        """
        if self.config_manager.whitelist_enabled:
            plain_id = chat_id.split(":")[-1]
            if plain_id not in {str(cid) for cid in self.config_manager.chat_ids}:
                return False
        if self._is_private_chat(chat_id):
            return bool(self.config_manager.takeover_private_chat_context)
        return bool(self.config_manager.group_chat_enhancement)

    def _get_conversation_data_from_ledger(
        self, chat_id: str, boundary_message_id: str = ""
    ):
        """从 ConversationLedger 取得截至边界消息的历史重写数据。"""
        historical_context, recent_dialogue, boundary_ts = partition_dialogue_raw(
            self.context.conversation_ledger, chat_id, boundary_message_id
        )
        return recent_dialogue, historical_context, boundary_ts

    def _get_decision_context_for_rewrite(self, chat_id: str, event: AstrMessageEvent):
        """
        主脑重写用的上下文：群聊必须等于秘书判断点，不得二次全量扩窗。
        秘书只看文字（压缩版），助理看完整（raw），同边界不扩窗。

        Returns:
            (recent_dialogue, historical_context, boundary_ts) 或 None（群聊无固化切片时）
        """
        if self._is_group_chat(chat_id):
            frozen = None
            try:
                if hasattr(event, "get_extra"):
                    frozen = event.get_extra("angelheart_decision_context", None)
            except Exception:
                frozen = None
            if not isinstance(frozen, dict):
                logger.debug(
                    f"AngelHeart[{chat_id}]: 群聊无固化决策上下文，跳过重写以免扩窗"
                )
                return None
            boundary_message_id = str(frozen.get("boundary_message_id", "") or "")
            # 兼容旧固化：若无 boundary_message_id，尝试从 recent 尾部推断
            if not boundary_message_id:
                try:
                    recent_fallback = frozen.get("recent_dialogue") or []
                    if recent_fallback:
                        boundary_message_id = str(
                            recent_fallback[-1].get("source_message_id", "") or ""
                        )
                except Exception:
                    boundary_message_id = ""
            # 群聊助理需要完整上下文：同边界用 raw 重算，保留工具链
            try:
                recent_ledger, historical_ledger, boundary_ts_ledger = (
                    self._get_conversation_data_from_ledger(
                        chat_id, boundary_message_id
                    )
                )
                # Ledger 为 Mock/空时回退到冻结切片，避免单测与异常路径断链
                ledger_has_data = bool(recent_ledger or historical_ledger)
                boundary_present = True
                if boundary_message_id:
                    boundary_present = any(
                        str(m.get("source_message_id", "") or "") == boundary_message_id
                        for m in (recent_ledger or [])
                    )
                if ledger_has_data and (not boundary_message_id or boundary_present):
                    return recent_ledger, historical_ledger, boundary_ts_ledger
                raise ValueError(
                    f"ledger empty or boundary missing ({boundary_message_id})"
                )
            except Exception as e:
                logger.debug(f"AngelHeart[{chat_id}]: 重算完整上下文回退秘书切片: {e}")
                recent = frozen.get("recent_dialogue") or []
                historical = frozen.get("historical_context") or []
                boundary_ts = frozen.get("boundary_ts", 0.0)
                if not recent and not historical:
                    return None
                return recent, historical, boundary_ts

        # 私聊：无秘书切片，按当前入站消息 ID 从账本截断。
        return self._get_conversation_data_from_ledger(
            chat_id, self._get_event_message_id(event)
        )

    def _split_recent_dialogue_at_current_message(
        self, recent_dialogue: List[Dict], current_message_id: str
    ) -> tuple[List[Dict], List[Dict]]:
        """按当前上游消息 ID 拆分上下文与本轮 prompt，当前消息绝不进入 contexts。"""
        if not current_message_id:
            return list(recent_dialogue), []

        context_messages = []
        current_messages = []
        for message in recent_dialogue:
            source_message_id = str(message.get("source_message_id", "") or "")
            if source_message_id == current_message_id:
                current_messages.append(message)
            else:
                context_messages.append(message)
        return context_messages, current_messages

    def _generate_final_prompt(
        self,
        recent_dialogue: List[Dict],
        decision: Any,
        alias: str,
    ) -> str:
        """生成聚焦指令"""
        return format_final_prompt(
            recent_dialogue,
            decision,
            alias,
            use_absolute_time=True,
        )

    def _is_valid_final_prompt(self, prompt: str) -> bool:
        """检查重建后的当前提示词是否有有效内容。"""
        return isinstance(prompt, str) and bool(prompt.strip())

    # ========== 引用目标接管 ==========

    def _host_settings(self, chat_id: str, group: str) -> Dict[str, Any]:
        """读取宿主会话级配置分组；不可用时返回空字典。

        宿主配置按会话档案生效，不能只检查默认配置。
        """
        try:
            host_config = self.astr_context.get_config(chat_id)
        except Exception:
            return {}
        try:
            value = host_config.get(group, {}) if host_config is not None else {}
        except Exception:
            return {}
        return value if isinstance(value, dict) else {}

    def _quote_target_platform_supported(self, event: Any) -> bool:
        """首版只接管 aiocqhttp；读取失败视为不支持。"""
        try:
            platform_name = event.get_platform_name()
        except Exception:
            return False
        return str(platform_name or "") == self.QUOTE_SUPPORTED_PLATFORM

    def _should_manage_quote_target(self, chat_id: str, event: Any) -> bool:
        """判断本轮是否由插件接管引用目标。

        条件：群聊、已启用群聊上下文重写、平台为 aiocqhttp、宿主会话流式
        输出关闭。不满足时不注入编号或指令。

        编号是上下文的一部分（和发送者 ID 一样），不设开关。
        """
        if not self._is_group_chat(chat_id):
            return False
        chat_config = self.config_manager.for_chat(chat_id)
        if not chat_config.group_chat_enhancement:
            return False
        if not self._quote_target_platform_supported(event):
            return False
        provider_settings = self._host_settings(chat_id, "provider_settings")
        if provider_settings.get("streaming_response", False) is True:
            return False
        return True

    def _parse_space_separated_phrases(self, raw: Any) -> List[str]:
        """解析空格分隔短语，去掉空项并去重保序。"""
        return parse_space_phrases(raw)

    def _extract_message_plain_text(self, message: Dict[str, Any] | None) -> str:
        """兼容旧调用：优先 metadata.body_text，否则退回 content 纯文本。"""
        if not isinstance(message, dict):
            return ""
        metadata = message.get("metadata")
        if isinstance(metadata, dict):
            body_text = metadata.get("body_text")
            if isinstance(body_text, str):
                return body_text
        return convert_content_to_string(message.get("content", ""))

    def _message_has_focus_hit(
        self, message: Dict[str, Any] | None, chat_id: str = ""
    ) -> bool:
        """读取入库时写好的焦点命中。"""
        if not isinstance(message, dict):
            return False
        metadata = message.get("metadata")
        if isinstance(metadata, dict) and "hits" in metadata:
            return metadata_has_hit(metadata, "focus")
        # 兼容旧消息：只回退到 body_text / 纯 content，不再扫昵称字段
        text = self._extract_message_plain_text(message)
        phrases = self._parse_space_separated_phrases(
            getattr(self.config_manager.for_chat(chat_id), "focus_instructions", "")
        )
        if not text or not phrases:
            return False
        normalized = text.casefold()
        return any(phrase.casefold() in normalized for phrase in phrases)

    def _matches_focus_instructions(self, texts: List[str]) -> bool:
        """兼容旧接口：对给定文本列表做焦点匹配。"""
        phrases = self._parse_space_separated_phrases(
            getattr(self.config_manager, "focus_instructions", "")
        )
        if not phrases:
            return False
        normalized_phrases = [phrase.casefold() for phrase in phrases]
        for text in texts:
            normalized = str(text or "").casefold()
            if not normalized:
                continue
            if any(phrase in normalized for phrase in normalized_phrases):
                return True
        return False

    def _build_reply_length_reminder(self, focus: bool, chat_id: str = "") -> str:
        """构建常规/焦点字数系统提醒。"""
        cm = self.config_manager.for_chat(chat_id)
        normal_limit = int(getattr(cm, "normal_reply_max_chars", 20) or 20)
        focus_limit = int(getattr(cm, "focus_reply_max_chars", 200) or 200)
        normal_limit = max(1, normal_limit)
        focus_limit = max(normal_limit, focus_limit)
        if focus:
            return (
                f"请认真回答：先给结论，再给必要依据，长度以 {focus_limit} 字左右为宜。"
                "确实需要时可以超出，重点是讲清楚，不要注水、不要重复。"
                "如果是分析的，不要正反面讲解，直接给出你认为的最佳结论，只给出必要的关键推理。"
            )
        return (
            f"回复尽量简短，通常一两句话、{normal_limit} 字左右即可说清。"
            "但如果问题复杂度高、三言两语说不清，或者用户明确要求多说一些，"
            "可以适度超出，以讲清楚为准。"
            "不要正反面讲解，直接给出你认为的最佳结论，不需要推理过程。"
        )

    def _build_temporary_reply_length_context(
        self,
        chat_id: str,
        recent_dialogue: List[Dict],
        prompt_recent_dialogue: List[Dict],
    ) -> Dict[str, Any] | None:
        """群聊回复时注入字数提醒；私聊不注入。"""
        if not self._is_group_chat(chat_id):
            return None

        candidate_messages = list(recent_dialogue or []) + list(
            prompt_recent_dialogue or []
        )
        focus = False
        for message in candidate_messages:
            if not isinstance(message, dict):
                continue
            if str(message.get("role", "") or "").lower() == "assistant":
                continue
            if self._message_has_focus_hit(message, chat_id):
                focus = True
                break

        reminder = self._build_reply_length_reminder(focus, chat_id)
        return {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": f"<system_reminder>\n{reminder}\n</system_reminder>",
                }
            ],
            "sender_id": "angelheart-reply-length",
            "sender_name": "回复长度",
            "timestamp": time.time(),
            "_no_save": True,
            "is_temporary_context": True,
            "chat_id": chat_id,
            "angelheart_focus": focus,
        }

    def _build_temporary_work_ledger_context(
        self, chat_id: str, event: AstrMessageEvent | None = None
    ) -> Dict[str, Any] | None:
        """构建不保存的工作账本临时提醒（第二人称）。"""
        try:
            work_id = ""
            if event is not None and hasattr(event, "get_extra"):
                work_id = str(event.get_extra("angelheart_work_id", "") or "")
            if not work_id and event is not None:
                work_id = self._get_event_message_id(event)
            text = self.context.work_ledger.format_for_assistant(
                chat_id, current_work_id=work_id
            )
        except Exception as e:
            logger.warning(f"AngelHeart[{chat_id}]: 构建工作账本提醒失败: {e}")
            return None

        if not text or not text.strip():
            return None

        return {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": f"<system_reminder>\n{text.strip()}\n</system_reminder>",
                }
            ],
            "sender_id": "angelheart-work-ledger",
            "sender_name": "工作账本",
            "timestamp": time.time(),
            "_no_save": True,
            "is_temporary_context": True,
            "chat_id": chat_id,
        }

    def _mark_processed_if_needed(
        self,
        chat_id: str,
        recent_dialogue: List[Dict],
        should_mark_processed: bool,
    ):
        """兼容旧接口：is_processed 已退役，空操作。"""
        return

    def _selected_chat_provider(self, event: AstrMessageEvent) -> Provider | None:
        """读取本次选中的聊天模型，无有效选择时由调用方使用会话默认。"""
        get_extra = getattr(event, "get_extra", None)
        selected = get_extra("selected_provider") if callable(get_extra) else None
        if isinstance(selected, str) and selected:
            provider = self.astr_context.get_provider_by_id(selected)
            if isinstance(provider, Provider):
                return provider
        return None

    def _provider_supports_images(
        self, chat_id: str, provider: Provider | None = None
    ) -> bool:
        """判断主模型是否支持图片输入。"""
        try:
            if provider is None:
                provider = self.astr_context.get_using_provider(chat_id)
            if not provider:
                return False
            provider_config = getattr(provider, "provider_config", {}) or {}
            modalities = provider_config.get("modalities", None)
            if not modalities or not isinstance(modalities, list):
                return True
            return "image" in modalities
        except Exception as e:
            logger.debug(f"AngelHeart[{chat_id}]: 判断 Provider 图片能力失败: {e}")
            return False

    def _should_preserve_current_image_urls(
        self, chat_id: str, provider: Provider | None = None
    ) -> bool:
        """主模型支持图片时，当前事件图片保持 AstrBot 原生传递。"""
        return self._provider_supports_images(chat_id, provider)

    def _build_contexts_with_processor(
        self,
        processor: "MessageProcessor",
        historical_context: List[Dict],
        recent_dialogue: List[Dict],
        chat_id: str,
        current_message_id: str,
        scene_hint: str | None = None,
        window_message_ids: set[str] | None = None,
    ) -> List[Dict]:
        """使用 MessageProcessor 构建上下文列表

        编号写在消息本身（quote_no），渲染抬头时自然带上，不需要额外映射。
        当前消息之前最近 ``RECENT_IMAGE_MESSAGE_LIMIT`` 条群友消息、以及本轮防抖窗口
        里的消息保留图片本体，更早的只留 ``[Image Ref n]`` 路径行，规则见该常量的注释。

        Args:
            window_message_ids: 本轮防抖窗口内消息的 ``source_message_id``。秘书是把
                这一批一起看过才决定回复的，窗口宽于七条时也不能让前面几条的图退化。
        """
        new_contexts = []
        if scene_hint:
            # 在最顶部添加场景说明消息，避免某些模型不允许第一条消息是助理
            new_contexts.append(
                {"role": "user", "content": [{"type": "text", "text": scene_hint}]}
            )

        def is_current(msg: Dict) -> bool:
            return bool(current_message_id) and (
                str(msg.get("source_message_id", "") or "") == current_message_id
            )

        # 从新往旧数群友消息；助理、工具记录不占名额，它们不带群友发的图
        keep_image_ids = set()
        for msg in reversed(recent_dialogue):
            if len(keep_image_ids) >= RECENT_IMAGE_MESSAGE_LIMIT:
                break
            if (
                not is_current(msg)
                and msg.get("role") == "user"
                and msg.get("sender_name") != "tool_result"
            ):
                keep_image_ids.add(id(msg))
        if window_message_ids:
            for msg in recent_dialogue:
                if (
                    not is_current(msg)
                    and str(msg.get("source_message_id", "") or "") in window_message_ids
                ):
                    keep_image_ids.add(id(msg))

        # 1) 历史消息（不编号）：摘要前缀，一律不带图片本体
        for msg in historical_context:
            processed_msg = processor.process_message(msg, keep_image_body=False)
            new_contexts.append(processed_msg)

        # 2) 最新消息（按当前消息 ID 过滤，避免与 req.prompt 对应的新消息重复）
        stripped = 0
        for msg in recent_dialogue:
            if is_current(msg):
                continue
            keep = id(msg) in keep_image_ids
            content = msg.get("content")
            if not keep and isinstance(content, list) and any(
                isinstance(item, dict) and item.get("type") == "image_url"
                for item in content
            ):
                stripped += 1
            new_contexts.append(processor.process_message(msg, keep_image_body=keep))

        if stripped:
            logger.debug(
                f"AngelHeart[{chat_id}]: {stripped} 条较早的带图消息只留路径行，"
                f"不带图片本体（保留最近 {RECENT_IMAGE_MESSAGE_LIMIT} 条群友消息与防抖窗口）"
            )
        return new_contexts

    def _debounce_window_message_ids(
        self, recent_dialogue: List[Dict], event: Any
    ) -> set[str]:
        """本轮防抖窗口（起点到终点）内消息的 ``source_message_id``；没有窗口返回空集。"""
        try:
            manager = self.context.debounce_manager
            start_id = str(manager.get_start_message_id(event) or "")
            end_id = str(manager.get_end_message_id(event) or "")
        except Exception:
            return set()
        if not start_id or not end_id:
            return set()

        ids = [str(msg.get("source_message_id", "") or "") for msg in recent_dialogue]
        if start_id not in ids or end_id not in ids:
            return set()
        start_idx = ids.index(start_id)
        end_idx = len(ids) - 1 - ids[::-1].index(end_id)
        if end_idx < start_idx:
            return set()
        return {sid for sid in ids[start_idx : end_idx + 1] if sid}

    def _is_gemini_protocol(self, chat_id: str) -> bool:
        """当前会话主模型是否走 Gemini 原生协议（google-genai 适配器）。"""
        try:
            provider = self.astr_context.get_using_provider(chat_id)
        except Exception:
            return False
        if provider is None:
            return False
        provider_config = getattr(provider, "provider_config", None) or {}
        return provider_config.get("type") == "googlegenai_chat_completion"

    def _ensure_tool_call_pairing(
        self, chat_id: str, contexts: List[Dict]
    ) -> List[Dict]:
        """工具链收口，出请求前保证调用与回执一一配对。

        Gemini 原生协议不走转纯文本：残缺/重复的历史工具块直接删除，
        免得 tool 回执变成 role=user 文本后移动当前轮边界，导致签名校验 400。
        """
        try:
            if self._is_gemini_protocol(chat_id):
                normalized = ensure_tool_call_pairing(
                    drop_invalid_history_tool_blocks(contexts)
                )
            else:
                normalized = ensure_tool_call_pairing(
                    normalize_history_tool_pairs(contexts)
                )
        except Exception as e:
            logger.error(
                f"AngelHeart[{chat_id}]: 工具链收口失败，按原样下发: {e}", exc_info=True
            )
            return contexts
        if len(normalized) != len(contexts):
            logger.warning(
                f"AngelHeart[{chat_id}]: 工具链收口调整上下文条数 {len(contexts)} -> {len(normalized)}"
            )
        return normalized

    def _record_request_snapshot(self, chat_id: str, req: Any) -> None:
        """记录本次主模型请求体的摘要快照，失败不影响主流程。

        记的是插件重建之后的请求体：system + contexts + 当前提示词。
        框架之后还会做压缩、图片预处理与二次请求，那些拿不到。
        """
        ring = getattr(self.context, "request_ring", None)
        if ring is None:
            return
        try:
            messages: List[Dict] = []
            system_prompt = getattr(req, "system_prompt", "") or ""
            if system_prompt:
                messages.append({"role": "system", "content": system_prompt})
            for item in getattr(req, "contexts", None) or []:
                if isinstance(item, dict):
                    messages.append(item)
            prompt = getattr(req, "prompt", "") or ""
            if prompt:
                messages.append({"role": "user", "content": prompt})
            ring.record(
                chat_id,
                source="assistant",
                messages=messages,
                model=getattr(req, "model", "") or "",
            )
        except Exception as e:
            logger.debug(f"AngelHeart[{chat_id}]: 请求快照记录失败: {e}")

    async def _inline_context_images(
        self, chat_id: str, contexts: List[Dict]
    ) -> List[Dict]:
        """把上下文里保留下来的图片块全部读成 data URI。

        到这一步，只有最近 ``RECENT_IMAGE_MESSAGE_LIMIT`` 条群友消息里的图还带着
        本体。读不出、格式收敛不了、超过大小上限的，直接从 content 里拿掉，
        这条消息的 ``[Image Ref n]`` 路径行还在，模型需要时可以调看图工具。
        """
        result = []
        dropped = 0
        for msg in contexts:
            content = msg.get("content")
            if not isinstance(content, list) or not any(
                isinstance(item, dict) and item.get("type") == "image_url"
                for item in content
            ):
                result.append(msg)
                continue

            new_content = []
            for item in content:
                if not isinstance(item, dict) or item.get("type") != "image_url":
                    new_content.append(item)
                    continue
                ref = self._image_item_request_url(item)
                data_url = await asyncio.to_thread(read_image_as_data_url, ref)
                if not data_url:
                    dropped += 1
                    logger.debug(
                        f"AngelHeart[{chat_id}]: 图片无法转成 data URI，已从上下文拿掉: "
                        f"{(ref or '<空>')[:120]}"
                    )
                    continue
                image_url = item.get("image_url")
                image_url = dict(image_url) if isinstance(image_url, dict) else {}
                image_url["url"] = data_url
                new_content.append({**item, "image_url": image_url})
            result.append({**msg, "content": new_content})

        if dropped:
            logger.info(
                f"AngelHeart[{chat_id}]: 本次请求有 {dropped} 张保留图片无法转成 data URI，只留路径。"
            )
        return result

    def _collect_current_image_urls(
        self, recent_dialogue: List[Dict], current_message_id: str
    ) -> List[str]:
        """收集当前事件中已落入插件缓存的图片路径，用于替换 req.image_urls。"""
        return self._collect_image_urls_by_message(
            recent_dialogue,
            current_message_id,
            include_current=True,
        )

    def _image_item_request_url(self, item: Dict) -> str:
        for key in (
            "cache_path",
            "local_file_path",
            "original_file_url",
            "original_url",
        ):
            url = item.get(key)
            if isinstance(url, str) and url:
                return url

        image_url = item.get("image_url", {})
        if isinstance(image_url, dict):
            url = image_url.get("url", "")
            if isinstance(url, str):
                return url
        return ""

    def _collect_image_urls_by_message(
        self,
        recent_dialogue: List[Dict],
        current_message_id: str,
        include_current: bool,
    ) -> List[str]:
        if not current_message_id:
            return []

        image_urls = []
        seen = set()
        for msg in recent_dialogue:
            is_current = (
                str(msg.get("source_message_id", "") or "") == current_message_id
            )
            if include_current != is_current:
                continue
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for item in content:
                if not isinstance(item, dict) or item.get("type") != "image_url":
                    continue
                url = self._image_item_request_url(item)
                if isinstance(url, str) and url and url not in seen:
                    image_urls.append(url)
                    seen.add(url)

        return image_urls

    def _replace_current_image_attachment_paths(
        self, req: Any, current_image_urls: List[str]
    ):
        """把 AstrBot 当前消息图片附件文本中的临时 path 替换为账本缓存 path。"""
        if not current_image_urls:
            return
        parts = getattr(req, "extra_user_content_parts", None)
        if not isinstance(parts, list):
            return

        ref_index = 0
        pattern = re.compile(r"^\[Image Attachment: path .+\]$")
        for part in parts:
            if ref_index >= len(current_image_urls):
                break

            text = ""
            if isinstance(part, dict):
                text = part.get("text", "") if part.get("type") == "text" else ""
            else:
                text = getattr(part, "text", "")

            if not isinstance(text, str) or not pattern.match(text):
                continue

            replacement = f"[Image Attachment: path {current_image_urls[ref_index]}]"
            if isinstance(part, dict):
                part["text"] = replacement
            else:
                try:
                    part.text = replacement
                except Exception as e:
                    logger.warning(f"AngelHeart: 替换当前图片附件路径失败: {e}")
                    continue
            ref_index += 1

    async def _persona_begin_dialogs_for_request(
        self, chat_id: str, event: AstrMessageEvent, req: Any
    ) -> List[Dict]:
        """Keep the selected persona's examples when replacing conversation history.

        Resolve through AstrBot rather than copying the old request prefix: it can
        contain examples from an earlier persona or persisted conversation turns.
        """
        conversation = getattr(req, "conversation", None)
        manager = getattr(self.astr_context, "persona_manager", None)
        resolver = getattr(manager, "resolve_selected_persona", None)
        if conversation is None or not callable(resolver):
            return []
        try:
            get_platform_name = getattr(event, "get_platform_name", None)
            platform_name = (
                get_platform_name()
                if callable(get_platform_name)
                else chat_id.split(":", 1)[0]
            )
            # Older AstrBot resolvers use these settings for the default persona.
            # Read the event's effective config rather than the global default.
            get_config = getattr(self.astr_context, "get_config", None)
            settings = {}
            if callable(get_config):
                config = get_config(chat_id)
                candidate = config.get("provider_settings", {})
                if isinstance(candidate, dict):
                    settings["provider_settings"] = candidate
            if "conversation_persona_id" in inspect.signature(resolver).parameters:
                _, persona, _, _ = await resolver(
                    umo=chat_id,
                    conversation_persona_id=getattr(conversation, "persona_id", None),
                    platform_name=platform_name,
                    **settings,
                )
            else:
                # AstrBot 4.30+ 收窄了签名：只接受 umo / platform_name，返回三元组。
                # 会话已由 umo 决定，conversation_persona_id 与 provider_settings 不再需要。
                _, persona, _ = await resolver(
                    umo=chat_id,
                    platform_name=platform_name,
                )
            if not isinstance(persona, dict):
                return []
            dialogs = persona.get("_begin_dialogs_processed")
            if not isinstance(dialogs, list):
                return []
            examples = copy.deepcopy(dialogs)
            for message in examples:
                message["_no_save"] = True
            return examples
        except Exception as exc:
            logger.warning(
                "AngelHeart: 读取当前人格预设对话失败，继续使用会话账本 (%s)",
                type(exc).__name__,
            )
            return []

    def _update_request(
        self,
        req: Any,
        contexts: List[Dict],
        final_prompt: str,
        alias: str,
        scene_prompt: str | None = None,
        preserve_current_image_urls: bool = False,
        current_image_urls: List[str] | None = None,
        quote_instruction: str | None = None,
        chat_id: str | None = None,
    ):
        """更新请求对象"""
        # 完全覆盖原有的 contexts；Gemini 协议已在收口处删除坏块，不再转文本。
        if chat_id and self._is_gemini_protocol(chat_id):
            req.contexts = contexts
        else:
            req.contexts = normalize_history_tool_pairs(contexts)

        # 只在当前提示词有效时覆盖 req.prompt；否则保留原始当前轮输入。
        if self._is_valid_final_prompt(final_prompt):
            req.prompt = final_prompt
            if preserve_current_image_urls:
                if current_image_urls:
                    req.image_urls = current_image_urls
            else:
                req.image_urls = []
            self._replace_current_image_attachment_paths(req, current_image_urls or [])

        # 注入系统提示词：场景说明与引用协议都放这里，不写进用户消息（不落历史）
        original_system_prompt = getattr(req, "system_prompt", "") or ""
        system_parts = [original_system_prompt] if original_system_prompt else []
        if scene_prompt:
            system_parts.append(scene_prompt.format(alias=alias))
        system_parts.append(self.FORMAT_INSTRUCTION)
        if quote_instruction:
            system_parts.append(quote_instruction)
        req.system_prompt = "\n\n".join(system_parts)

    async def rewrite_prompt_for_llm(
        self,
        chat_id: str,
        event: AstrMessageEvent,
        req: Any,
        allow_quote_target: bool = True,
    ):
        """
        重构请求体，实现完整的对话历史格式化和指令注入。
        使用辅助方法和 MessageProcessor 类使逻辑更清晰。

        为何必须整体重建 contexts，而非复用上游默认上下文：
        1. 上游上下文管理是按私聊单人对话设计的，群聊场景下会跳过发言人归属，
           多人消息混在一起无法区分是谁说的，这里按发言人重排，保证归属不丢失。
        2. 上游链路会按 token 上限无脑截断历史，群聊多人发言时重要上下文容易被裁掉，
           这里从 ConversationLedger 按语义完整性重排，保证关键信息不丢失。
        3. 上游没有按时间窗口组织与摘要的能力，这里按时间整理历史与最近对话，
           过长时走摘要而非硬截断。
        4. 上游启动时不会从 IM 侧拉取上文，重启即失忆；这里从账本与冷启动补种恢复，
           保证助理上线就有完整上下文。
        缓存影响：历史前缀由账本稳定重排保持一致，临时提醒走 _no_save 尾部注入，
        前缀缓存命中不受全量重建影响。
        allow_quote_target=False 时（如上游指令事件）不建立引用目标状态。
        """
        logger.debug(f"AngelHeart[{chat_id}]: 开始重构LLM请求体...")

        alias = self.config_manager.for_chat(chat_id).alias
        current_message_id = self._get_event_message_id(event)
        should_mark_processed = False
        scene_hint = None
        scene_prompt = None
        manage_quote_target = bool(
            allow_quote_target
        ) and self._should_manage_quote_target(chat_id, event)

        # 历史重写：
        # - 群聊：必须用秘书判断点固化的切片（秘书点=主脑点）
        # - 私聊：无秘书，从 ledger 读；可冷启动补种
        # 助理临时注入只留工作账本。
        if self._is_private_chat(chat_id):
            await self._ensure_minimum_context(chat_id, event)

        conv = self._get_decision_context_for_rewrite(chat_id, event)
        if not conv:
            logger.debug(f"AngelHeart[{chat_id}]: 暂无可用上下文，跳过重构。")
            mark_prompt_rewrite_flag(event, False, chat_id)
            return
        recent_dialogue, historical_context, _ = conv
        # 引用摘要只给按 ID 找不到目标的消息看，目标就在这次上下文里的去掉
        pruned = prune_visible_quote_excerpts(historical_context + recent_dialogue)
        historical_context = pruned[: len(historical_context)]
        recent_dialogue = pruned[len(historical_context) :]
        if not recent_dialogue and not historical_context:
            logger.debug(f"AngelHeart[{chat_id}]: 暂无可用上下文，跳过重构。")
            mark_prompt_rewrite_flag(event, False, chat_id)
            return

        context_recent_dialogue, prompt_recent_dialogue = (
            self._split_recent_dialogue_at_current_message(
                recent_dialogue, current_message_id
            )
        )
        should_mark_processed = True
        if self._is_group_chat(chat_id):
            scene_hint = "这是一个群聊场景。"
        elif self._is_private_chat(chat_id):
            scene_prompt = "你正在一个私聊中扮演角色，你的昵称是 '{alias}'。"

        # 2. 标记已处理消息（如果需要）
        self._mark_processed_if_needed(chat_id, recent_dialogue, should_mark_processed)

        # 3. 使用 MessageProcessor 构建上下文（编号写在消息上，渲染时自动带上）
        processor = MessageProcessor(alias)
        new_contexts = self._build_contexts_with_processor(
            processor,
            historical_context,
            context_recent_dialogue,
            chat_id,
            current_message_id,
            scene_hint,
            window_message_ids=self._debounce_window_message_ids(
                recent_dialogue, event
            ),
        )

        # 3.1 渲染当前 prompt
        final_prompt_str = self._generate_final_prompt(
            prompt_recent_dialogue, None, alias
        )
        # 引用协议必须进系统提示词，不能拼在用户消息里：
        # req.prompt 会被上游写进会话历史，拼一次就污染一条历史消息，
        # 后续每轮都在历史里重叠一段说明。系统提示词不落历史，只对本轮生效。
        quote_instruction = (
            self.QUOTE_INSTRUCTION
            if manage_quote_target and self._is_valid_final_prompt(final_prompt_str)
            else None
        )

        # 人格预设对话必须放在账本历史之前；重建过 contexts 时也要补上
        persona_examples = await self._persona_begin_dialogs_for_request(
            chat_id, event, req
        )
        new_contexts[:0] = persona_examples
        current_image_urls = self._collect_current_image_urls(
            recent_dialogue, current_message_id
        )

        # 4. 注入工作账本临时提醒（不保存），不再注入秘书决策建议
        work_context = self._build_temporary_work_ledger_context(chat_id, event)
        if work_context:
            new_contexts.append(work_context)

        # 4.1 群聊注入回复字数提醒（常规/焦点）
        length_context = self._build_temporary_reply_length_context(
            chat_id,
            context_recent_dialogue,
            prompt_recent_dialogue,
        )
        if length_context:
            new_contexts.append(length_context)

        # 5. 根据 Provider 的 modalities 配置过滤图片内容
        provider = self._selected_chat_provider(event)
        preserve_current_image_urls = self._should_preserve_current_image_urls(
            chat_id, provider=provider
        )
        new_contexts = self.filter_images_for_provider(
            chat_id, new_contexts, provider=provider
        )

        # 5.1 剔除本地文件已失效的图片块，避免本地路径透传给只认 base64/http 的上游
        new_contexts = self._strip_invalid_context_images(chat_id, new_contexts)

        # 5.2 保留下来的图片由插件自己读成 data URI，不交给上游解析本地路径
        new_contexts = await self._inline_context_images(chat_id, new_contexts)

        # 5.3 工具链收口：每个 function_call 必须恰好一条 function_call_output
        new_contexts = self._ensure_tool_call_pairing(chat_id, new_contexts)

        # 6. 更新请求对象
        self._update_request(
            req,
            new_contexts,
            final_prompt_str,
            alias,
            scene_prompt,
            preserve_current_image_urls=preserve_current_image_urls,
            current_image_urls=current_image_urls,
            quote_instruction=quote_instruction,
            chat_id=chat_id,
        )

        # 6.1 记录本次请求摘要（只进内存环形队列，供 WebUI 排查请求体问题）
        self._record_request_snapshot(chat_id, req)

        # 明确告诉下游：这一轮的 prompt 由本插件重写过。
        # 别的插件要靠它区分「正文已带抬头」和「原生裸正文」，
        # 而不是去猜 angelheart_context 那种旁路上下文是不是同一个意思。
        mark_prompt_rewrite_flag(event, True, chat_id)

        if not self._is_valid_final_prompt(final_prompt_str):
            logger.warning(
                f"AngelHeart[{chat_id}]: 重建后的当前提示词为空，本次仅重建上文，保留原始 req.prompt。"
            )

        logger.debug(
            f"AngelHeart[{chat_id}]: LLM请求体已重构，采用'完整上下文+聚焦指令'模式。"
        )

    @config_manager.setter
    def config_manager(self, value):
        self._config_manager = value
