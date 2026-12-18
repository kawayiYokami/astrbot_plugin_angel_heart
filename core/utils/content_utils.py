"""
AngelHeart 插件 - 内容处理相关工具函数
"""

import re
from markdown_it import MarkdownIt
from mdit_plain.renderer import RendererPlain

# 创建一个全局的 MarkdownIt 实例用于 strip_markdown 函数，以提高性能
_md_strip_instance = MarkdownIt(renderer_cls=RendererPlain)

# 用户消息渲染时可能被模型抄进回复的开头：
# ``(2026-12-19 00:47): [本消息 ID: -1911069598]``
_IMITATED_TIME_ID_HEADER_RE = re.compile(
    r"^\s*\(\d{4}-\d{2}-\d{2} \d{2}:\d{2}\)\s*[:：]\s*"
    r"\[本消息 ID:\s*[^\]\n]{1,64}\]\s*"
)


def strip_imitated_message_header(text: str) -> str:
    """剥掉助理正文开头模仿用户消息的时间戳与消息 ID 组合。"""
    if not isinstance(text, str) or not text:
        return text
    match = _IMITATED_TIME_ID_HEADER_RE.match(text)
    if not match:
        return text
    return text[match.end() :].lstrip()


def sanitize_assistant_content(content):
    """只清洗 assistant 的文本片段，保留 think / tool_calls / 多模态结构。"""
    if isinstance(content, str):
        return strip_imitated_message_header(content)
    if not isinstance(content, list):
        return content

    sanitized = []
    changed = False
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text":
            text = item.get("text")
            if isinstance(text, str):
                cleaned = strip_imitated_message_header(text)
                if cleaned != text:
                    item = {**item, "text": cleaned}
                    changed = True
        sanitized.append(item)
    return sanitized if changed else content


def convert_content_to_string(content) -> str:
    """
    将消息内容转换为用于分析器的纯文本字符串。
    支持标准多模态 content 列表，只提取文本部分。
    """
    if isinstance(content, str):
        # 如果 content 是字符串，直接返回其 strip 后的结果
        return content.strip()

    elif isinstance(content, list):
        # 处理标准多模态 content 列表：[{"type": "text", "text": "..."}, {"type": "image_url", ...}]
        text_parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                text_content = item.get("text", "")
                if text_content:
                    text_parts.append(text_content)
        # 拼接所有文本部分
        return "".join(text_parts).strip()

    else:
        # 如果 content 是其他类型，尝试转换为字符串
        return str(content).strip()


def strip_reasoning_chain(text: str) -> str:
    """
    清洗文本中的思维链内容，移除推理模型的推理过程标记。

    支持的格式：
    - 思维链内容</think> XML 标签格式

    Args:
        text (str): 可能包含思维链的原始文本。

    Returns:
        str: 清洗后的文本，已移除思维链内容。
    """
    # 匹配 ...</think> XML 标签及其内容
    # 使用 re.DOTALL 使 . 匹配换行符，支持多行思维链
    reasoning_pattern = re.compile(
        r'[\s\S]*?</think>',
        re.IGNORECASE | re.DOTALL
    )

    # 移除所有匹配的思维链内容
    cleaned_text = reasoning_pattern.sub('', text)

    # 清理可能留下的多余空行
    cleaned_text = re.sub(r'\n\s*\n', '\n\n', cleaned_text).strip()

    return cleaned_text


def strip_markdown(text: str) -> str:
    """
    使用 markdown-it-py 和 mdit_plain 库将 Markdown 文本转换为纯文本。
    同时会先清洗文本中的思维链内容。

    Args:
        text (str): 包含 Markdown 格式和可能包含思维链的原始文本。

    Returns:
        str: 清洗后的纯文本（已移除思维链和 Markdown 格式）。
    """
    # 先清洗思维链内容
    text = strip_reasoning_chain(text)

    # 使用全局的 MarkdownIt 实例以提高性能
    global _md_strip_instance
    # 渲染并返回纯文本
    cleaned_text = _md_strip_instance.render(text)

    # 如果是单行且末尾是句号/句点，去掉最后一个标点
    if not cleaned_text:
        return cleaned_text

    if "\n" not in cleaned_text and "\r" not in cleaned_text:
        stripped = cleaned_text.rstrip()
        if stripped.endswith(".") or stripped.endswith("。"):
            cleaned_text = stripped[:-1] + cleaned_text[len(stripped) :]

    return cleaned_text


def strip_period_before_newline(text: str) -> str:
    """
    清理换行符之前的中文句号。

    特征：换行符（\\n / \\r\\n）之前的中文句号「。」，清理掉该句号，保留换行。
    例如：
        "你好。\n明天见。" -> "你好\n明天见"
        "第一行。\r\n第二行。" -> "第一行\r\n第二行"
    """
    if not text:
        return text
    return re.sub(r"。(\r?\n)", r"\1", text)


def clean_text_for_send(
    text: str, *, markdown: bool = True, period: bool = False
) -> str:
    """按开关清洗一条要发出去的纯文本。

    常规回复走 decorating 钩子、工具直发走工具钩子，两条路径共用这一份清洗，
    免得清洗口径分叉。Markdown 清洗结果为空时保留原文——宁可带着格式，
    也不要把整条内容清没。
    """
    if not text:
        return text
    text = strip_imitated_message_header(text)
    if markdown:
        cleaned_text = strip_markdown(text)
        if cleaned_text and cleaned_text.strip():
            text = cleaned_text
    if period:
        text = strip_period_before_newline(text)
    return text
