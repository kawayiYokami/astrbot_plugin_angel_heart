"""引用目标协议：消息编号与 ``[#n]`` 前缀解析。

编号在消息入库时由账本分配，此后只增不减、压缩后也不复位：同一个会话的生命
周期内，``#3`` 永远是同一条消息。被压缩掉的消息只是从账本里消失，它的编号不
会被回收给后来者，所以模型引用一个已失效编号时查不到目标，而不会误指别人。

渲染时编号写进消息头（``[#3 群友: 小白 (ID: ...)]21:05: 内容``），模型要
引用某条时在正文最前面写 ``[#3]``。发送阶段只解析这个位置，正文中段出现的
``[#n]`` 一律当普通文字。

编号后面跟着昵称也认（``[#3 小白]``、``【#3 小白】``）：模型会把消息头整段
搬进正文，编号才是引用依据，后面的字是它顺手抄的修饰。
"""

from __future__ import annotations

import re
from typing import Any, Optional, Tuple

# 只认正文开头的前缀标记。编号后面允许跟昵称等附加文字：
# 模型看到消息头是 ``[#3 群友: 小白 (ID: ...)]21:05: 内容``，引用时常常把整段
# 头搬进正文写成 ``[#3 小白]``。只要编号还能认出来，就按引用处理。
PREFIX_MARKER_RE = re.compile(r"^\s*[\[【]\s*#\s*(\d+)([^\]】\n]{0,60})[\]】]")

# 只有复制了完整发送者抬头时，才剥抬头后完整的时间字段。
# 抬头可带渲染的绝对或相对时间，也兼容模型复制成紧接括号的时刻。
_SENDER_ID_SUFFIX_RE = re.compile(r" \(ID: [^\r\n]+\)$")
_HEADER_TIME_RE = re.compile(
    r"^(?:\d{1,2}:\d{2}(?::\d{2})?"
    r"| \((?:\d{4}-\d{2}-\d{2} \d{2}:\d{2}|刚刚|\d+(?:分钟|小时|天)前)\))"
    r"[:：](?=\s|$)"
)

# 摘要消息不参与编号。账本是内存态，只认私聊产出的这一种 kind。
_SUMMARY_KINDS = ("context_summary",)

# 旧式工具结果伪装的用户消息不参与编号。
_TOOL_SENDER_NAMES = ("tool_result",)


def _text_of(value: Any) -> str:
    return value if isinstance(value, str) else ""


def is_group_member_message(msg: Any) -> bool:
    """判断消息是否为真实群友消息。

    排除 assistant、原生 tool、旧式 ``sender_name == "tool_result"`` 与摘要。
    """
    if not isinstance(msg, dict):
        return False
    if msg.get("role") != "user":
        return False
    if msg.get("sender_name") in _TOOL_SENDER_NAMES:
        return False
    if msg.get("kind") in _SUMMARY_KINDS:
        return False
    return True


def is_quotable_message(msg: Any) -> bool:
    """能否成为引用目标：群友消息，且能定位到原始消息 ID。"""
    if not is_group_member_message(msg):
        return False
    return bool(str(msg.get("source_message_id", "") or "").strip())


def parse_prefix_marker(text: Any) -> Tuple[Optional[int], str]:
    """拆出正文开头的 ``[#n]``，返回 (编号, 剩余正文)。

    编号后面可以跟昵称。仅当完整发送者抬头后紧跟时间和分隔符时，才一起剥掉时间。
    单独编号或昵称之后的时间属于正文。
    没有标记、编号不是正整数、或标记不在开头时返回 (None, 原文)。
    """
    source = _text_of(text)
    if not source:
        return None, source
    match = PREFIX_MARKER_RE.match(source)
    if not match:
        return None, source
    try:
        number = int(match.group(1))
    except (TypeError, ValueError):
        return None, source
    if number <= 0:
        return None, source
    rest = source[match.end() :]
    if _SENDER_ID_SUFFIX_RE.search(match.group(2)):
        rest = _HEADER_TIME_RE.sub("", rest, count=1)
    return number, rest.lstrip()


def strip_prefix_marker(text: Any) -> str:
    """只剥掉正文开头的 ``[#n]``，不解析引用目标。

    工具直发的文本没有引用通道，标记留着只会原样出现在群里。
    """
    return parse_prefix_marker(text)[1]
