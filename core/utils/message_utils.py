"""
AngelHeart 插件 - 消息处理相关工具函数
"""

import hashlib
import json
from collections import Counter
from typing import Any

from .xml_formatter import format_message_to_text

# 条件导入：当缺少astrbot依赖时使用Mock
from astrbot.api import logger


def message_dedup_key(message: dict) -> str:
    """优先用原始 ID；无 ID 时以稳定消息内容生成补种去重键。

    AstrBot 官方会话历史存的是 provider 消息格式，没有平台 message_id，
    补种时只能靠内容识别同一条消息。时间戳在官方历史里每次读取都会重建，
    不能作为身份，因此排除在外。
    """
    source_id = str(message.get("source_message_id", "") or "")
    if source_id:
        return f"id:{source_id}"
    identity = {
        key: message.get(key)
        for key in (
            "role",
            "content",
            "sender_id",
            "sender_name",
            "source",
            "kind",
            "tool_calls",
            "tool_call_id",
        )
    }
    if message.get("source") != "astrbot_conversation":
        identity["timestamp"] = message.get("timestamp", 0)
    serialized = json.dumps(identity, ensure_ascii=False, sort_keys=True, default=str)
    return "hash:" + hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def prune_old_messages(
    cached_messages: list[dict], db_history: list[dict]
) -> list[dict]:
    """
    从 cached_messages 中移除已经存在于 db_history 中的消息，实现智能剪枝。
    为了高效去重，我们使用消息的时间戳作为唯一标识符。

    Args:
        cached_messages (List[Dict]): 前台缓存的最新消息列表。
        db_history (List[Dict]): 数据库中的历史消息列表。

    Returns:
        List[Dict]: 经过剪枝后，只包含新消息的列表。
    """
    # 1. 构建历史消息时间戳集合
    history_timestamps = {
        msg.get("timestamp") for msg in db_history if msg.get("timestamp")
    }

    # 2. 过滤缓存消息，只保留时间戳不在历史集合中的消息
    recent_dialogue = [
        msg for msg in cached_messages if msg.get("timestamp") not in history_timestamps
    ]

    return recent_dialogue


def format_message_for_llm(msg: dict, alias: str) -> str:
    """
    按照轻量模型能看到的格式格式化消息。
    生成文本格式，供上层调用者决定是否添加 XML 包裹。

    Args:
        msg (dict): 消息字典，包含 role, content, sender_name, sender_id, timestamp 等字段。
        alias (str): AI 的昵称，用于格式化助理消息。

    Returns:
        str: 格式化后的消息字符串。
    """
    return format_message_to_text(msg, alias)


def serialize_message_chain(message_chain) -> list:
    """
    将 AstrBot 的 MessageChain 序列化为符合多模态标准的字典列表。

    Args:
        message_chain: AstrBot 的 MessageChain 对象

    Returns:
        list: 序列化后的内容列表，例如 [{"type": "text", "text": "..."}, {"type": "image_url", "image_url": {"url": "..."}}]
    """
    if not message_chain:
        return []

    serialized_content = []

    # 条件导入 AstrBot 的消息组件
    try:
        from astrbot.core.message.components import Plain, Image
    except ImportError:
        logger.warning("无法导入 AstrBot 消息组件，serialize_message_chain 将无法处理图片")
        Plain = None
        Image = None

    for component in message_chain:
        # 处理纯文本组件
        if Plain and isinstance(component, Plain):
            if component.text:
                serialized_content.append({
                    "type": "text",
                    "text": component.text
                })
        # 处理图片组件
        elif Image and isinstance(component, Image):
            # 优先使用 file 字段，如果为空则尝试 path 字段
            image_url = component.file or getattr(component, 'path', '')
            if image_url:
                serialized_content.append({
                    "type": "image_url",
                    "image_url": {
                        "url": image_url
                    }
                })
        # 处理其他未知组件，尝试转换为文本
        else:
            try:
                # 尝试获取组件的文本表示
                component_text = str(component)
                if component_text:
                    serialized_content.append({
                        "type": "text",
                        "text": component_text
                    })
            except Exception as e:
                logger.warning(f"无法序列化未知组件类型: {type(component).__name__}, 错误: {e}")

    return serialized_content


