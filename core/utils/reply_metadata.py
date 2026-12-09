"""Bounded message IDs for explicit reply links, plus a short excerpt when the target is not in the ledger."""

import re

MAX_REPLY_TARGETS = 4
MAX_QUOTE_EXCERPT_CHARS = 60
MAX_SUMMARY_REPLY_RELATIONS = 16
_MESSAGE_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,63}\Z")
_EMPTY_IDS = frozenset({"", "0", "none", "null", "unknown"})


def normalize_reference_id(value) -> str:
    """Accept actual scalar IDs, never arbitrary objects or embedded markup."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return ""
    value = str(value).strip()
    if value.lower() in _EMPTY_IDS or not _MESSAGE_ID.fullmatch(value):
        return ""
    return value


def normalize_reply_targets(values) -> list[str]:
    if not isinstance(values, (list, tuple)):
        return []
    result = []
    for value in values:
        message_id = normalize_reference_id(value)
        if message_id and message_id not in result:
            result.append(message_id)
            if len(result) >= MAX_REPLY_TARGETS:
                break
    return result


def build_quote_excerpt(sender, text, has_other_content: bool = False) -> str:
    """把被引用消息压成一行摘要：「发送者: 正文前 60 字」。

    落账时总是存；要不要渲染在请求重建时按最终上下文决定（见
    ``prune_visible_quote_excerpts``）。方括号换成全角，避免摘要里的文字被当成
    元数据行。

    Args:
        sender: 被引用消息的发送者昵称。
        text: 被引用消息的纯文本。
        has_other_content: 没有文字但带图片等其他内容。

    Returns:
        摘要；既没有文字也没有其他内容时返回空串。
    """
    body = " ".join(str(text or "").split())
    if not body and not has_other_content:
        return ""
    if not body:
        body = "（图片等非文字内容）"
    elif len(body) > MAX_QUOTE_EXCERPT_CHARS:
        body = body[:MAX_QUOTE_EXCERPT_CHARS] + "……"
    name = " ".join(str(sender or "").split()) or "未知"
    excerpt = f"{name}: {body}"
    return excerpt.replace("[", "［").replace("]", "］")


def prune_visible_quote_excerpts(messages) -> list:
    """去掉目标在这批消息里、且模型能按 ID 找到的引用摘要。

    只有群友消息会渲染 ``[本消息 ID: …]``；助理消息即使有 ``source_message_id``
    （比如冷启动从 QQ 拉回的历史）也不渲染编号，模型对不上，摘要要留着。
    目标在落账之后被整理掉的，这里也找不到，摘要同样留着。带摘要要删的消息
    返回浅拷贝，账本里的原消息不动。

    Args:
        messages: 本次请求要渲染的全部消息（历史摘要前缀 + 最近对话）。

    Returns:
        同顺序的新列表。
    """
    visible = {
        normalize_reference_id(message.get("source_message_id"))
        for message in messages or []
        if isinstance(message, dict)
        and message.get("role") == "user"
        and message.get("sender_name") != "tool_result"
    }
    visible.discard("")
    result = []
    for message in messages or []:
        excerpts = (
            message.get("reply_quote_excerpts") if isinstance(message, dict) else None
        )
        if isinstance(excerpts, dict) and any(target in visible for target in excerpts):
            message = dict(message)
            kept = {t: e for t, e in excerpts.items() if t not in visible}
            if kept:
                message["reply_quote_excerpts"] = kept
            else:
                message.pop("reply_quote_excerpts", None)
        result.append(message)
    return result


def collect_reply_relations(messages) -> list[dict]:
    """Keep only the most recent explicit links; no quoted bodies or media."""
    relations = {}
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        inherited = message.get("reply_relations")
        candidates = (
            list(inherited[-MAX_SUMMARY_REPLY_RELATIONS:])
            if isinstance(inherited, list)
            else []
        )
        candidates.append(message)
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            source = normalize_reference_id(candidate.get("source_message_id"))
            targets = normalize_reply_targets(candidate.get("reply_to_message_ids"))
            if not source or not targets:
                continue
            sender = normalize_reference_id(candidate.get("sender_id"))
            key = (source, sender)
            relations.pop(key, None)
            relations[key] = {
                "source_message_id": source,
                "reply_to_message_ids": targets,
                "sender_id": sender,
            }
            if len(relations) > MAX_SUMMARY_REPLY_RELATIONS:
                del relations[next(iter(relations))]
    return list(relations.values())


def format_reply_metadata(message: dict) -> str:
    """Show current IDs and reply target IDs with unambiguous ownership."""
    lines = []
    source = normalize_reference_id(message.get("source_message_id"))
    targets = normalize_reply_targets(message.get("reply_to_message_ids"))
    if source:
        lines.append(f"[本消息 ID: {source}]")
    if targets:
        lines.append(f"[本消息引用的目标消息 ID: {', '.join(targets)}]")
        excerpts = message.get("reply_quote_excerpts")
        if isinstance(excerpts, dict):
            for target in targets:
                excerpt = excerpts.get(target)
                if isinstance(excerpt, str) and excerpt:
                    lines.append(f"[被引用的消息 {target} 原文: {excerpt}]")
    if message.get("kind") == "context_summary":
        for relation in collect_reply_relations([message]):
            sender = relation["sender_id"] or "未知"
            targets_text = ", ".join(relation["reply_to_message_ids"])
            lines.append(
                f"[历史引用关系: 发送者 ID={sender}; 消息 ID={relation['source_message_id']}; "
                f"引用目标消息 ID={targets_text}]"
            )
    return "\n".join(lines)
