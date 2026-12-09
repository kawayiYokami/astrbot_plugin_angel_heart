"""把账本里的图片引用读成服务商一定认的 data URI。

历史消息里的图片在账本里存的是本地缓存路径。路径交给上游是靠不住的：
AstrBot 的 Anthropic 适配器转换历史时只认 data URI，其余直接丢弃；
OpenAI 兼容适配器读不出文件时会把路径原样发出去，服务商回 400，坏块留在
会话里，此后每一轮都失败（#104）。所以保留下来的图由插件自己读成 data URI。

只做形态还不够，服务商对格式、尺寸、体积都有硬上限，被拒就是整轮失败，而这张图
还在最近七条里，下一条消息会再失败一次。所以这里把三样都收敛好再交出去：

- 格式：png / jpeg / webp / gif 原样保留，其余（BMP、TIFF、AVIF……）重编码成 webp。
- 尺寸：最长边超过 ``MAX_IMAGE_SIDE`` 的缩边后重编码。
- 体积：按 base64 之后的长度判断，超过 ``MAX_ENCODED_BYTES`` 的先重编码，仍超就放弃。

读不出、解不开、收敛不下来的，返回空串，由调用方把这张图从上下文里拿掉。
"""

import base64
import io
import os
import re
import threading
from collections import OrderedDict
from typing import Callable
from urllib.parse import unquote, urlparse

from PIL import Image

# 原样透传的格式（PIL 的 format 名 → MIME）；其余一律重编码。
_ACCEPTED_MIME_BY_FORMAT = {
    "PNG": "image/png",
    "JPEG": "image/jpeg",
    "WEBP": "image/webp",
    "GIF": "image/gif",
}

# Anthropic 单张上限 8000×8000，同一请求超过 20 张时降到 2000×2000；七条之内
# 可能超过 20 张，按 2000 收。账本缓存本身最长边 1024，正常不会走到缩边。
MAX_IMAGE_SIDE = 2000

# Anthropic 单张 5 MB，按 base64 之后的长度算（OpenAI 是 20 MB，按严的来）。
MAX_ENCODED_BYTES = 5 * 1024 * 1024

# 只防内存被撑爆。BMP 之类体积大、重编码后很小，不能按 MAX_ENCODED_BYTES 预先拒掉。
MAX_READ_BYTES = 64 * 1024 * 1024

# 同一批图在一次回复里会被读多遍（工具链每一步都是一次请求），按文件身份缓存结果。
_CACHE_LIMIT = 64
_cache: "OrderedDict[tuple, str]" = OrderedDict()
_cache_lock = threading.Lock()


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


def _data_url(mime: str, data: bytes) -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def _reencode_as_webp(img: Image.Image) -> bytes:
    img.seek(0)
    frame = img.convert("RGBA" if "A" in img.getbands() else "RGB")
    frame.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE), Image.Resampling.LANCZOS)
    output = io.BytesIO()
    frame.save(output, format="WEBP", quality=85)
    return output.getvalue()


def _encode(data: bytes) -> str:
    with Image.open(io.BytesIO(data)) as img:
        # 完整解一遍：文件头对得上不代表能解码，缓存写入失败时账本存的是原始字节
        img.load()
        mime = _ACCEPTED_MIME_BY_FORMAT.get(img.format or "")
        if mime and max(img.size) <= MAX_IMAGE_SIDE:
            url = _data_url(mime, data)
            if len(url) <= MAX_ENCODED_BYTES:
                return url
        url = _data_url("image/webp", _reencode_as_webp(img))
    return url if len(url) <= MAX_ENCODED_BYTES else ""


def _source(ref: str) -> tuple[tuple, Callable[[], bytes]] | None:
    """返回缓存键和读取原始字节的函数；不是可读的本地图片返回 None。"""
    if ref.startswith("data:"):
        header, _, encoded = ref.partition(",")
        if not encoded or ";base64" not in header:
            return None
        return ("data", hash(ref), len(ref)), lambda: base64.b64decode(encoded)

    path = _local_path(ref)
    if not path:
        return None
    stat = os.stat(path)
    if stat.st_size > MAX_READ_BYTES:
        return None

    def load() -> bytes:
        with open(path, "rb") as f:
            return f.read()

    return ("file", path, stat.st_mtime_ns, stat.st_size), load


def read_image_as_data_url(ref: str) -> str:
    """把一张账本图片读成格式、尺寸、体积都受支持的 data URI。

    Args:
        ref: 图片引用：data URI、``file://`` 或本地路径。http(s) 不下载：
            QQ 的图片链接会过期，每轮请求都去下载也不划算，交给看图工具按需处理。

    Returns:
        ``data:image/...;base64,...``；读不出或收敛不下来时返回空串。这一步在
        请求重建的关键路径上，任何异常都按「读不出」处理，不往外抛。
    """
    if not isinstance(ref, str) or not ref:
        return ""
    try:
        source = _source(ref)
        if source is None:
            return ""
        key, load = source
        with _cache_lock:
            if key in _cache:
                _cache.move_to_end(key)
                return _cache[key]
        data = load()
        url = _encode(data) if data else ""
    except Exception:
        return ""

    with _cache_lock:
        _cache[key] = url
        _cache.move_to_end(key)
        while len(_cache) > _CACHE_LIMIT:
            _cache.popitem(last=False)
    return url