def serialize_content_parts(content: Any) -> Any:
    """将 AstrBot 的 content parts 统一序列化为可入账的基础结构。"""
    if isinstance(content, list):
        serialized = []
        for item in content:
            if isinstance(item, dict):
                serialized.append(item.copy())
            elif hasattr(item, "model_dump_for_context"):
                serialized.append(item.model_dump_for_context())
            elif hasattr(item, "model_dump"):
                serialized.append(item.model_dump())
            else:
                serialized.append({"type": "text", "text": str(item)})
        return serialized
    return content


def history_message_blocks(messages: list[dict]) -> list[list[dict]]:
    """Keep a historical assistant call and its consecutive results together.

    This only groups existing records; it never invents a call or executes one.
    An already orphaned result remains a single record for the history-output
    repair below, which preserves its content as explicitly historical text.
    """
    blocks = []
    index = 0
    while index < len(messages):
        message = messages[index]
        end = index + 1
        if message.get("role") == "assistant" and message.get("tool_calls"):
            while end < len(messages) and messages[end].get("role") == "tool":
                end += 1
        blocks.append(messages[index:end])
        index = end
    return blocks


def retain_complete_history_blocks(
    source: list[dict], selected: list[dict]
) -> list[dict]:
    """Remove whole exchanges when a message/token cutoff splits their block.

    Selection still uses the caller's existing budgets and ordinary-message
    rules. A tool exchange that does not fit must not leak a partial suffix.
    Original objects are retained so callers can account for discarded records
    in their summaries and media-reference cleanup.
    """
    selected_ids = {id(message) for message in selected}
    complete_ids = set()
    for block in history_message_blocks(source):
        if all(id(message) in selected_ids for message in block):
            complete_ids.update(id(message) for message in block)
    return [message for message in selected if id(message) in complete_ids]


def _history_result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return json.dumps(serialize_content_parts(content), ensure_ascii=False, default=str)


