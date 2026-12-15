"""
MessageProcessor - 前台消息处理器
负责将 ConversationLedger 中的内部消息格式转换为上游 LLM 请求的 context 消息格式。

主要转换逻辑：
1. 识别工具调用/结果消息：保持原始结构，确保兼容性
2. 图片转述处理：使用 ConversationLedger 中已生成的 image_caption，移除原始图片组件
3. 文本格式化：为消息添加结构化标签，增强 LLM 对上下文的理解
4. 内容标准化：统一 content 字段格式，兼容纯文本和多模态模型

输入：conversation_ledger.py 中的原始消息字典
输出：上游 Provider 可用的标准化 context 消息字典
"""

import copy
from typing import Any, List, Dict

from astrbot.api import logger

from .utils import format_message_to_text
from .utils.message_utils import serialize_content_parts


class MessageProcessor:
    """
    前台消息处理器 - 负责将 ConversationLedger 的内部消息转换为上游 context 消息

    转换职责：
    - 工具调用识别与保留：保持 assistant 角色的 tool_calls 结构
    - 工具结果透传：保持 tool 角色的结果消息原样传递
    - 图片转述处理：使用 ConversationLedger 中已生成的 image_caption，移除原始图片组件，适配纯文本模型
    - 文本格式化：为消息添加结构化包装标签，区分历史/最新消息
    - 多模态内容构建：整合文本描述与原始图片组件，支持图片模型

    输入消息来自 conversation_ledger.py 的 get_context_snapshot() 方法
    输出用于 rewrite_prompt_for_llm() 方法构建完整的 LLM 请求体
    """

    def __init__(self, alias: str):
        self.alias = alias

    def process_message(
        self, msg: Dict[str, Any], keep_image_body: bool = True
    ) -> Dict[str, Any]:
        """
        处理单条消息，将 ConversationLedger 内部格式转换为上游 context 消息

        Args:
            msg: ConversationLedger 中的原始消息字典，包含 role, content, timestamp, image_caption 等字段
            keep_image_body: 是否保留图片本体。为 False 时只留 ``[Image Ref n]``
                路径行，图片块不进 content；哪些消息保留由请求重建决定。

        Returns:
            处理后的消息字典，标准化为上游 Provider 可接受的格式：
            - 工具调用消息：保持 tool_calls 结构，转换为字典格式
            - 工具结果消息：保持原样传递
            - 普通消息：使用已有的图片转述，文本格式化，构建多模态/纯文本 content
        """
        # 检查是否为原生工具调用或结果，如果是，则直接保留
        if self._is_tool_call(msg):
            return self._handle_tool_call(msg)
        if self._is_tool_result(msg):
            return self._handle_tool_result(msg)

        # 处理普通消息
        return self._handle_regular_message(msg, keep_image_body)

    def _is_tool_call(self, msg: Dict[str, Any]) -> bool:
        """判断是否为工具调用消息"""
        return msg.get("role") == "assistant" and msg.get("tool_calls")

    def _is_tool_result(self, msg: Dict[str, Any]) -> bool:
        """判断是否为工具结果消息"""
        return msg.get("role") == "tool"

    def _handle_tool_call(self, msg: Dict[str, Any]) -> Dict[str, Any]:
        """处理工具调用消息"""
        dict_msg = msg.copy()
        # 使用 .model_dump() 将 Pydantic 对象转换为字典
        tool_calls = msg.get("tool_calls", [])
        if tool_calls and hasattr(tool_calls[0], 'model_dump'):
            dict_msg["tool_calls"] = [tc.model_dump() for tc in tool_calls]
        return dict_msg

    def _handle_tool_result(self, msg: Dict[str, Any]) -> Dict[str, Any]:
        """处理工具结果消息（通常已经是字典，直接返回）"""
        return msg.copy()

    def _handle_regular_message(
        self, msg: Dict[str, Any], keep_image_body: bool = True
    ) -> Dict[str, Any]:
        """处理普通消息（使用已有的图片转述、文本格式化等）"""
        role = msg.get("role", "user")

        # assistant 常规消息必须保留原始结构，避免丢失 think / 多模态 parts。
        # 助理的历史原文不注入任何消息 ID：那是它自己的话，不需要被引用，
        # 注进去反而会让它把 [本消息 ID: …] 当成回复格式去模仿。
        if role == "assistant":
            original_content = msg.get("content", [])
            if isinstance(original_content, str):
                return {"role": role, "content": original_content}
            return {"role": role, "content": self._normalize_content(original_content)}

        # 预处理消息内容：使用已有的图片转述和多模态内容
        processed_msg = copy.deepcopy(msg)
        original_content = processed_msg.get("content", [])

        # 标准化 content 为列表格式
        content_list = self._normalize_content(original_content)

        # 使用 ConversationLedger 中已生成的图片转述
        image_caption = processed_msg.get("image_caption")
        if image_caption:
            content_list = self._remove_image_components(content_list)

        # 更新消息内容为处理后的列表
        processed_msg["content"] = content_list

        # 调用文本格式化工具生成结构化文本
        xml_content = format_message_to_text(processed_msg, self.alias)

        # 提取原始的图片组件
        image_components = self._extract_image_components(original_content)
        image_ref_text = self._build_image_refs_text(image_components)

        # 构建最终内容
        # 用户消息：无图片（或不保留图片本体）-> 只有文本块，有图片 -> 多模态列表
        if not image_components or not keep_image_body:
            final_content = [{"type": "text", "text": xml_content}]
            if image_ref_text:
                final_content.append({"type": "text", "text": image_ref_text})
        else:
            # 只有用户消息且包含图片时，返回多模态列表
            final_content = [{"type": "text", "text": xml_content}]
            if image_ref_text:
                final_content.append({"type": "text", "text": image_ref_text})
            final_content.extend(image_components)

        return {
            "role": role,
            "content": final_content
        }

    def _normalize_content(self, content: Any) -> List[Dict[str, Any]]:
        """标准化 content 为列表格式"""
        if isinstance(content, str):
            return [{"type": "text", "text": content}]
        elif isinstance(content, list):
            normalized = serialize_content_parts(content)
            return normalized if isinstance(normalized, list) else []
        else:
            return [{"type": "text", "text": str(content)}]

    def _remove_image_components(self, content_list: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """移除图片组件，仅保留原有文本内容。"""
        return [item for item in content_list if item.get("type") != "image_url"]

    def _extract_image_components(self, original_content: Any) -> List[Dict[str, Any]]:
        """从原始内容中提取图片组件"""
        if not isinstance(original_content, list):
            return []

        return [
            item for item in original_content
            if item.get("type") == "image_url"
        ]

    def _build_image_refs_text(self, image_components: List[Dict[str, Any]]) -> str:
        """将图片组件中的可用引用拼接为文本，确保历史消息中也可见。"""
        if not image_components:
            return ""

        refs = []
        for item in image_components:
            if not isinstance(item, dict):
                continue
            # 缓存写入失败时这几个字段存的是完整 data URI，不能抄进路径行
            image_url = item.get("image_url", {})
            candidates = (
                item.get("cache_path"),
                item.get("local_file_path"),
                item.get("original_file_url"),
                item.get("original_url"),
                image_url.get("url") if isinstance(image_url, dict) else None,
            )
            ref = next(
                (
                    value
                    for value in candidates
                    if isinstance(value, str) and value and not value.startswith("data:")
                ),
                "",
            )

            # 没有本地路径的图（缓存写入失败）也占一行：滑出保留范围后不至于无痕，
            # 模型至少知道这里有过一张看不到的图
            refs.append(ref or "(未缓存，无法查看)")

        if not refs:
            return ""

        lines = [f"[Image Ref {idx}] {ref}" for idx, ref in enumerate(refs, start=1)]
        return "\n".join(lines)


# 工具调用缺失回执时的占位内容。上游要求每个 function_call 恰好一条
# function_call_output，缺一条就整次请求 400。
TOOL_RESULT_PLACEHOLDER = "no reply"


def _get_tool_call_id(tool_call: Any) -> str:
    """兼容 dict 与 Pydantic 对象两种 tool_call 形态。"""
    if isinstance(tool_call, dict):
        call_id = tool_call.get("id")
    else:
        call_id = getattr(tool_call, "id", None)
    return str(call_id) if call_id else ""


def _get_tool_call_name(tool_call: Any) -> str:
    """取工具名；dict 与 Pydantic 对象两种形态都认。"""
    function = (
        tool_call.get("function")
        if isinstance(tool_call, dict)
        else getattr(tool_call, "function", None)
    )
    if isinstance(function, dict):
        name = function.get("name")
    else:
        name = getattr(function, "name", None)
    return str(name) if name else ""


def _call_pairing_key(raw_id: str, name: str, message_index: int, call_index: int) -> str:
    """真实 id 用 id 当配对键；空 id 或等于工具名的兜底 id 按位置生成键。

    Gemini 原生常常不回 functionCall.id，AstrBot 会用工具名兜底。同名工具
    调两次就会拿到相同的兜底值，那不是真重复，不能按 id 撞车丢掉。
    """
    if raw_id and raw_id != name:
        return f"id:{raw_id}"
    return f"anon:{message_index}:{call_index}:{name}"


def ensure_tool_call_pairing(contexts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """保证每个 function_call 恰好对应一条 function_call_output。

    账本里的工具链来源不止一处：主链路完成点落账、子代理完成点落账、
    冷启动从官方会话历史补种。任一来源错位，都可能让同一次调用出现两条
    回执，或只有调用没有回执。上游对这两种情况都会直接拒绝请求：
    Duplicate function_call_output / each function_call must have exactly
    one matching function_call_output。

    这里按出现顺序重排一遍，规则只有三条：
    1. 同一次调用的重复回执、找不到对应调用的孤立回执，一律丢弃；
    2. 同一个真实调用 id 重复出现在多条 assistant 消息里，只认第一条；
       空 id 与等于工具名的兜底 id 不算重复；
    3. 调用缺回执时补一条 no reply，保证闭合链完整。

    顺序不做任何调整：补出来的回执紧跟在它所属的调用之后，不改变原有
    对话次序，也不影响前缀缓存。
    """
    normalized: List[Dict[str, Any]] = []
    pending: List[Dict[str, Any]] = []
    answered: set[str] = set()
    seen_calls: set[str] = set()
    dropped_outputs = 0
    dropped_calls = 0

    def _flush_pending() -> None:
        for entry in pending:
            if entry["key"] in answered:
                continue
            normalized.append(
                {
                    "role": "tool",
                    "tool_call_id": entry["raw_id"],
                    "content": TOOL_RESULT_PLACEHOLDER,
                }
            )
            answered.add(entry["key"])
        pending.clear()

    for message_index, item in enumerate(contexts):
        if not isinstance(item, dict):
            normalized.append(item)
            continue

        role = item.get("role")

        if role == "tool":
            raw_call_id = item.get("tool_call_id")
            call_id = str(raw_call_id) if raw_call_id else ""
            matched = None
            if call_id:
                for entry in pending:
                    if entry["key"] not in answered and entry["raw_id"] == call_id:
                        matched = entry
                        break
            if matched is None:
                dropped_outputs += 1
                continue
            normalized.append(item)
            answered.add(matched["key"])
            continue

        _flush_pending()

        if role != "assistant" or not item.get("tool_calls"):
            normalized.append(item)
            continue

        kept_calls = []
        message_dropped_calls = 0
        for call_index, tool_call in enumerate(item["tool_calls"]):
            raw_id = _get_tool_call_id(tool_call)
            name = _get_tool_call_name(tool_call)
            key = _call_pairing_key(raw_id, name, message_index, call_index)
            if key.startswith("id:") and key in seen_calls:
                dropped_calls += 1
                message_dropped_calls += 1
                continue
            seen_calls.add(key)
            pending.append({"key": key, "raw_id": raw_id})
            kept_calls.append(tool_call)

        if message_dropped_calls and not kept_calls:
            # 整条消息的调用全是重复的：去掉 tool_calls，保留文本内容；
            # 连内容都没有就整条丢弃，避免下印发一条空的 assistant 消息。
            stripped = {k: v for k, v in item.items() if k != "tool_calls"}
            if stripped.get("content"):
                normalized.append(stripped)
            continue

        if len(kept_calls) != len(item["tool_calls"]):
            item = {**item, "tool_calls": kept_calls}
        normalized.append(item)

    _flush_pending()

    if dropped_outputs or dropped_calls:
        logger.debug(
            f"工具链收口: 丢弃重复/孤立回执 {dropped_outputs} 条, 丢弃重复调用 {dropped_calls} 条"
        )

    return normalized
