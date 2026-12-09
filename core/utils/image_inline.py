"""把账本里的图片引用读成服务商一定认的 data URI。

历史消息里的图片在账本里存的是本地缓存路径。路径交给上游是靠不住的：
AstrBot 的 Anthropic 适配器转换历史时只认 data URI，其余直接丢弃；
OpenAI 兼容适配器读不出文件时会把路径原样发出去，服务商回 400，坏块留在
会话里，此后每一轮都失败（#104）。所以保留下来的图由插件自己读成 data URI。

只做形态还不够：本地能读出来的 BMP、TIFF、AVIF 之类，转成 data URI 照样会被
服务商拒绝。这里把格式收敛到 png / jpeg / webp / gif，其余重新编码成 webp；
读不出、解不开、编码后仍超限的，返回空串，由调用方把这张图从上下文里拿掉。
"""

import base64
import io
import os
import re
from urllib.parse import unquote, urlparse

from PIL import Image

# 各家服务商都接受的格式；其余一律重编码。
_ACCEPTED_MIME_BY_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)

# Anthropic 单张图片上限 5 MB（编码前），OpenAI 是 20 MB；按严的来。
MAX_IMAGE_BYTES = 5 * 1024 * 1024


def _sniff_accepted_mime(data: bytes) -> str:
    for magic, mime in _ACCEPTED_MIME_BY_MAGIC:
        if data.startswith(magic):
            return mime
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def _local_path(ref: str) -> str:
    """把本地引用还原成文件路径；http(s) 和其它协议返回空串。"""
    if ref.startswith("file://"):
        path = unquote(urlparse(ref).path)
        if re.match(r"^/[A-Za-z]:", path):
            path = path[1:]
        return path
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", ref):
        return ""
    return ref


def _reencode_as_webp(data: bytes) -> bytes:
    with Image.open(io.BytesIO(data)) as img:
        img.seek(0)
        frame = img.convert("RGBA" if "A" in img.getbands() else "RGB")
    output = io.BytesIO()
    frame.save(output, format="WEBP", quality=85)
    return output.getvalue()


def read_image_as_data_url(ref: str) -> str:
    """把一张账本图片读成格式受支持的 data URI。

    Args:
        ref: 图片引用：data URI、``file://`` 或本地绝对路径。http(s) 不下载：
            QQ 的图片链接会过期，每轮请求都去下载也不划算，交给看图工具按需处理。

    Returns:
        ``data:image/...;base64,...``；读不出或格式无法收敛时返回空串。
    """
    if not isinstance(ref, str) or not ref:
        return ""

    if ref.startswith("data:"):
        header, _, encoded = ref.partition(",")
        if not encoded or ";base64" not in header:
            return ""
        try:
            data = base64.b64decode(encoded)
        except (ValueError, TypeError):
            return ""
    else:
        path = _local_path(ref)
        if not path:
            return ""
        try:
            if os.path.getsize(path) > 4 * MAX_IMAGE_BYTES:
                return ""
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            return ""

    if not data:
        return ""

    mime = _sniff_accepted_mime(data)
    if mime:
        # 文件头对得上不代表能解码：缓存写入失败时账本存的是原始字节
        try:
            with Image.open(io.BytesIO(data)) as img:
                img.verify()
        except Exception:
            return ""
    else:
        try:
            data = _reencode_as_webp(data)
        except Exception:
            return ""
        mime = "image/webp"

    if len(data) > MAX_IMAGE_BYTES:
        return ""

    if ref.startswith("data:") and ref.startswith(f"data:{mime};base64,"):
        return ref
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