def normalize_history_tool_pairs(messages: list[dict]) -> list[dict]:
    """Repair historical protocol records without replaying external actions.

    Valid closed exchanges (including reasoning parts) pass through unchanged.
    A missing call/result is represented as a labeled historical text record;
    duplicate result fragments of a valid call are combined into one result.
    This function is for the saved-history boundary, never the running agent's
    current tool request/output chain.
    """
    repaired = []
    seen_call_ids = set()
    repaired_count = 0
    for block in history_message_blocks(messages):
        head = block[0]
        calls = head.get("tool_calls") if head.get("role") == "assistant" else None
        if calls:
            calls = serialize_content_parts(calls)
            call_records = calls if isinstance(calls, list) else []
            call_ids = [call.get("id") for call in call_records if isinstance(call, dict)]
            result_ids = [message.get("tool_call_id") for message in block[1:]]
            valid = (
                isinstance(calls, list)
                and len(call_ids) == len(calls)
                and bool(call_ids)
                and all(isinstance(call_id, str) and call_id for call_id in call_ids)
                and len(set(call_ids)) == len(call_ids)
                and not (set(call_ids) & seen_call_ids)
                and all(isinstance(call_id, str) and call_id for call_id in result_ids)
                and set(result_ids) == set(call_ids)
                and all(
                    isinstance(call.get("function"), dict)
                    and isinstance(call["function"].get("name"), str)
                    and bool(call["function"]["name"])
                    and isinstance(call["function"].get("arguments"), str)
                    for call in calls
                )
            )
            if valid:
                seen_call_ids.update(call_ids)
                repaired.append(head)
                result_positions = {}
                result_fragments = {}
                for message in block[1:]:
                    call_id = message.get("tool_call_id")
                    fragment = _history_result_text(message.get("content", ""))
                    if call_id not in result_positions:
                        result_positions[call_id] = len(repaired)
                        result_fragments[call_id] = {fragment}
                        repaired.append(message)
                        continue
                    position = result_positions[call_id]
                    previous = repaired[position]
                    if fragment not in result_fragments[call_id]:
                        result_fragments[call_id].add(fragment)
                        merged = dict(previous)
                        merged["content"] = (
                            _history_result_text(previous.get("content", ""))
                            + "\n[同次历史工具调用的补充结果]\n"
                            + _history_result_text(message.get("content", ""))
                        )
                        repaired[position] = merged
                    repaired_count += 1
                continue

            # Keep existing assistant content/reasoning and the original call
            # record as text; do not fabricate a missing protocol output.
            converted = dict(head)
            converted.pop("tool_calls", None)
            converted.pop("is_structured_toolcall", None)
            note = "[历史工具调用记录；配套结果不完整或调用标识重复]\n" + json.dumps(
                calls, ensure_ascii=False, default=str
            )
            content = converted.get("content")
            if isinstance(content, list):
                converted["content"] = serialize_content_parts(content) + [
                    {"type": "text", "text": note}
                ]
            else:
                converted["content"] = (
                    (_history_result_text(content) + "\n") if content is not None else ""
                ) + note
            repaired.append(converted)
            repaired_count += 1
            results = block[1:]
        else:
            results = block

        for message in results:
            if message.get("role") != "tool":
                repaired.append(message)
                continue
            converted = dict(message)
            converted["role"] = "user"
            converted.pop("tool_call_id", None)
            converted.pop("is_structured_toolcall", None)
            converted["kind"] = "historical_tool_result"
            converted["sender_name"] = "historical_tool_result"
            converted["content"] = (
                "[历史工具结果；原调用记录缺失或不完整]\n"
                + _history_result_text(message.get("content", ""))
            )
            repaired.append(converted)
            repaired_count += 1

    if repaired_count:
        # Counts only: tool arguments/results may contain private data.
        logger.warning("AngelHeart: 已将 %s 条不完整或重复的历史工具记录整理为有效上下文", repaired_count)
    return repaired


def _is_real_call_id(call_id: Any, name: Any) -> bool:
    """空 id 或等于工具名的兜底 id 都不是真实调用标识。"""
    return isinstance(call_id, str) and bool(call_id) and call_id != name


def _history_content_has_text(content: Any) -> bool:
    """判断历史消息内容里有没有可见文本（只有 think 的不算）。"""
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        return any(
            isinstance(part, dict)
            and part.get("type") == "text"
            and str(part.get("text") or "").strip()
            for part in content
        )
    return bool(content)


