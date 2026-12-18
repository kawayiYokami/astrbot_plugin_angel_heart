import time
import threading
import sqlite3
import aiohttp
import io
import base64
import os
import re
from PIL import Image
from pathlib import Path
from typing import List, Dict, Optional, Tuple
from urllib.parse import unquote, urlparse
from . import utils
from .quote_target import is_quotable_message
from .utils.message_utils import history_message_blocks, retain_complete_history_blocks
from .utils.reply_metadata import (
    collect_reply_relations,
    format_reply_metadata,
    normalize_reply_targets,
)

# 条件导入：当缺少astrbot依赖时使用Mock
from astrbot.api import logger
from astrbot.api.provider import Provider
from mcp.types import CallToolResult, ImageContent


class ConversationLedger:
    """
    对话总账 - 插件内部权威的、唯一的对话记录中心。
    管理所有对话的完整历史，并以线程安全的方式处理状态。
    """

    # 账本主形态是滑动窗口：只装最近的一段正文，工具不进窗口，滑出的直接丢弃。
    # 私聊额外在头部保留一条摘要消息，它是上下文前缀，不参与预算、不参与压缩。
    # 账本是内存态，重启即空，不存在旧格式消息，所以只认这一种 kind。
    SUMMARY_KINDS = ("context_summary",)
    # 摘要展示前缀，仅用于让模型区分摘要与普通消息，不属于摘要正文。
    SUMMARY_CONTENT_PREFIX = "[当前摘要]"
    # 条目之间用两个换行分隔，让边界清晰可辨。
    SUMMARY_BLOCK_SEPARATOR = "\n\n"

    def __init__(self, config_manager, data_dir: Path, astr_context=None):
        import bisect

        # 专用于数据库操作的锁，保护并发访问 SQLite
        self._db_lock = threading.Lock()
        # 每个 chat_id 对应一个独立的账本
        self._ledgers: Dict[str, Dict] = {}
        # 账本锁按会话独立：同一会话串行，不同会话互不阻塞
        self._chat_locks: Dict[str, threading.RLock] = {}
        self.config_manager = config_manager
        self.astr_context = astr_context

        # 图片缓存管理器（插件自有目录，不依赖上游临时文件）
        from .image_cache import ImageCache

        self.image_cache = ImageCache(data_dir)
        # 会话账本是内存态，重启后无法可靠关联旧媒体引用，启动时清空运行期缓存。
        self.image_cache.clean_all()

        # 总消息数量上限（跨会话保险丝；单会话条数由上下文整理/token 限制收口）
        self.TOTAL_MESSAGE_LIMIT = 100000
        # 引用目标编号游标：每个会话独立递增，上下文压缩后归零。
        # 编号写进消息本身，因此同一个上下文窗口内保持稳定。
        self._quote_cursors: Dict[str, int] = {}
        # 最小保留消息数量（即使过期也保留）
        self.MIN_RETAIN_COUNT = 7

        # 缓存 bisect 模块
        self._bisect = bisect

        # 媒体缓存清理门闩：会话仍在调度中时延迟清理，避免删掉运行中请求正在引用的图片。
        # 由 AngelContext 注入判定函数；未注入时视为空闲，保持旧行为。
        self._cleanup_busy_check = None
        self._pending_cleanup: set[str] = set()

        # 每个会话的最后压缩时间戳 {chat_id: timestamp}
        self._last_compression_time: Dict[str, float] = {}
        # 压缩锁：整理期间互斥，防止半成品外泄
        self._compression_locks: Dict[str, threading.Lock] = {}
        # 初始化 SQLite 数据库用于图片转述缓存
        db_path = data_dir / "caption_cache.db"
        self.db_conn = sqlite3.connect(db_path, check_same_thread=False)
        self.db_cursor = self.db_conn.cursor()

        # 创建缓存表（如果不存在）
        with self._db_lock:
            # 旧的 URL 缓存表 (保留但不使用)
            self.db_cursor.execute("""
                CREATE TABLE IF NOT EXISTS caption_cache (
                    url TEXT PRIMARY KEY,
                    caption TEXT NOT NULL,
                    timestamp REAL NOT NULL
                )
            """)
            # 新的 内容哈希 缓存表 (dHash)
            self.db_cursor.execute("""
                CREATE TABLE IF NOT EXISTS image_content_cache (
                    dhash TEXT PRIMARY KEY,
                    caption TEXT NOT NULL,
                    timestamp REAL NOT NULL
                )
            """)
            self.db_conn.commit()
        logger.info(f"AngelHeart: 图片转述缓存数据库已初始化于 {db_path}")

    def _compute_dhash(self, image_data: bytes) -> str:
        """计算图片的差值哈希 (dHash)"""
        try:
            # 1. 加载图片
            img = Image.open(io.BytesIO(image_data))

            # 2. 转为灰度图
            img = img.convert("L")

            # 3. 缩放到 9x8 (这样可以得到 8x8 的差值)
            img = img.resize((9, 8), Image.Resampling.LANCZOS)

            # 4. 计算差异值
            diff = []
            width, height = img.size
            pixels = list(img.getdata())

            for row in range(height):
                for col in range(width - 1):
                    # 获取当前像素索引和右侧像素索引
                    pixel_left_idx = row * width + col
                    pixel_right_idx = pixel_left_idx + 1
                    # 如果左边比右边亮，记录1，否则0
                    diff.append(pixels[pixel_left_idx] > pixels[pixel_right_idx])

            # 5. 转为十六进制字符串
            decimal_value = 0
            for index, value in enumerate(diff):
                if value:
                    decimal_value += 1 << index

            return hex(decimal_value)[2:]

        except Exception as e:
            logger.warning(f"dHash计算失败: {e}")
            return ""

    async def _load_image_bytes(self, url: str) -> bytes:
        """从本地文件、网络地址或 data URL 读取图片原始字节。"""
        try:
            if not url:
                return b""

            if url.startswith("file://"):
                parsed = urlparse(url)
                path = unquote(parsed.path or "")

                if ".." in path or path.startswith("/etc") or path.startswith("/sys"):
                    logger.warning(f"拒绝访问受限路径: {path}")
                    return b""

                if (
                    os.name == "nt"
                    and len(path) > 2
                    and path[0] == "/"
                    and path[2] == ":"
                ):
                    path = path[1:]

                if not os.path.exists(path):
                    logger.warning(f"本地文件不存在: {path}")
                    return b""

                if os.path.getsize(path) > 10 * 1024 * 1024:
                    logger.warning(f"文件过大，拒绝处理: {path}")
                    return b""

                with open(path, "rb") as f:
                    return f.read()

            if url.startswith("http"):
                async with aiohttp.ClientSession() as session:
                    async with session.get(url, timeout=10) as resp:
                        if resp.status == 200:
                            return await resp.read()
                        logger.warning(f"下载图片失败 status={resp.status}: {url}")
                        return b""

            if url.startswith("data:image"):
                try:
                    _, encoded = url.split(",", 1)
                    return base64.b64decode(encoded)
                except Exception as e:
                    logger.warning(f"Base64解码失败: {e}")
                    return b""

            # 上游 PreProcessStage 会归一化图片到本地临时路径，把 url 覆写成裸路径
            p = Path(url)
            if p.exists():
                if p.stat().st_size > 10 * 1024 * 1024:
                    logger.warning(f"文件过大，拒绝处理: {url}")
                    return b""
                with open(url, "rb") as f:
                    return f.read()

            logger.warning(f"不支持的URL协议: {url[:60]}...")
            return b""

        except Exception as e:
            logger.warning(f"读取图片异常: {e}, URL: {url}")
            return b""

    def _build_caption_image_data_url(
        self,
        image_data: bytes,
        max_side: int = 960,
        quality: int = 75,
    ) -> str:
        """将图片压缩为最长边不超过 max_side 的 webp data URL。"""
        try:
            img = Image.open(io.BytesIO(image_data))

            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            elif img.mode == "L":
                img = img.convert("RGB")

            width, height = img.size
            longest_side = max(width, height)
            if longest_side > max_side:
                scale = max_side / float(longest_side)
                resized = (
                    max(1, int(round(width * scale))),
                    max(1, int(round(height * scale))),
                )
                img = img.resize(resized, Image.Resampling.LANCZOS)

            output = io.BytesIO()
            img.save(output, format="WEBP", quality=quality, method=6)
            encoded = base64.b64encode(output.getvalue()).decode("utf-8")
            return f"data:image/webp;base64,{encoded}"

        except Exception as e:
            logger.warning(f"构建转述压缩图失败: {e}")
            return ""

    def _build_original_image_data_url(self, image_data: bytes) -> str:
        """将原始图片字节包装成 data URL，避免把外链继续传给转述模型。"""
        if not image_data:
            return ""

        try:
            img = Image.open(io.BytesIO(image_data))
            image_format = (img.format or "PNG").lower()
            if image_format == "jpg":
                image_format = "jpeg"
            encoded = base64.b64encode(image_data).decode("utf-8")
            return f"data:image/{image_format};base64,{encoded}"
        except Exception as e:
            logger.warning(f"构建原始图片 data URL 失败: {e}")
            return ""

    def _apply_broken_image_caption(
        self,
        chat_id: str,
        message_timestamp: float,
    ) -> bool:
        """图片不可用时写入统一降级转述，避免上下文出现空洞。"""
        return self.add_caption_to_message(
            chat_id,
            message_timestamp,
            self.BROKEN_IMAGE_CAPTION,
        )

    def _get_chat_lock(self, chat_id: str) -> threading.RLock:
        """按会话取账本锁：同一会话串行，不同会话互不阻塞。"""
        lock = self._chat_locks.get(chat_id)
        if lock is None:
            lock = self._chat_locks.setdefault(chat_id, threading.RLock())
        return lock

    def _get_or_create_ledger(self, chat_id: str) -> Dict:
        """获取或创建指定会话的账本。"""
        ledger = self._ledgers.get(chat_id)
        if ledger is None:
            ledger = self._ledgers.setdefault(
                chat_id,
                {
                    "messages": [],
                    "current_summary": "",  # 当前摘要（正式上下文前缀）
                },
            )
        else:
            ledger.setdefault("current_summary", "")
            # 兼容清理旧字段
            ledger.pop("last_processed_timestamp", None)
        if chat_id not in self._compression_locks:
            self._compression_locks.setdefault(chat_id, threading.Lock())
        return ledger

    def _is_private_chat_id(self, chat_id: str) -> bool:
        return "FriendMessage" in (chat_id or "")

    def get_current_summary(self, chat_id: str) -> str:
        ledger = self._get_or_create_ledger(chat_id)
        with self._get_chat_lock(chat_id):
            return str(ledger.get("current_summary") or "")

    def set_current_summary(self, chat_id: str, summary: str) -> None:
        ledger = self._get_or_create_ledger(chat_id)
        with self._get_chat_lock(chat_id):
            ledger["current_summary"] = (summary or "").strip()

    def _get_compression_lock(self, chat_id: str) -> threading.Lock:
        self._get_or_create_ledger(chat_id)
        return self._compression_locks[chat_id]

    def _extract_message_text(self, msg: Dict) -> str:
        content = msg.get("content", "")
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts = []
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    parts.append(str(item.get("text", "")))
            return "".join(parts).strip()
        return str(content or "").strip()

    def _is_tool_message(self, msg: Dict) -> bool:
        if msg.get("role") == "tool":
            return True
        if msg.get("tool_calls"):
            return True
        if msg.get("role") == "user" and msg.get("sender_name") == "tool_result":
            return True
        if msg.get("kind") in self.SUMMARY_KINDS:
            return False
        return False

    def _extract_summary_body(self, msg: Dict) -> str:
        """取摘要消息里的摘要正文，去掉展示用前缀。

        摘要消息的 content 是 `[当前摘要]\\n<正文>`，正文才是要参与拼接的内容；
        若把前缀当成正文拼进去，每轮整理会多叠一层前缀。
        """
        text = self._extract_message_text(msg)
        if text.startswith(self.SUMMARY_CONTENT_PREFIX):
            text = text[len(self.SUMMARY_CONTENT_PREFIX) :].lstrip("\n")
        return text.strip()

    def _make_summary_message(
        self,
        summary: str,
        timestamp: float,
        image_refs: List[str] | None = None,
        reply_relations: List[Dict] | None = None,
    ) -> Dict:
        message = {
            "role": "user",
            "content": f"{self.SUMMARY_CONTENT_PREFIX}\n{summary}",
            "sender_id": "system",
            "sender_name": "context_summary",
            "kind": "context_summary",
            "timestamp": max(0.0, float(timestamp) - 0.001),
        }
        if image_refs:
            message["image_refs"] = list(dict.fromkeys(image_refs))
        if reply_relations:
            message["reply_relations"] = collect_reply_relations(reply_relations)
        return message

    def _collect_message_image_refs(self, messages: List[Dict] | None) -> List[str]:
        """按顺序收集消息引用的插件媒体缓存路径，供摘要消息继续持有引用。"""
        refs: List[str] = []
        for msg in messages or []:
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if isinstance(content, list):
                for item in content:
                    if not isinstance(item, dict) or item.get("type") != "image_url":
                        continue
                    ref = (
                        item.get("cache_path")
                        or item.get("local_file_path")
                        or item.get("original_file_url")
                        or item.get("original_url")
                    )
                    if not ref:
                        image_url = item.get("image_url")
                        if isinstance(image_url, dict):
                            url = image_url.get("url")
                            if isinstance(url, str) and not url.startswith("data:"):
                                ref = url
                    if isinstance(ref, str) and ref:
                        refs.append(ref)
            for ref in msg.get("image_refs") or []:
                if isinstance(ref, str) and ref:
                    refs.append(ref)
        return list(dict.fromkeys(refs))

    def add_message(self, chat_id: str, message: Dict, should_prune: bool = False):
        """
        向指定会话添加一条新消息。
        消息必须包含一个精确的 'timestamp' 字段。

        Args:
            chat_id: 会话ID
            message: 消息字典
            should_prune: 兼容旧参数，当前不再因离场状态强制压缩
        """
        self.add_messages(chat_id, [message], should_prune=should_prune)

    def add_messages(
        self, chat_id: str, messages: List[Dict], should_prune: bool = False
    ):
        """
        向指定会话原子追加多条消息。

        同一批消息在单次锁内全部可见，避免完成事件的 assistant/tool 链
        被其他请求读成半截。

        完成点工具链应整批传入：时间戳以完结瞬间为基准、链内仅微增保序。
        不要按工具中途真实时间拆开写入，否则并发用户消息可能插进链中间。
        """
        if not messages:
            return

        # 1. 同一把会话锁内写完整批，读者要么全见要么全不见
        ledger = self._get_or_create_ledger(chat_id)
        with self._get_chat_lock(chat_id):
            for raw_message in messages:
                # 不原地改写调用方传入的对象；助理消息入库前清洗仿写开头
                message = dict(raw_message)
                if message.get("role") == "assistant":
                    original_content = message.get("content")
                    sanitized_content = utils.sanitize_assistant_content(
                        original_content
                    )
                    if sanitized_content is not original_content:
                        message["content"] = sanitized_content

                # is_processed 已退役，写入时清理旧字段
                message.pop("is_processed", None)
                if "chat_id" not in message:
                    message["chat_id"] = chat_id

                # 使用 bisect.insort 在排序位置插入，避免全量排序
                self._bisect.insort(
                    ledger["messages"],
                    message,
                    key=lambda m: m.get("timestamp", 0),
                )
                self._assign_quote_no(chat_id, message)

        # 2. 判断是否需要压缩/整理
        # 私聊：留给上层主动 LLM 摘要，不在入库同步路径里抢先规则收口
        # 群聊：规则整理（整批只整理一次）
        if self._should_compress(chat_id) and not self._is_private_chat_id(chat_id):
            self.organize_context(chat_id, mode="group_rule")

        # 3. 检查并限制总消息数量
        self._enforce_total_message_limit()

    def get_all_messages(self, chat_id: str) -> List[Dict]:
        """
        获取指定会话的所有消息。

        Args:
            chat_id: 会话ID

        Returns:
            消息列表
        """
        ledger = self._get_or_create_ledger(chat_id)
        should_cleanup_cache = False
        with self._get_chat_lock(chat_id):
            return ledger["messages"].copy()  # 返回副本避免外部修改

    def get_all_chat_ids(self) -> List[str]:
        """返回已知会话 ID 列表（有消息记录或摘要的会话）。"""
        # 跨会话只读：取快照遍历，不持任何锁
        return [
            chat_id
            for chat_id, ledger in list(self._ledgers.items())
            if ledger.get("messages") or ledger.get("current_summary")
        ]

    def _assign_quote_no(self, chat_id: str, message: Dict) -> None:
        """给可引用的群友消息分配编号。

        编号写在消息上，入库后不再变化；同一批里重复入账的消息不会重排编号。
        """
        if not is_quotable_message(message):
            return
        if message.get("quote_no"):
            return
        cursor = self._quote_cursors.get(chat_id, 0) + 1
        self._quote_cursors[chat_id] = cursor
        message["quote_no"] = cursor

    def get_message_id_by_quote_no(self, chat_id: str, quote_no: int) -> str:
        """按编号查原始消息 ID；编号不存在或已被压缩掉时返回空串。"""
        with self._get_chat_lock(chat_id):
            ledger = self._ledgers.get(chat_id)
            if not ledger:
                return ""
            for message in ledger["messages"]:
                if message.get("quote_no") == quote_no:
                    return str(message.get("source_message_id", "") or "")
        return ""

    def set_messages(self, chat_id: str, messages: List[Dict]):
        """
        设置指定会话的消息列表。
        注意：这会完全替换现有的消息列表。

        Args:
            chat_id: 会话ID
            messages: 新的消息列表
        """
        ledger = self._get_or_create_ledger(chat_id)
        with self._get_chat_lock(chat_id):
            ledger["messages"] = messages.copy()  # 保存副本避免外部修改

    def get_context_snapshot(
        self, chat_id: str, boundary_message_id: str = ""
    ) -> Tuple[List[Dict], List[Dict], float]:
        """获取截至指定消息 ID 的分析上下文快照。"""
        return utils.partition_dialogue(self, chat_id, boundary_message_id)

    def get_formal_context(self, chat_id: str) -> List[Dict]:
        """正式上下文：账本里的消息。

        压缩只保留最近那批，不生成摘要，所以这里不需要再补任何前缀。
        """
        ledger = self._get_or_create_ledger(chat_id)
        with self._get_chat_lock(chat_id):
            return [m.copy() for m in ledger.get("messages", [])]

    def organize_context(
        self,
        chat_id: str,
        mode: str = "auto",
        *,
        keep_from_timestamp: float | None = None,
    ) -> bool:
        """
        会话整理入口（可上锁）。

        mode:
        - auto: 私聊走安全规则回退；群聊规则整理
        - group_rule: 群聊规则整理
        - private_fallback: 私聊安全规则回退（LLM 失败或不可用时的兜底）

        私聊的 LLM 摘要走 maybe_llm_compress_private。这里的 private_fallback
        也会走到 _rule_organize，但摘要消息在保留侧，不会被清掉。
        """
        if mode == "auto":
            mode = (
                "private_fallback"
                if self._is_private_chat_id(chat_id)
                else "group_rule"
            )

        lock = self._get_compression_lock(chat_id)
        if not lock.acquire(blocking=False):
            logger.info(f"AngelHeart[{chat_id}]: 会话整理进行中，跳过重复整理")
            return False

        try:
            reason = "private_fallback" if mode == "private_fallback" else "group_rule"
            organized = self._rule_organize(
                chat_id,
                keep_from_timestamp=keep_from_timestamp,
                reason=reason,
            )
        finally:
            lock.release()

        # 编号不复位：被精简的条目保留原编号，新消息继续往后递增，
        # 所以模型上一轮看到的 #n 永远不会在下一轮指向别人。
        return organized

    def organize_on_group_enter(
        self, chat_id: str, keep_from_timestamp: float | None = None
    ) -> bool:
        """群聊离场→在场：瞬时规则收口，不主动 LLM 摘要。入场始终清工具，不保留离场前链路。"""
        lock = self._get_compression_lock(chat_id)
        if not lock.acquire(blocking=False):
            logger.info(f"AngelHeart[{chat_id}]: 会话整理进行中，跳过重复整理")
            return False
        try:
            organized = self._rule_organize(
                chat_id,
                keep_from_timestamp=keep_from_timestamp,
                reason="group_enter",
            )
        finally:
            lock.release()

        # 同 organize_context：编号单调递增，压缩后不重排
        return organized

    async def maybe_llm_compress_private(
        self, chat_id: str, provider_text_chat
    ) -> bool:
        """私聊调度压缩：先清出拿去摘要的，解锁后再调模型，摘要回来插在最前面。

        provider_text_chat: async (prompt:str) -> str
        """
        if not self._is_private_chat_id(chat_id):
            return False
        if not self._should_compress(chat_id):
            return False

        lock = self._get_compression_lock(chat_id)
        if not lock.acquire(blocking=False):
            return False

        try:
            ledger = self._get_or_create_ledger(chat_id)
            with self._get_chat_lock(chat_id):
                messages = list(ledger.get("messages") or [])
                if len(messages) < self.MIN_RETAIN_COUNT:
                    return False

                # 摘要里的引用关系要占预算，先从上下文预算里扣掉
                relation_budget = self._count_tokens_in_text(
                    format_reply_metadata(
                        {
                            "kind": "context_summary",
                            "reply_relations": collect_reply_relations(messages),
                        }
                    )
                )
                budget = max(
                    0,
                    self.config_manager.context_content_retain_tokens
                    - relation_budget,
                )

                # 判断哪些消息拿去压缩：10K 线左侧那批
                pending, retained = self._split_by_budget(messages, budget)
                if not pending:
                    return False

                # 清空拿去压缩的：账本只留右侧，期间新入账的自然接在后面
                ledger["messages"] = retained
                summary_image_refs = self._collect_message_image_refs(pending)
                reply_relations = collect_reply_relations(pending)
                # 摘要时间戳取保留侧第一条正文，不能取旧摘要（它更早）
                body = [
                    m for m in retained if m.get("kind") not in self.SUMMARY_KINDS
                ]
                summary_ts = (
                    body[0].get("timestamp", time.time()) if body else time.time()
                )

            # 锁已放开，本会话照常入账
            summary_meta = {
                "timestamp": summary_ts,
                "image_refs": summary_image_refs,
                "reply_relations": reply_relations,
            }
            compressed, summary_text = await self._compress_private(
                pending,
                budget,
                provider_text_chat,
                old_summary=self.get_current_summary(chat_id),
                summary_meta=summary_meta,
            )

            # 压缩结果插在最前面，旧摘要被替换掉
            with self._get_chat_lock(chat_id):
                kept = [
                    m
                    for m in (ledger.get("messages") or [])
                    if m.get("kind") not in self.SUMMARY_KINDS
                ]
                ledger["messages"] = compressed + kept
                ledger["current_summary"] = summary_text
                self._last_compression_time[chat_id] = time.time()

            self._cleanup_unreferenced_media_cache(chat_id)
            return True
        finally:
            lock.release()

    async def _compress_private(
        self,
        messages: List[Dict],
        budget: int,
        provider_text_chat,
        *,
        old_summary: str,
        summary_meta: Dict,
    ) -> tuple[List[Dict], str]:
        """私聊压缩器：方法1 走 LLM 摘要，不行就降级到方法2（群聊压缩）。

        返回 (写进账本的头部内容, 新的 current_summary)。
        降级时头部内容是一组原始消息，current_summary 为空。
        """
        prompt = self._build_private_summary_prompt(
            old_summary=old_summary,
            discarded=messages,
        )
        try:
            summary_text = await provider_text_chat(prompt)
            summary_text = (summary_text or "").strip()
        except Exception as e:
            logger.warning(f"私聊 LLM 摘要失败，降级规则压缩: {e}")
            summary_text = ""

        if summary_text:
            summary_message = self._make_summary_message(
                summary_text,
                summary_meta.get("timestamp", time.time()),
                summary_meta.get("image_refs"),
                summary_meta.get("reply_relations"),
            )
            return [summary_message], summary_text

        # 方法2：群聊那套规则压缩，去工具 + 按预算留尾部
        return self._compress_snapshot(messages, budget), ""

    def _build_private_summary_prompt(
        self, old_summary: str, discarded: List[Dict]
    ) -> str:
        lines = []
        if old_summary:
            lines.append(f"已有摘要：\n{old_summary}")
        lines.append("待收口历史：")
        for msg in discarded:
            name = msg.get("sender_name") or msg.get("role") or "user"
            text = self._extract_message_text(msg)
            if not text and self._is_tool_message(msg):
                text = "[tool]"
            if text:
                reference_text = (
                    ""
                    if msg.get("role") == "assistant"
                    else format_reply_metadata(msg)
                )
                if reference_text:
                    lines.append(f"- {name}: {reference_text}\n{text[:300]}")
                else:
                    lines.append(f"- {name}: {text[:300]}")
        body = "\n".join(lines)
        return (
            "你正在为私聊会话生成上下文交接摘要。\n"
            "要求：\n"
            "1. 只输出摘要正文，不要前后缀。\n"
            "2. 保留目标、已完成、进行中、关键决策、下一步、关键约束。\n"
            "3. 私聊工具过程若影响续跑，需简要保留。\n"
            "4. 简洁，便于下一个模型无缝继续。\n\n"
            f"{body}"
        )

    def _split_by_budget(
        self,
        messages: List[Dict],
        budget: int,
        *,
        keep_from_timestamp: float | None = None,
    ) -> tuple[List[Dict], List[Dict]]:
        """按上下文预算把消息切成 (待压缩, 保留)。

        从最新往前收到预算为止，收下的留在账本，没收下的就是待压缩那批。
        工具块在选块阶段就不进候选，所以保留区天然不含工具。

        摘要消息（`kind` 属于 `SUMMARY_KINDS`）不参与预算，直接放在保留侧
        头部——它是上下文前缀，不是可压缩的对话。私聊账本里它恒在第一位。
        """
        summary_messages = [
            m for m in messages if m.get("kind") in self.SUMMARY_KINDS
        ]
        history = [m for m in messages if m.get("kind") not in self.SUMMARY_KINDS]
        if not history:
            return [], summary_messages

        kept_blocks: List[List[Dict]] = []
        used_tokens = 0
        for block in reversed(history_message_blocks(history)):
            if any(self._is_tool_message(m) for m in block):
                # 工具不进窗口：滑动窗口只装对话
                continue
            if keep_from_timestamp is not None and any(
                m.get("timestamp", 0) < keep_from_timestamp for m in block
            ):
                # 入场整理：触发点之前不进当前块
                continue
            tokens = sum(self._count_message_tokens(m) for m in block)
            if (
                used_tokens + tokens <= budget
                or len(kept_blocks) < self.MIN_RETAIN_COUNT
            ):
                kept_blocks.append(block)
                used_tokens += tokens
            else:
                break

        right = [m for block in reversed(kept_blocks) for m in block]
        right.sort(key=lambda m: m.get("timestamp", 0))
        # 有明确 keep_from 时，不回退成“最近 N 条”，避免把入场前历史再带回来
        if (
            keep_from_timestamp is None
            and len(right) < self.MIN_RETAIN_COUNT
            and len(history) >= self.MIN_RETAIN_COUNT
        ):
            non_tools = [m for m in history if not self._is_tool_message(m)]
            right = non_tools[-self.MIN_RETAIN_COUNT :] if non_tools else []

        right = retain_complete_history_blocks(history, right)
        right_ids = {id(m) for m in right}
        left = [m for m in history if id(m) not in right_ids]
        return left, summary_messages + right

    def _compress_snapshot(
        self,
        messages: List[Dict],
        budget: int,
        *,
        keep_from_timestamp: float | None = None,
    ) -> List[Dict]:
        """群聊压缩器：整批进去，去掉所有工具，按预算留尾部一组原始消息。"""
        _left, right = self._split_by_budget(
            messages, budget, keep_from_timestamp=keep_from_timestamp
        )
        return right

    def _rule_organize(
        self,
        chat_id: str,
        *,
        keep_from_timestamp: float | None = None,
        reason: str = "rule",
    ) -> bool:
        """群聊非调度压缩：持会话锁 → 交出内容并清空 → 压缩 → 结果插回最前面。

        压缩期间本会话的入账被锁挡住，插回时账本是空的，所以「插」等价于「覆盖」。
        压缩只搬运消息对象，编号在入库时已定，不重排。
        """
        ledger = self._get_or_create_ledger(chat_id)
        with self._get_chat_lock(chat_id):
            messages = list(ledger.get("messages") or [])
            if not messages:
                return False

            # 交出内容并清空
            ledger["messages"] = []

            try:
                left, retained = self._split_by_budget(
                    messages,
                    self.config_manager.context_content_retain_tokens,
                    keep_from_timestamp=keep_from_timestamp,
                )
            except Exception:
                # 压缩出错：原样放回，不能把账本留在空状态
                ledger["messages"] = messages
                raise

            if not left:
                # 没有可丢的：原样放回
                ledger["messages"] = messages + ledger["messages"]
                return False

            # 插回最前面
            ledger["messages"] = retained + ledger["messages"]
            ledger["current_summary"] = ""
            self._last_compression_time[chat_id] = time.time()

        logger.info(
            f"AngelHeart[{chat_id}]: 上下文整理完成({reason}) "
            f"{len(messages)} -> {len(retained)}"
        )
        self._cleanup_unreferenced_media_cache(chat_id)
        return True

    def _cleanup_cache_for_message(self, chat_id: str, msg: dict):
        """兼容旧调用：按当前账本引用清理未使用的媒体缓存。"""
        self._cleanup_unreferenced_media_cache(chat_id)

    def _normalize_managed_cache_path(self, path: str | Path) -> str:
        return self.image_cache.normalize_managed_path(path)

    def _extract_managed_cache_paths_from_message(self, msg: dict) -> set[str]:
        paths: set[str] = set()

        def add_path(value):
            if isinstance(value, str) and value:
                normalized = self._normalize_managed_cache_path(value)
                if normalized:
                    paths.add(normalized)

        content = msg.get("content", [])
        if isinstance(content, list):
            for item in content:
                if not isinstance(item, dict):
                    continue
                add_path(item.get("cache_path"))
                add_path(item.get("local_file_path"))
                add_path(item.get("original_file_url"))
                add_path(item.get("original_url"))
                image_url = item.get("image_url", {})
                if isinstance(image_url, dict):
                    add_path(image_url.get("url"))
                cache_dhash = item.get("cache_dhash")
                item_chat_id = msg.get("chat_id")
                if cache_dhash and item_chat_id:
                    add_path(
                        str(self.image_cache.get_cached_path(item_chat_id, cache_dhash))
                    )

        image_refs = msg.get("image_refs", [])
        if isinstance(image_refs, list):
            for ref in image_refs:
                add_path(ref)

        return paths

    def _collect_referenced_cache_paths(self, chat_id: str = "") -> set[str]:
        """从当前账本收集仍被引用的插件媒体缓存路径。"""
        if chat_id:
            ledger = self._ledgers.get(chat_id)
            with self._get_chat_lock(chat_id):
                messages = list(ledger["messages"]) if ledger else []
        else:
            # 跨会话只读：逐会话取快照，不阻塞入账
            messages = [
                msg
                for _cid, ledger in list(self._ledgers.items())
                for msg in ledger.get("messages") or []
            ]

        referenced_paths: set[str] = set()
        for msg in messages:
            referenced_paths.update(self._extract_managed_cache_paths_from_message(msg))
        return referenced_paths

    def set_cleanup_busy_check(self, check) -> None:
        """注入「会话是否仍在调度中」的判定函数。"""
        self._cleanup_busy_check = check

    def _is_chat_busy(self, chat_id: str) -> bool:
        """会话是否仍在调度中（防抖记录、秘书单飞、运行中的工作）。"""
        if not chat_id or not self._cleanup_busy_check:
            return False
        try:
            return bool(self._cleanup_busy_check(chat_id))
        except Exception as e:
            logger.debug(f"AngelHeart[{chat_id}]: 查询调度忙闲失败: {e}")
            return False

    def _cleanup_unreferenced_media_cache(self, chat_id: str = ""):
        """登记媒体缓存清理：引用集合在主线程算，删除交执行域。

        会话仍在调度中时只登记待清理，不删文件：运行中的请求与工具续轮
        持有的是请求发出那一刻的图片路径，账本此时折叠消息并不代表文件没人用。
        """
        if self._is_chat_busy(chat_id):
            self._pending_cleanup.add(chat_id)
            logger.debug(f"AngelHeart[{chat_id}]: 会话调度中，媒体缓存清理延后")
            return
        self.image_cache.schedule_cleanup(
            chat_id, self._collect_referenced_cache_paths(chat_id)
        )
        self._pending_cleanup.discard(chat_id)

    def flush_pending_cleanup(self, chat_id: str = "") -> None:
        """调度收口后补做被延后的媒体缓存清理；仍忙则继续留着。"""
        if chat_id:
            targets = [chat_id] if chat_id in self._pending_cleanup else []
        else:
            targets = list(self._pending_cleanup)
        for target in targets:
            if self._is_chat_busy(target):
                continue
            self._cleanup_unreferenced_media_cache(target)

    def _cleanup_removed_messages(
        self,
        chat_id: str,
        removed_messages: List[Dict],
        retained_messages: List[Dict] | None = None,
    ):
        """兼容旧调用：清理账本未引用的媒体缓存。"""
        self._cleanup_unreferenced_media_cache(chat_id)

    def _enforce_total_message_limit(self):
        """全局条数水位：超限时按最旧顺序依次压缩群聊会话，不删消息。

        单会话条数由上下文压缩收口；这里是跨会话的保险丝。
        压不动的会话直接跳过、继续下一个，避免永远卡在同一个会话上。
        """
        # 每条会话的消息列表也拷一份，统计和选候选都基于同一时刻的视图
        snapshot = [
            (chat_id, list(ledger.get("messages") or []))
            for chat_id, ledger in list(self._ledgers.items())
        ]
        total_messages = sum(len(msgs) for _cid, msgs in snapshot)
        if total_messages <= self.TOTAL_MESSAGE_LIMIT:
            return

        # 候选：有消息的群聊会话，按该会话最早消息的 timestamp 排序
        candidates = []
        for chat_id, messages in snapshot:
            if self._is_private_chat_id(chat_id):
                continue
            if not messages:
                continue
            earliest = min(m.get("timestamp", 0) for m in messages)
            candidates.append((earliest, chat_id))

        if not candidates:
            return

        candidates.sort()
        for _earliest, chat_id in candidates:
            if not self.organize_context(chat_id, mode="group_rule"):
                # 这个会话压不动，换下一个
                continue
            total_messages = sum(
                len(ledger.get("messages") or [])
                for _cid, ledger in list(self._ledgers.items())
            )
            if total_messages <= self.TOTAL_MESSAGE_LIMIT:
                logger.info(
                    f"AngelHeart[{chat_id}]: 全局消息数回落到 "
                    f"{total_messages}，停止压缩"
                )
                return

    def add_caption_to_message(
        self, chat_id: str, message_timestamp: float, caption: str
    ) -> bool:
        """
        为指定会话中的特定消息添加图片转述

        Args:
            chat_id: 会话ID
            message_timestamp: 消息时间戳
            caption: 图片转述文本

        Returns:
            bool: 是否成功添加转述
        """
        ledger = self._get_or_create_ledger(chat_id)
        with self._get_chat_lock(chat_id):
            # 查找对应时间戳的消息
            for message in ledger["messages"]:
                if (
                    abs(message.get("timestamp", 0) - message_timestamp) < 0.001
                ):  # 处理浮点数精度
                    message["image_caption"] = caption
                    image_refs = self._extract_image_refs_from_content(
                        message.get("content")
                    )
                    if image_refs:
                        message["image_refs"] = image_refs

                    # 转述成功后，清空图片URL避免重复转述
                    if isinstance(message.get("content"), list):
                        # 移除所有 image_url 组件
                        message["content"] = [
                            item
                            for item in message["content"]
                            if item.get("type") != "image_url"
                        ]
                        logger.debug(
                            f"AngelHeart[{chat_id}]: 已清空图片URL，避免重复转述"
                        )

                    logger.debug(
                        f"AngelHeart[{chat_id}]: 已为消息添加图片转述: {caption[:50]}..."
                    )
                    return True
            return False

    def _extract_image_refs_from_content(self, content) -> List[str]:
        """从消息 content 中提取可用于展示的图片引用路径。"""
        if not isinstance(content, list):
            return []

        refs: List[str] = []
        for item in content:
            if not isinstance(item, dict) or item.get("type") != "image_url":
                continue

            ref = (
                item.get("cache_path")
                or item.get("local_file_path")
                or item.get("original_file_url")
                or item.get("original_url")
            )
            if not ref:
                image_url = item.get("image_url", {})
                if isinstance(image_url, dict):
                    url = image_url.get("url", "")
                    if isinstance(url, str) and url and not url.startswith("data:"):
                        ref = url

            if isinstance(ref, str) and ref:
                refs.append(ref)

        return refs

    def _get_image_item_read_ref(self, item: dict) -> str:
        """提取图片读取引用，优先使用插件缓存路径。"""
        for key in (
            "cache_path",
            "local_file_path",
            "original_file_url",
            "original_url",
        ):
            ref = item.get(key)
            if isinstance(ref, str) and ref:
                return ref

        image_url = item.get("image_url", {})
        if isinstance(image_url, dict):
            ref = image_url.get("url", "")
            if isinstance(ref, str):
                return ref

        return ""

    def _collect_chat_image_refs(self, chat_id: str) -> set[str]:
        """收集本会话账本里出现过的图片引用，作为可查看范围。"""
        ledger = self._get_or_create_ledger(chat_id)
        refs = self._collect_message_image_refs(ledger.get("messages") or [])
        return {self._normalize_image_ref(ref) for ref in refs if ref}

    @staticmethod
    def _normalize_image_ref(ref: str) -> str:
        """把图片引用规范成可比较的键。"""
        value = str(ref or "").strip()
        if value.startswith("file://"):
            parsed = urlparse(value)
            value = unquote(parsed.path or "")
            if os.name == "nt" and re.match(r"^/[A-Za-z]:", value):
                value = value[1:]
        if value.startswith(("http://", "https://", "data:")):
            return value
        try:
            return os.path.normcase(os.path.realpath(value))
        except OSError:
            return os.path.normcase(os.path.normpath(value))

    def _current_model_can_see_images(
        self, chat_id: str, astr_context, selected_provider_id: str | None = None
    ) -> bool:
        """检查本次请求选择的模型，找不到时使用会话模型。"""
        try:
            provider = None
            if isinstance(selected_provider_id, str) and selected_provider_id:
                provider = astr_context.get_provider_by_id(selected_provider_id)
            if not isinstance(provider, Provider):
                provider = astr_context.get_using_provider(chat_id)
        except Exception:
            return False
        if not provider:
            return False
        config = getattr(provider, "provider_config", None) or {}
        try:
            modalities = config.get("modalities", None)
        except AttributeError:
            return False
        if not modalities:
            return True
        return "image" in modalities

    # Provider 普遍接受的图片格式。不在表里的格式不能凭空贴一个 MIME 发出去
    # （字节是 AVIF、标签写 PNG，服务端解析失败同样是 400），得按真实内容重编码。
    _INLINE_IMAGE_MIME = {
        "JPEG": "image/jpeg",
        "PNG": "image/png",
        "WEBP": "image/webp",
        "GIF": "image/gif",
    }

    @classmethod
    def _build_image_content_result(cls, raw_image_data: bytes):
        """把原始图片字节封装成可直接交给多模态模型的内容结果。

        MIME 必须与字节一致：白名单外的格式真实转码成 PNG，解不开的返回 None，
        由调用方给出失败说明——坏图不发出去。
        """
        try:
            with Image.open(io.BytesIO(raw_image_data)) as img:
                image_format = (img.format or "").upper()
                mime_type = cls._INLINE_IMAGE_MIME.get(image_format)
                if mime_type is None:
                    buffer = io.BytesIO()
                    img.convert("RGBA").save(buffer, format="PNG")
                    raw_image_data = buffer.getvalue()
                    mime_type = "image/png"
        except Exception as exc:
            logger.warning(f"AngelHeart: 看图工具无法解码图片: {exc}")
            return None
        encoded = base64.b64encode(raw_image_data).decode("utf-8")
        return CallToolResult(
            content=[ImageContent(type="image", data=encoded, mimeType=mime_type)]
        )

    async def view_chat_image(
        self,
        chat_id: str,
        path: str,
        focus: str = "",
        caption_provider_id: str = "",
        astr_context=None,
        selected_provider_id: str | None = None,
    ):
        """查看本会话聊天记录中出现过的图片。

        只接受本会话账本里登记过的图片引用。当前模型能看图时直接交回图片本体，
        不能看图时退化为文字描述。
        """
        if not isinstance(path, str) or not path.strip():
            return (
                "拒绝：path 为空。需要填本会话图片记录里的完整路径，"
                "例如 [Image Ref 1] 后面那一行。"
            )
        path = path.strip()
        if self._normalize_image_ref(path) not in self._collect_chat_image_refs(
            chat_id
        ):
            return (
                "拒绝：这条路径不在本会话的图片记录里。只能查当前会话历史消息"
                "或当前消息中出现过的图，其它会话的缓存路径、自己拼出的路径都算越界。"
                "改用记录里已有的文字描述；确实需要这张图，就请用户重发一次。"
            )

        raw_image_data = await self._load_image_bytes(path)
        if not raw_image_data:
            return (
                "读取失败：文件不存在或读不出来，这张图的缓存可能已被清理。"
                "改用记录里已有的文字描述；确实需要这张图，就请用户重发一次。"
            )

        if self._current_model_can_see_images(
            chat_id, astr_context, selected_provider_id
        ):
            image_result = self._build_image_content_result(raw_image_data)
            if image_result is None:
                return (
                    "读取失败：文件内容不是有效图片，可能已损坏。"
                    "改用记录里已有的文字描述；确实需要这张图，就请用户重发一次。"
                )
            return image_result

        return await self.describe_image(
            chat_id=chat_id,
            path=path,
            focus=(focus or "").strip() or "描述这张图片的主要内容",
            caption_provider_id=caption_provider_id,
            astr_context=astr_context,
        )

    async def describe_image(
        self,
        chat_id: str,
        path: str,
        focus: str,
        caption_provider_id: str,
        astr_context=None,
    ) -> str:
        """针对单张图片，按关注点返回文字理解结果。

        只作为模型不能看图时的兜底路径使用，调用方已先行校验路径出自本会话账本。
        路径合法性由 ``_load_image_bytes`` 内部的协议白名单、敏感路径拦截、
        大小限制与存在性检查兜底。
        """
        if not isinstance(path, str) or not path.strip():
            return "图片理解失败：path 不能为空。"
        if not isinstance(focus, str) or not focus.strip():
            return "图片理解失败：关注点不能为空。"
        if not caption_provider_id:
            return "图片理解不可用：未配置 image_caption_provider_id。"
        if not astr_context:
            return "图片理解失败：无法获取 AstrBot 上下文。"

        path = path.strip()

        caption_provider = astr_context.get_provider_by_id(caption_provider_id)
        if not caption_provider:
            return "图片理解不可用：找不到已配置的图片理解 Provider。"

        raw_image_data = await self._load_image_bytes(path)
        if not raw_image_data:
            return "图片理解失败：无法读取图片内容。"

        image_data_url = self._build_caption_image_data_url(raw_image_data)
        if not image_data_url:
            image_data_url = self._build_original_image_data_url(raw_image_data)
        if not image_data_url:
            return "图片理解失败：无法编码图片内容。"

        prompt = (
            "请只依据这张图片回答下面的关注点。若图片无法确认，请明确说明无法确认，"
            "不要补充未在图片中出现的内容。\n\n"
            f"关注点：{focus.strip()}"
        )
        try:
            response = await caption_provider.text_chat(
                prompt=prompt,
                image_urls=[image_data_url],
            )
        except Exception as exc:
            logger.warning(f"AngelHeart[{chat_id}]: 按需图片理解失败: {exc}")
            return f"图片理解失败：视觉 Provider 调用异常：{exc}"

        result = str(getattr(response, "completion_text", "") or "").strip()
        if not result:
            return "图片理解失败：视觉 Provider 未返回文字结果。"
        return result

    async def generate_captions_for_chat(
        self, chat_id: str, caption_provider_id: str, astr_context=None
    ) -> int:
        """
        为指定会话中的所有未转述图片生成转述

        Args:
            chat_id: 会话ID
            caption_provider_id: 图片转述Provider ID
            astr_context: AstrBot上下文对象，用于获取Provider

        Returns:
            int: 成功转述的图片数量
        """
        if not astr_context:
            logger.warning(
                f"AngelHeart[{chat_id}]: astr_context 为空，无法进行图片转述"
            )
            return 0

        # 获取转述Provider
        caption_provider = astr_context.get_provider_by_id(caption_provider_id)
        if not caption_provider:
            logger.error(
                f"AngelHeart[{chat_id}]: 无法找到图片转述Provider: {caption_provider_id}"
            )
            return 0

        # 获取配置
        try:
            img_cap_prompt = "这是一张群聊图片，根据情景准确描述该图片"
        except Exception as e:
            logger.error(f"AngelHeart[{chat_id}]: 获取配置失败: {e}")
            return 0

        ledger = self._get_or_create_ledger(chat_id)
        processed_count = 0

        with self._get_chat_lock(chat_id):
            # 确定最近 7 条消息的时间戳边界
            all_messages = ledger["messages"]
            recent_7 = all_messages[-7:] if len(all_messages) > 7 else all_messages
            recent_cutoff_ts = recent_7[0].get("timestamp", 0) if recent_7 else 0

            # 查找所有包含图片且未转述的消息
            messages_needing_caption = []
            expired_messages = []
            for message in all_messages:
                if (
                    message.get("role") == "user"
                    and isinstance(message.get("content"), list)
                    and not message.get("image_caption")
                ):
                    has_image = any(
                        item.get("type") == "image_url" for item in message["content"]
                    )
                    if has_image:
                        if message.get("timestamp", 0) >= recent_cutoff_ts:
                            messages_needing_caption.append(message)
                        else:
                            expired_messages.append(message)

            # 不在最近 7 条消息范围内的图片直接标记过期
            for msg in expired_messages:
                image_refs = self._extract_image_refs_from_content(msg.get("content"))
                if image_refs:
                    msg["image_refs"] = image_refs
                msg["image_caption"] = self.EXPIRED_IMAGE_CAPTION
                if isinstance(msg.get("content"), list):
                    msg["content"] = [
                        item
                        for item in msg["content"]
                        if item.get("type") != "image_url"
                    ]
                processed_count += 1

            if expired_messages:
                logger.info(
                    f"AngelHeart[{chat_id}]: {len(expired_messages)} 条不在最近7条范围内的图片消息已标记过期"
                )

            logger.info(
                f"AngelHeart[{chat_id}]: 找到 {len(messages_needing_caption)} 条需要转述图片的消息"
            )

        # 逐一处理需要转述的消息（在锁外进行异步操作）
        for message in messages_needing_caption:
            try:
                # 提取图片URL - 优先使用原始URL，避免base64数据过长
                image_urls = []
                for item in message["content"]:
                    if item.get("type") == "image_url":
                        read_ref = self._get_image_item_read_ref(item)
                        if read_ref and read_ref != "[IMAGE_PLACEHOLDER]":
                            image_urls.append(read_ref)
                            logger.debug(
                                f"AngelHeart[{chat_id}]: 使用图片缓存引用进行转述: {read_ref[:100]}..."
                            )

                if image_urls:
                    # 我们只处理第一张图片的URL作为缓存键
                    target_url = image_urls[0]
                    final_caption = ""
                    img_dhash = ""
                    raw_image_data = b""

                    # 1. 下载图片并计算 dHash
                    raw_image_data = await self._load_image_bytes(target_url)

                    if not raw_image_data:
                        logger.warning(
                            f"AngelHeart[{chat_id}]: 图片下载失败或内容为空，跳过转述: {target_url[:100]}..."
                        )
                        if not self._apply_broken_image_caption(
                            chat_id,
                            message["timestamp"],
                        ):
                            logger.warning(
                                f"AngelHeart[{chat_id}]: 无法为坏图写入降级转述"
                            )
                        else:
                            processed_count += 1
                        continue

                    img_dhash = self._compute_dhash(raw_image_data)

                    # 2. 查询 SQLite dHash 缓存（在锁保护下执行）
                    if img_dhash:
                        with self._db_lock:
                            self.db_cursor.execute(
                                "SELECT caption FROM image_content_cache WHERE dhash = ?",
                                (img_dhash,),
                            )
                            result = self.db_cursor.fetchone()

                        if result:
                            final_caption = result[0]
                            logger.info(
                                f"AngelHeart[{chat_id}]: 图片转述缓存命中 (dHash: {img_dhash}): {target_url[:50]}..."
                            )

                    if not final_caption:
                        # 3. 缓存未命中，调用 LLM
                        logger.debug(
                            f"AngelHeart[{chat_id}]: 缓存未命中(dHash: {img_dhash})，调用LLM转述URL: {target_url[:50]}..."
                        )
                        caption_input_url = self._build_caption_image_data_url(
                            raw_image_data
                        )
                        if caption_input_url:
                            logger.debug(
                                f"AngelHeart[{chat_id}]: 转述图片已压缩为 WEBP(quality=75, max_side=960)"
                            )
                        else:
                            caption_input_url = self._build_original_image_data_url(
                                raw_image_data
                            )
                            if caption_input_url:
                                logger.debug(
                                    f"AngelHeart[{chat_id}]: 压缩图片失败，回退使用原始 data URL 进行转述"
                                )

                        if not caption_input_url:
                            logger.warning(
                                f"AngelHeart[{chat_id}]: 无法构建可用的图片 data URL，写入降级转述"
                            )
                            if not self._apply_broken_image_caption(
                                chat_id,
                                message["timestamp"],
                            ):
                                logger.warning(
                                    f"AngelHeart[{chat_id}]: 无法为不可编码图片写入降级转述"
                                )
                            else:
                                processed_count += 1
                            continue

                        # 超时/取消遵循上游 Provider 配置，不在插件侧另设时钟。
                        # 上游返回错误时由本消息的异常分支写入坏图降级转述，随后继续主流程。
                        llm_resp = await caption_provider.text_chat(
                            prompt=img_cap_prompt,
                            image_urls=[caption_input_url],
                        )

                        if llm_resp and llm_resp.completion_text:
                            final_caption = llm_resp.completion_text.strip()

                            # 4. 结果存入 SQLite dHash 缓存（在锁保护下执行）
                            if img_dhash:
                                try:
                                    with self._db_lock:
                                        self.db_cursor.execute(
                                            "INSERT OR REPLACE INTO image_content_cache (dhash, caption, timestamp) VALUES (?, ?, ?)",
                                            (img_dhash, final_caption, time.time()),
                                        )
                                        self.db_conn.commit()
                                    logger.info(
                                        f"AngelHeart[{chat_id}]: 新图片转述已缓存 (dHash: {img_dhash}): {target_url[:50]}..."
                                    )
                                except sqlite3.IntegrityError:
                                    logger.debug(
                                        f"AngelHeart[{chat_id}]: 缓存写入冲突，已忽略"
                                    )
                            else:
                                logger.warning(
                                    f"AngelHeart[{chat_id}]: 图片dHash为空，无法写入缓存"
                                )
                        else:
                            logger.warning(f"AngelHeart[{chat_id}]: 图片转述返回空结果")
                            if not self._apply_broken_image_caption(
                                chat_id,
                                message["timestamp"],
                            ):
                                logger.warning(
                                    f"AngelHeart[{chat_id}]: 无法为空转述结果写入降级转述"
                                )
                            else:
                                processed_count += 1

                    # 5. 将最终的转述结果（来自缓存或LLM）添加到消息中
                    if final_caption:
                        if self.add_caption_to_message(
                            chat_id, message["timestamp"], final_caption
                        ):
                            processed_count += 1
                            logger.info(
                                f"AngelHeart[{chat_id}]: 图片转述成功: {final_caption[:50]}..."
                            )
                        else:
                            logger.warning(
                                f"AngelHeart[{chat_id}]: 无法为消息添加转述结果"
                            )

            except Exception as e:
                logger.error(f"AngelHeart[{chat_id}]: 图片转述失败: {e}")
                # 上游已按自身配置结束并返回错误：本地写入降级转述，避免同一坏图反复请求。
                if self._apply_broken_image_caption(chat_id, message["timestamp"]):
                    processed_count += 1
                else:
                    logger.warning(
                        f"AngelHeart[{chat_id}]: 图片转述异常后无法写入降级转述"
                    )
                continue

        if processed_count > 0:
            logger.info(
                f"AngelHeart[{chat_id}]: 图片转述完成，共处理 {processed_count} 张图片"
            )

        return processed_count

    def should_process_images(self, chat_id: str, astr_context=None) -> bool:
        """
        判断是否需要为当前会话进行图片转述

        Args:
            chat_id: 会话ID
            astr_context: AstrBot上下文对象，用于获取Provider信息

        Returns:
            bool: 是否需要处理图片
        """
        try:
            # 1. 检查会话中是否有需要转述的图片
            historical_context, recent_dialogue, _ = self.get_context_snapshot(chat_id)
            all_messages = historical_context + recent_dialogue

            has_images_needing_caption = False
            for message in all_messages:
                if (
                    message.get("role") == "user"  # 只检查用户消息
                    and isinstance(message.get("content"), list)
                    and not message.get("image_caption")
                ):  # 还没有转述
                    # 检查是否包含图片
                    has_image = any(
                        item.get("type") == "image_url" for item in message["content"]
                    )
                    if has_image:
                        has_images_needing_caption = True
                        break

            if not has_images_needing_caption:
                logger.debug(f"AngelHeart[{chat_id}]: 会话中无需转述的图片")
                return False

            # 2. 检查当前使用的Provider是否支持图片
            if astr_context:
                try:
                    current_provider = astr_context.get_using_provider(chat_id)
                    if current_provider:
                        modalities = current_provider.provider_config.get(
                            "modalities", None
                        )
                        if (
                            not modalities
                            or not isinstance(modalities, list)
                            or "image" in modalities
                        ):
                            logger.debug(
                                f"AngelHeart[{chat_id}]: 当前Provider支持图片，无需转述"
                            )
                            return False
                except Exception:
                    # 如果获取当前Provider失败，保守处理，继续进行转述
                    logger.debug(
                        f"AngelHeart[{chat_id}]: 无法确定当前Provider能力，继续进行图片转述"
                    )

            # 3. 有图片且当前Provider不支持图片，需要转述
            logger.debug(f"AngelHeart[{chat_id}]: 发现需要转述的图片，准备进行图片转述")
            return True

        except Exception as e:
            logger.error(f"AngelHeart[{chat_id}]: 检查图片转述条件时发生错误: {e}")
            # 出错时保守处理，不进行转述
            return False

    async def process_image_captions_if_needed(
        self, chat_id: str, caption_provider_id: str, astr_context=None
    ) -> int:
        """
        如果需要，为指定会话中的图片生成转述（一步完成检查+处理）

        Args:
            chat_id: 会话ID
            caption_provider_id: 图片转述Provider ID
            astr_context: AstrBot上下文对象

        Returns:
            int: 成功转述的图片数量（如果不需要转述则返回0）
        """
        if not caption_provider_id:
            logger.debug(f"AngelHeart[{chat_id}]: 未配置图片转述Provider，跳过图片转述")
            return 0

        if self.should_process_images(chat_id, astr_context):
            return await self.generate_captions_for_chat(
                chat_id, caption_provider_id, astr_context
            )

        return 0

    def _should_compress(self, chat_id: str) -> bool:
        """
        判断指定会话是否需要进行上下文压缩。

        触发条件（满足任一即触发）：
        1. 当前Token数达到有效上限的配置阈值
        2. 距离上次压缩超过遗忘时间上限（默认1天）

        Args:
            chat_id: 会话ID

        Returns:
            bool: 是否需要压缩
        """
        max_tokens = self._get_effective_max_conversation_tokens(chat_id)
        if max_tokens <= 0:
            # 禁用了Token限制，仅检查时间条件
            return self._is_forgetting_timeout(chat_id)

        # 条件1：Token达到配置阈值
        current_tokens = self._estimate_tokens(chat_id)
        threshold_ratio = self.config_manager.context_compression_threshold
        threshold = int(max_tokens * threshold_ratio)
        if current_tokens >= threshold:
            return True

        # 条件2：遗忘时间超限
        return self._is_forgetting_timeout(chat_id)

    def _get_effective_max_conversation_tokens(self, chat_id: str) -> int:
        """
        获取当前会话的有效上下文上限。

        优先读取会话绑定模型的 max_context_tokens，并与插件配置的
        max_conversation_tokens 取较小正数。插件配置为 0 时表示不设置
        插件侧上限，仅使用模型上限；两者都不可用时禁用 Token 触发。
        """
        configured_limit = self.config_manager.max_conversation_tokens
        provider_limit = self._get_provider_max_context_tokens(chat_id)

        limits = [
            int(limit)
            for limit in (configured_limit, provider_limit)
            if isinstance(limit, (int, float)) and limit > 0
        ]
        if not limits:
            return 0

        effective_limit = min(limits)
        if (
            provider_limit
            and configured_limit
            and provider_limit > 0
            and configured_limit > 0
        ):
            logger.debug(
                f"AngelHeart[{chat_id}]: 上下文上限取较小值 "
                f"(插件={configured_limit}, 模型={provider_limit}, 生效={effective_limit})"
            )
        return effective_limit

    def _get_provider_max_context_tokens(self, chat_id: str) -> int:
        """读取当前会话绑定模型的上下文上限，读取失败或未配置时返回 0。"""
        if not self.astr_context:
            return 0

        try:
            provider = self.astr_context.get_using_provider(chat_id)
            if not provider:
                return 0

            provider_config = getattr(provider, "provider_config", {}) or {}
            if not isinstance(provider_config, dict):
                return 0

            value = provider_config.get("max_context_tokens", 0)
            if isinstance(value, str):
                value = value.strip()
                if not value:
                    return 0
                return int(value)
            if isinstance(value, (int, float)):
                return int(value)
        except Exception as e:
            logger.debug(f"AngelHeart[{chat_id}]: 读取模型上下文上限失败: {e}")

        return 0

    def _is_forgetting_timeout(self, chat_id: str) -> bool:
        """
        检查是否超过遗忘时间上限。

        Args:
            chat_id: 会话ID

        Returns:
            bool: 是否超时需要强制压缩
        """
        forgetting_timeout = self.config_manager.context_forgetting_timeout
        if forgetting_timeout <= 0:
            return False

        last_time = self._last_compression_time.get(chat_id, 0.0)
        if last_time == 0.0:
            # 从未压缩过，检查会话中最早消息的时间
            ledger = self._get_or_create_ledger(chat_id)
            with self._get_chat_lock(chat_id):
                messages = ledger["messages"]
                if not messages:
                    return False
                earliest_ts = messages[0].get("timestamp", 0)
                # 如果最早消息距今超过遗忘时间，需要压缩
                return (time.time() - earliest_ts) > forgetting_timeout
        else:
            return (time.time() - last_time) > forgetting_timeout

    def _count_message_tokens(self, msg: Dict) -> int:
        """
        估算单条消息的Token数量。

        Args:
            msg: 消息字典

        Returns:
            int: 估算的Token数量
        """
        total = 0
        content = msg.get("content", "")

        if isinstance(content, str):
            total += self._count_tokens_in_text(content)
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, dict):
                    item_type = item.get("type", "")
                    if item_type == "text":
                        total += self._count_tokens_in_text(item.get("text", ""))
                    elif item_type == "image_url":
                        total += 85

        # 计算其他字符串字段
        for key, value in msg.items():
            if key not in ["content", "timestamp", "is_processed"] and isinstance(
                value, str
            ):
                total += self._count_tokens_in_text(value)

        if msg.get("role") != "assistant":
            total += self._count_tokens_in_text(format_reply_metadata(msg))

        return total

    def _estimate_tokens(self, chat_id: str) -> int:
        """
        估算当前会话的Token数量

        Args:
            chat_id: 会话ID

        Returns:
            int: 估算的Token数量
        """
        ledger = self._get_or_create_ledger(chat_id)
        with self._get_chat_lock(chat_id):
            total_tokens = 0
            messages = ledger["messages"]

            for msg in messages:
                # 获取消息内容
                content = msg.get("content", "")

                if isinstance(content, str):
                    # 如果是字符串，直接计算
                    total_tokens += self._count_tokens_in_text(content)
                elif isinstance(content, list):
                    # 如果是列表，遍历每个元素
                    for item in content:
                        if isinstance(item, dict):
                            item_type = item.get("type", "")
                            if item_type == "text":
                                text = item.get("text", "")
                                total_tokens += self._count_tokens_in_text(text)
                            elif item_type == "image_url":
                                # 图片内容估算为固定Token数
                                total_tokens += 85  # OpenAI的图片Token估算

                # 添加其他字段的Token估算
                for key, value in msg.items():
                    if key not in [
                        "content",
                        "timestamp",
                        "is_processed",
                    ] and isinstance(value, str):
                        total_tokens += self._count_tokens_in_text(value)

                if msg.get("role") != "assistant":
                    total_tokens += self._count_tokens_in_text(
                        format_reply_metadata(msg)
                    )

            logger.info(
                f"AngelHeart[{chat_id}]: 上下文Token测算完成，"
                f"当前Token数={total_tokens}，消息数={len(messages)}"
            )
            return total_tokens

    def _count_tokens_in_text(self, text: str) -> int:
        """
        计算文本中的Token数量

        Args:
            text: 要计算的文本

        Returns:
            int: Token数量
        """
        if not text:
            return 0

        # 基于中英文字符不同权重的Token估算逻辑
        chinese_chars = 0
        english_chars = 0

        for char in text:
            # 中文字符（包括中文标点）
            if "\u4e00" <= char <= "\u9fff" or char in '，。！？；：""（）【】《》':
                chinese_chars += 1
            else:
                english_chars += 1

        # 估算规则（用户提供）：
        # 1. 中文字符：每个字符约0.6个Token
        # 2. 英文字符：每个字符约0.3个Token
        # 3. 总Token数向上取整
        tokens = chinese_chars * 0.6 + english_chars * 0.3

        return int(tokens) + (1 if tokens % 1 > 0 else 0)

    def close(self) -> None:
        """释放全部内存账本与 SQLite 句柄；允许重复调用。"""
        # 卸载路径上不会再有入账，直接清空
        self._ledgers.clear()
        self._quote_cursors.clear()
        self._last_compression_time.clear()
        self._compression_locks.clear()
        self._chat_locks.clear()

        with self._db_lock:
            cursor = self.db_cursor
            connection = self.db_conn
            self.db_cursor = None
            self.db_conn = None
            if cursor is not None:
                try:
                    cursor.close()
                except sqlite3.Error:
                    pass
            if connection is not None:
                try:
                    connection.close()
                except sqlite3.Error:
                    pass

        # 媒体执行域收尾：等已提交的删除任务做完，避免重载时丢任务或残留线程
        self.image_cache.shutdown(wait=True)

    BROKEN_IMAGE_CAPTION = "图裂了，图片无法打开，可能是网络问题或者格式不支持"
    EXPIRED_IMAGE_CAPTION = "因为时间问题，图片缓存内容已经丢失"
