"""
消息正文命中工具。

关键词匹配只看本条消息的 Plain 正文，不看引用、昵称展示名或 @ 显示名。
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any, Dict, Iterable, List, Sequence

# 补充块由 angel_eye 注入，整块不是人打的字。遇到下列任一标记即视为下一块开始。
SUPPLEMENT_BLOCK_MARKER = "[消息自带内容补充]"
KNOWN_BLOCK_MARKERS = (
    SUPPLEMENT_BLOCK_MARKER,
    "[引用消息自带内容补充]",
    "[语音转写（已成功识别）]",
    "[引用消息正文]",
    "[引用目标]",
)

# 先抓整个非空白 token，再由 _trim_url 按尾部形态决定回退多少。
_URL_RE = re.compile(r"https?://\S+")
# 十六进制哈希（32/40/64 位）已被 base64 规则整段覆盖，不要再加独立规则。
_BASE64_RE = re.compile(r"[A-Za-z0-9+/=]{20,}")
# 只剥 QQ/NapCat 真正会注入的占位符；人类手打的 [称呼] 必须保留。
_PLACEHOLDER_TOKENS = frozenset(
    {
        "[图片]",
        "[表情]",
        "[动画表情]",
        "[文件]",
        "[语音]",
        "[视频]",
        "[链接]",
        "[卡片消息]",
        "[回复]",
        "[引用]",
    }
)
_BRACKET_SEGMENT_RE = re.compile(r"\[[^\]]{1,10}\]")
_SYMBOL_RUN_RE = re.compile(r"[^\w\s]{8,}")
_WORD_EDGE_LEFT = r"(?<![A-Za-z0-9_])"
_WORD_EDGE_RIGHT = r"(?![A-Za-z0-9_])"


_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


def _is_base64_like(seg: str) -> bool:
    """纯十六进制哈希，或同时含大写、小写、数字的 base64 形态，才剥离。"""
    if len(seg) < 20:
        return False
    # 32/40/64 位纯十六进制：git sha、md5、sha256，含全小写形态
    if len(seg) in (32, 40, 64) and set(seg) <= _HEX_DIGITS:
        return True
    return (
        any(c.isupper() for c in seg)
        and any(c.islower() for c in seg)
        and any(c.isdigit() for c in seg)
    )


def _replace_base64(match: re.Match[str]) -> str:
    seg = match.group(0)
    return " " if _is_base64_like(seg) else seg


def _trim_url(match: re.Match[str]) -> str:
    """剥掉整个 URL token，尾部紧贴正文的非 ASCII 字符还给文本。"""
    token = match.group(0)
    i = len(token)
    while i > 0 and not token[i - 1].isascii():
        i -= 1
    if i == 0 or i == len(token):
        return " "
    if token[i - 1] in "/._-?&=#":
        return " "
    return " " + token[i:] + " "


def _strip_placeholder_segments(text: str) -> str:
    """只把白名单内的 [图片] 等占位符替换成空格，其余方括号原样保留。"""
    return _BRACKET_SEGMENT_RE.sub(
        lambda match: " " if match.group(0) in _PLACEHOLDER_TOKENS else match.group(0),
        text,
    )


def _strip_supplement_blocks(text: str) -> str:
    """剥掉 `[消息自带内容补充]` 整块，直到下一个已知块标记或结尾。"""
    start = text.find(SUPPLEMENT_BLOCK_MARKER)
    while start != -1:
        search_from = start + len(SUPPLEMENT_BLOCK_MARKER)
        end = len(text)
        for marker in KNOWN_BLOCK_MARKERS:
            found = text.find(marker, search_from)
            if found != -1 and found < end:
                end = found
        text = text[:start] + " " + text[end:]
        start = text.find(SUPPLEMENT_BLOCK_MARKER)
    return text


@lru_cache(maxsize=256)
def strip_non_human_text(text: str) -> str:
    """剥掉不是人打的字：补充块、链接、base64、占位符、符号串。

    每处剥离替换成单个空格，避免把前后词粘成新词。
    同一份正文会被 alias / focus / 唤醒词各自调用一次，这里缓存结果。
    """
    if not text:
        return ""
    cleaned = _strip_supplement_blocks(text)
    cleaned = _URL_RE.sub(_trim_url, cleaned)
    cleaned = _BASE64_RE.sub(_replace_base64, cleaned)
    cleaned = _strip_placeholder_segments(cleaned)
    cleaned = _SYMBOL_RUN_RE.sub(" ", cleaned)
    return cleaned


def _is_word_edge(char: str) -> bool:
    """ASCII 字母 / 数字 / 下划线才需要查词边界；中文边缘不查。"""
    return char.isascii() and (char.isalnum() or char == "_")


def phrase_hit(haystack: str, phrase: str, *, casefold: bool = False) -> bool:
    """带词边界的短语命中判定，只检查短语自身首尾字符的边缘。"""
    if not haystack or not phrase:
        return False
    needle = phrase.casefold() if casefold else phrase
    target = haystack.casefold() if casefold else haystack
    if not needle:
        return False
    pattern = re.escape(needle)
    if _is_word_edge(needle[0]):
        pattern = _WORD_EDGE_LEFT + pattern
    if _is_word_edge(needle[-1]):
        pattern = pattern + _WORD_EDGE_RIGHT
    return re.search(pattern, target) is not None


def parse_pipe_phrases(raw: Any) -> List[str]:
    """解析 `|` 分隔短语，去掉空项并去重保序。"""
    if isinstance(raw, list):
        phrases = [str(item).strip() for item in raw]
    else:
        phrases = [part.strip() for part in str(raw or "").split("|")]
    return _dedupe_keep_order(phrases)


def parse_space_phrases(raw: Any) -> List[str]:
    """解析空格分隔短语，去掉空项并去重保序。"""
    if isinstance(raw, list):
        phrases = [str(item).strip() for item in raw]
    else:
        phrases = str(raw or "").split()
    return _dedupe_keep_order(phrases)


def _dedupe_keep_order(phrases: Iterable[str]) -> List[str]:
    seen = set()
    result: List[str] = []
    for phrase in phrases:
        if not phrase or phrase in seen:
            continue
        seen.add(phrase)
        result.append(phrase)
    return result


def extract_plain_body_from_components(components: Sequence[Any] | None) -> str:
    """只拼接 Plain 组件文本，忽略 Reply / At / 图片等。"""
    if not components:
        return ""
    parts: List[str] = []
    for component in components:
        cls_name = component.__class__.__name__
        text = getattr(component, "text", None)
        if not isinstance(text, str) or not text:
            continue
        # 只认 Plain；Reply 虽也可能带 text，但那是引用正文，必须排除
        if cls_name == "Plain" or (
            "Plain" in cls_name
            and "Reply" not in cls_name
            and not hasattr(component, "message_str")
        ):
            parts.append(text)
    return "".join(parts).strip()


def match_phrases(
    body_text: str, phrases: Sequence[str], *, casefold: bool = False
) -> List[str]:
    """返回正文中命中的短语列表；同一短语只记一次。

    先剥掉非人打的字，再对每个短语做带词边界的判定。
    """
    if not body_text or not phrases:
        return []
    cleaned = strip_non_human_text(body_text)
    if not cleaned:
        return []
    hits: List[str] = []
    seen = set()
    for phrase in phrases:
        needle = phrase.casefold() if casefold else phrase
        if not needle or needle in seen:
            continue
        if phrase_hit(cleaned, phrase, casefold=casefold):
            seen.add(needle)
            hits.append(phrase)
    return hits


def build_message_hits(
    *,
    body_text: str,
    alias_phrases: Sequence[str],
    focus_phrases: Sequence[str],
    is_at_self: bool,
) -> List[Dict[str, str]]:
    """构建命中列表。type: at_self | alias | focus。"""
    hits: List[Dict[str, str]] = []
    if is_at_self:
        hits.append({"type": "at_self"})
    for phrase in match_phrases(body_text, alias_phrases, casefold=True):
        hits.append({"type": "alias", "phrase": phrase})
    for phrase in match_phrases(body_text, focus_phrases, casefold=True):
        hits.append({"type": "focus", "phrase": phrase})
    return hits


def build_message_metadata(
    *,
    body_text: str,
    alias_phrases: Sequence[str],
    focus_phrases: Sequence[str],
    is_at_self: bool,
) -> Dict[str, Any]:
    """构建消息 metadata：正文快照 + 命中列表。"""
    return {
        "body_text": body_text or "",
        "hits": build_message_hits(
            body_text=body_text or "",
            alias_phrases=alias_phrases,
            focus_phrases=focus_phrases,
            is_at_self=is_at_self,
        ),
    }


def metadata_has_hit(metadata: Dict[str, Any] | None, hit_type: str) -> bool:
    """metadata.hits 是否包含指定 type。"""
    if not isinstance(metadata, dict):
        return False
    hits = metadata.get("hits")
    if not isinstance(hits, list):
        return False
    for item in hits:
        if isinstance(item, dict) and item.get("type") == hit_type:
            return True
        if isinstance(item, str) and item == hit_type:
            return True
    return False


def metadata_hit_phrases(metadata: Dict[str, Any] | None, hit_type: str) -> List[str]:
    """取出指定 type 的命中短语。"""
    if not isinstance(metadata, dict):
        return []
    hits = metadata.get("hits")
    if not isinstance(hits, list):
        return []
    phrases: List[str] = []
    for item in hits:
        if not isinstance(item, dict):
            continue
        if item.get("type") != hit_type:
            continue
        phrase = str(item.get("phrase", "") or "").strip()
        if phrase:
            phrases.append(phrase)
    return phrases