def drop_invalid_history_tool_blocks(messages: list[dict]) -> list[dict]:
    """Gemini 协议用：不完整或重复的历史工具块直接删除，不转纯文本。

    合法闭合块（含思考与多模态载荷）原样通过。调用 id 为空或等于工具名的
    视为「无 id」，按出现顺序配对，不算重复；只有真实 id 撞车或配对缺失时
    才判整块无效。被删块只保留 assistant 原本的文本内容，不伪造回执。
    """
    kept: list[dict] = []
    seen_real_ids: set[str] = set()
    dropped = 0
    for block in history_message_blocks(messages):
        head = block[0]
        calls = head.get("tool_calls") if head.get("role") == "assistant" else None
        if not calls:
            for message in block:
                if message.get("role") == "tool":
                    dropped += 1
                    continue
                kept.append(message)
            continue

        call_records = serialize_content_parts(calls)
        records = call_records if isinstance(call_records, list) else []
        names: list[str] = []
        raw_ids: list[Any] = []
        call_fields_ok = isinstance(call_records, list) and bool(records)
        for record in records:
            if not call_fields_ok:
                break
            function = record.get("function") if isinstance(record, dict) else None
            name = function.get("name") if isinstance(function, dict) else None
            arguments = function.get("arguments") if isinstance(function, dict) else None
            if not (
                isinstance(name, str)
                and bool(name)
                and isinstance(arguments, str)
            ):
                call_fields_ok = False
                break
            names.append(name)
            raw_ids.append(record.get("id"))
        call_fields_ok = call_fields_ok and len(names) == len(records)

        result_ids = [message.get("tool_call_id") for message in block[1:]]
        valid = (
            call_fields_ok
            and all(isinstance(raw_id, str) or raw_id is None for raw_id in raw_ids)
            and all(isinstance(result_id, str) and result_id for result_id in result_ids)
            and len(result_ids) == len(records)
            and Counter(result_ids) == Counter(raw_ids)
        )
        real_ids: set[str] = set()
        if valid:
            for raw_id, name in zip(raw_ids, names):
                if _is_real_call_id(raw_id, name):
                    if raw_id in seen_real_ids:
                        valid = False
                        break
                    real_ids.add(raw_id)

        if valid:
            seen_real_ids.update(real_ids)
            kept.extend(block)
            continue

        # 坏块：调用与整串工具回执一起删，只留 assistant 原本的文本。
        stripped = {
            key: value
            for key, value in head.items()
            if key not in ("tool_calls", "is_structured_toolcall")
        }
        dropped += len(block)
        if _history_content_has_text(stripped.get("content")):
            kept.append(stripped)

    if dropped:
        # Counts only: tool arguments/results may contain private data.
        logger.warning(
            "AngelHeart: 已删除 %s 条不完整或重复的历史工具记录（Gemini 协议）",
            dropped,
        )
    return kept


def _is_checkpoint_context_item(item: Any) -> bool:
    """与上游 bind_checkpoint_messages 对齐：checkpoint 不进入 run_context.messages。"""
    if isinstance(item, dict):
        return item.get("role") == "_checkpoint"
    return getattr(item, "role", None) == "_checkpoint"


def estimate_provider_request_baseline_count(provider_request: Any) -> int:
    """估算 run_context.messages 中属于请求基线的前缀长度。"""
    if provider_request is None:
        return 0

    contexts = getattr(provider_request, "contexts", None) or []
    # 上游会把 _checkpoint 绑定到前一条消息，不单独 append 到 messages。
    baseline_count = sum(
        1 for item in contexts if not _is_checkpoint_context_item(item)
    )

    has_current_user_message = bool(
        getattr(provider_request, "prompt", None) is not None
        or getattr(provider_request, "image_urls", None)
        or getattr(provider_request, "audio_urls", None)
        or getattr(provider_request, "extra_user_content_parts", None)
    )
    if has_current_user_message:
        baseline_count += 1

    if getattr(provider_request, "system_prompt", ""):
        baseline_count += 1

    return baseline_count


def _first_text(content: Any) -> str | None:
    if isinstance(content, str):
        return content
    if not isinstance(content, list) or not content:
        return None
    part = content[0]
    if isinstance(part, dict):
        payload = part
    elif hasattr(part, "model_dump"):
        payload = part.model_dump()
    else:
        payload = {"type": getattr(part, "type", None), "text": getattr(part, "text", None)}
    if payload.get("type") != "text":
        return None
    text = payload.get("text")
    return text if isinstance(text, str) else None


# AstrBot LLMSummaryCompressor 压缩后插在摘要后面的固定确认语，不是助理说的话。
_COMPRESSION_ACK_TEXT = "Acknowledged the summary of our previous conversation history."


def _find_current_request_index(
    messages: list[Any], provider_request: Any
) -> int | None:
    """本轮用户消息在 messages 中的位置；``req.prompt`` 为空时返回 None。

    AstrBot 组装本轮用户消息时把 ``req.prompt`` 放在第一个文本块，从后往前找
    最近的一条，避开历史里内容相同的旧消息；一轮中途追加的续接消息（插话可能和
    本轮正文同文）不算。
    """
    prompt = getattr(provider_request, "prompt", None)
    if not isinstance(prompt, str) or not prompt.strip():
        return None
    for idx in range(len(messages) - 1, -1, -1):
        message = messages[idx]
        if getattr(message, "role", None) != "user" or getattr(
            message, "_turn_continuation", False
        ):
            continue
        if _first_text(getattr(message, "content", None)) == prompt:
            return idx
    return None


def extract_completed_agent_messages(
    messages: list[Any] | None,
    provider_request: Any,
) -> list[Any]:
    """从 run_context.messages 中切出本次事件新增的 assistant/tool 闭合链。

    切片起点优先锚定本轮的用户消息（首个文本块等于 ``req.prompt``），其后的
    assistant/tool 就是本轮新增的。不能只按请求基线长度切：AstrBot 在一轮中途
    做上下文压缩时会把 messages 缩成「摘要 + 最近几轮」，长度远小于基线，按长度
    切出来是空的，这一轮的回复就不进账本，下一轮模型看不到自己说过的话。压缩会
    原样保留最新一轮，所以本轮的用户消息还在。

    ``req.prompt`` 为空（纯图片等）时，锚定最后一条不是「本轮续接」的用户消息：
    AstrBot 在一轮中途追加的用户消息（工具返回的图片、插话、步数提醒）都带
    ``_turn_continuation``，不是本轮的起点。不用最终列表长度去猜基线还有没有效：
    压缩后列表会继续增长，长度重新超过基线不代表没压缩过。
    """
    all_messages = list(messages or [])
    if not all_messages:
        return []

    anchor = _find_current_request_index(all_messages, provider_request)
    if anchor is None:
        anchor = next(
            (
                idx
                for idx in range(len(all_messages) - 1, -1, -1)
                if getattr(all_messages[idx], "role", None) == "user"
                and not getattr(all_messages[idx], "_turn_continuation", False)
            ),
            None,
        )
    if anchor is not None:
        start = anchor + 1
    else:
        # 列表里没有任何本轮用户消息，只能按请求基线长度切
        baseline_count = estimate_provider_request_baseline_count(provider_request)
        start = max(0, min(baseline_count, len(all_messages)))

    completed_messages = []
    for message in all_messages[start:]:
        role = getattr(message, "role", None)
        if role not in ("assistant", "tool"):
            continue
        if role == "assistant" and _first_text(
            getattr(message, "content", None)
        ) == _COMPRESSION_ACK_TEXT:
            # 本轮用户消息被一起压进摘要时，锚点落在摘要上，跳过压缩器的确认语
            continue
        if role == "tool" and not completed_messages:
            # 切片起点落在工具链中间：这条回执的调用不在本次切片里，
            # 记进账本就成了一条无主回执，上游会因调用与回执不配对拒绝请求。
            continue
        completed_messages.append(message)
    return completed_messages


def serialize_agent_run_message(
    message: Any,
    *,
    timestamp: float,
    assistant_sender_id: str,
) -> dict | None:
    """将上游 run_context.messages 中的单条 assistant/tool 消息转为 Ledger 结构。

    timestamp 由完成点统一给定：整条闭合链共用完结瞬间为基准，
    链内仅做微小递增以保序。不要改成工具中途真实时间，否则并发用户
    消息可能插进工具链中间。
    """
    role = getattr(message, "role", None)
    if role not in ("assistant", "tool"):
        return None

    payload = {
        "role": role,
        "content": serialize_content_parts(getattr(message, "content", None)),
        "timestamp": timestamp,
    }

    if role == "assistant":
        payload["sender_id"] = assistant_sender_id or "assistant"
        payload["sender_name"] = "assistant"
        tool_calls = getattr(message, "tool_calls", None)
        if tool_calls is not None:
            payload["tool_calls"] = serialize_content_parts(tool_calls)
            payload["is_structured_toolcall"] = True
    else:
        payload["sender_id"] = "tool"
        payload["sender_name"] = "tool_result"
        payload["tool_call_id"] = getattr(message, "tool_call_id", None)
        payload["is_structured_toolcall"] = True

    if payload.get("content") is None and not payload.get("tool_calls"):
        return None

    return payload
