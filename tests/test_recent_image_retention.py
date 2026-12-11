"""历史图片：最近七条群友消息保留本体并由插件转成 data URI，更早的只留路径。

要守住的几件事：
- 七条之内的图必须以 data URI 进上下文，不能把本地路径交给上游
  （Anthropic 适配器会丢掉，OpenAI 兼容接口会 400 并把坏块留在会话里）。
- 七条之外的图不带本体，只留 [Image Ref n] 路径行。
- 防抖窗口宽于七条时，窗口内的图也保留本体（取并集）。
- 服务商不认的格式（BMP 等）要先转成 png / jpeg / webp / gif。
- 尺寸、base64 之后的体积超限的，先缩边重编码，压不下来就拿掉；服务商拒收是整轮
  失败，而且这张图还在保留范围里，下一条消息会再失败一次。
- 读不出的图直接拿掉，不能留下一个坏的 image_url。
- 缓存写入失败、只有 data URI 的图滑出保留范围后，仍留一行占位，不能无痕。
- 历史图片留在原消息里，不再挂到当前这一轮的附件上。
"""

from __future__ import annotations

import asyncio
import base64
import io
import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from astrbot.api.provider import Provider
from PIL import Image

from astrbot_plugin_angel_heart.core.utils import image_inline
from astrbot_plugin_angel_heart.core.utils.image_inline import read_image_as_data_url
from astrbot_plugin_angel_heart.core.work_ledger import WorkLedger
from astrbot_plugin_angel_heart.roles import front_desk as front_desk_module
from astrbot_plugin_angel_heart.roles.front_desk import FrontDesk

CHAT_ID = "aiocqhttp:GroupMessage:10000"


def _write_image(tmp_path, name: str, fmt: str) -> str:
    path = tmp_path / name
    Image.new("RGB", (4, 4), (200, 30, 30)).save(path, format=fmt)
    return str(path)


def test_read_image_as_data_url_keeps_accepted_formats_and_converts_the_rest(tmp_path):
    png = _write_image(tmp_path, "a.png", "PNG")
    bmp = _write_image(tmp_path, "a.bmp", "BMP")

    png_url = read_image_as_data_url(png)
    bmp_url = read_image_as_data_url(bmp)
    bmp_data_uri = "data:image/bmp;base64," + base64.b64encode(
        (tmp_path / "a.bmp").read_bytes()
    ).decode("ascii")

    assert png_url.startswith("data:image/png;base64,")
    # BMP 读得出来，但服务商不认，要转成 webp
    assert bmp_url.startswith("data:image/webp;base64,")
    assert read_image_as_data_url(bmp_data_uri).startswith("data:image/webp;base64,")
    # 文件已被清理、远程链接、不是图片：一律给空串，由调用方拿掉
    assert read_image_as_data_url(str(tmp_path / "gone.png")) == ""
    assert read_image_as_data_url("https://example.com/a.png") == ""
    (tmp_path / "not-image.png").write_bytes(b"plain text")
    assert read_image_as_data_url(str(tmp_path / "not-image.png")) == ""
    # 文件头是 PNG，内容解不开：不能当成好图透传
    (tmp_path / "broken.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    assert read_image_as_data_url(str(tmp_path / "broken.png")) == ""
    # file:// 形态
    assert read_image_as_data_url((tmp_path / "a.png").as_uri()) == png_url


def _decoded(url: str) -> Image.Image:
    return Image.open(io.BytesIO(base64.b64decode(url.partition(",")[2])))


def test_oversized_dimensions_are_shrunk_instead_of_passed_through(tmp_path):
    # 纯色大图体积很小，只卡字节会原样放行，服务商按尺寸拒收
    path = tmp_path / "huge.png"
    Image.new("RGB", (9000, 9000), (10, 10, 10)).save(path, format="PNG")
    assert path.stat().st_size < image_inline.MAX_ENCODED_BYTES

    url = read_image_as_data_url(str(path))

    assert url.startswith("data:image/webp;base64,")
    assert max(_decoded(url).size) <= image_inline.MAX_IMAGE_SIDE


def test_size_limit_applies_after_base64(tmp_path, monkeypatch):
    path = tmp_path / "noise.png"
    Image.frombytes("RGB", (128, 128), os.urandom(128 * 128 * 3)).save(path, format="PNG")
    raw_size = path.stat().st_size
    # 原始字节在线内、base64 之后过线：不能原样放行
    monkeypatch.setattr(image_inline, "MAX_ENCODED_BYTES", raw_size + 1024)

    url = read_image_as_data_url(str(path))

    assert not url.startswith("data:image/png")
    assert len(url) <= raw_size + 1024


def test_large_unsupported_format_is_reencoded_not_rejected_up_front(tmp_path, monkeypatch):
    # BMP 体积远超上限，转 webp 后很小，不能按原始体积预先拒掉
    path = tmp_path / "big.bmp"
    Image.new("RGB", (1500, 1500), (0, 120, 200)).save(path, format="BMP")
    monkeypatch.setattr(image_inline, "MAX_ENCODED_BYTES", 200 * 1024)
    assert path.stat().st_size > 200 * 1024

    assert read_image_as_data_url(str(path)).startswith("data:image/webp;base64,")


def test_cached_result_follows_file_changes(tmp_path):
    path = tmp_path / "same-name.png"
    Image.new("RGB", (4, 4), (255, 0, 0)).save(path, format="PNG")
    first = read_image_as_data_url(str(path))
    assert read_image_as_data_url(str(path)) == first

    Image.new("RGB", (8, 8), (0, 255, 0)).save(path, format="PNG")
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10**9))

    second = read_image_as_data_url(str(path))
    assert second != first
    assert _decoded(second).size == (8, 8)


def _front_desk(*, mock_image_routing: bool = True) -> FrontDesk:
    config = MagicMock()
    config.for_chat.return_value = config
    config.alias = "fairy"
    config.image_caption_provider_id = ""
    config.focus_instructions = ""
    config.normal_reply_max_chars = 20
    config.focus_reply_max_chars = 200
    angel = MagicMock()
    angel.work_ledger = WorkLedger()
    angel.astr_context = MagicMock()
    fd = FrontDesk(config, angel)
    if mock_image_routing:
        fd._provider_supports_images = MagicMock(return_value=True)
        fd.filter_images_for_provider = MagicMock(
            side_effect=lambda _chat_id, contexts, **_kwargs: contexts
        )
    return fd


def _event(message_id: str):
    class E:
        unified_msg_origin = CHAT_ID
        message_str = ""
        message_obj = SimpleNamespace(message_id=message_id)

        def __init__(self):
            self._extras = {}

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    return E()


def _user(message_id: str, ts: float, text: str, image: str | None = None) -> dict:
    content = [{"type": "text", "text": text}]
    if image:
        content.append(
            {"type": "image_url", "image_url": {"url": image}, "cache_path": image}
        )
    return {
        "role": "user",
        "content": content,
        "sender_name": "小明",
        "sender_id": "1001",
        "timestamp": ts,
        "chat_id": CHAT_ID,
        "source_message_id": message_id,
    }


def _context_for(req, text: str) -> dict:
    return next(
        message
        for message in req.contexts
        if isinstance(message.get("content"), list)
        and any(text in part.get("text", "") for part in message["content"])
    )


def _image_urls(message: dict) -> list[str]:
    return [
        part["image_url"]["url"]
        for part in message["content"]
        if part.get("type") == "image_url"
    ]


@pytest.mark.parametrize(
    ("default_modalities", "selection", "keeps_images"),
    [
        (["text"], "vision", True),
        (["text", "image"], "text", False),
        (["text", "image"], "missing", True),
        (["text"], "non-chat", False),
        (["text", "image"], None, True),
    ],
)
def test_rewrite_routes_images_for_selected_chat_provider(
    tmp_path, default_modalities, selection, keeps_images
):
    fd = _front_desk(mock_image_routing=False)
    vision = MagicMock(spec=Provider)
    vision.provider_config = {"modalities": ["text", "image"]}
    text = MagicMock(spec=Provider)
    text.provider_config = {"modalities": ["text"]}
    providers = {
        "vision": vision,
        "text": text,
        "non-chat": SimpleNamespace(provider_config={"modalities": ["image"]}),
    }
    fd.astr_context.get_provider_by_id.side_effect = providers.get
    fd.astr_context.get_using_provider.return_value = SimpleNamespace(
        provider_config={"modalities": default_modalities}
    )
    earlier_image = _write_image(tmp_path, "earlier.png", "PNG")
    current_image = _write_image(tmp_path, "current.png", "PNG")
    event = _event("current")
    if selection is not None:
        event.set_extra("selected_provider", selection)
    event.set_extra(
        "angelheart_decision_context",
        {
            "recent_dialogue": [
                _user("earlier", 1.0, "Earlier image", earlier_image),
                _user("current", 2.0, "Current image", current_image),
            ],
            "historical_context": [],
            "boundary_ts": 2.0,
        },
    )
    req = SimpleNamespace(
        contexts=[],
        prompt="",
        image_urls=[],
        extra_user_content_parts=[],
        system_prompt="",
    )

    asyncio.run(fd.rewrite_prompt_for_llm(CHAT_ID, event, req))

    earlier_urls = _image_urls(_context_for(req, "Earlier image"))
    expected = (
        ([current_image], [read_image_as_data_url(earlier_image)])
        if keeps_images
        else ([], [])
    )
    assert (req.image_urls, earlier_urls) == expected


def test_only_recent_seven_user_messages_keep_images_as_data_uri(tmp_path, monkeypatch):
    monkeypatch.setattr(front_desk_module, "RECENT_IMAGE_MESSAGE_LIMIT", 3)
    old = _write_image(tmp_path, "old.png", "PNG")
    recent_png = _write_image(tmp_path, "recent.png", "PNG")
    recent_bmp = _write_image(tmp_path, "recent.bmp", "BMP")
    missing = str(tmp_path / "cleaned-up.png")
    # 缓存写入失败时，账本里的图只有 data URI，没有本地路径
    cache_failed = {
        "type": "image_url",
        "image_url": {"url": "data:image/jpeg;base64,CACHE_FAILED_IMAGE"},
        "original_url": "data:image/jpeg;base64,CACHE_FAILED_IMAGE",
        "original_file_url": "data:image/jpeg;base64,CACHE_FAILED_IMAGE",
    }
    cache_failed_message = _user("m0", 0.5, "缓存失败的老图")
    cache_failed_message["content"].append(cache_failed)
    recent_dialogue = [
        cache_failed_message,
        _user("m1", 1.0, "很早的图", old),  # 往前第 4 条群友消息，超出上限
        _user("m2", 2.0, "获奖名单", recent_png),
        {
            "role": "assistant",
            "content": "助理的话不占名额",
            "timestamp": 2.5,
            "chat_id": CHAT_ID,
            "source_message_id": "m2a",
        },
        _user("m3", 3.0, "位图", recent_bmp),
        _user("m4", 4.0, "缓存被清掉的图", missing),
        _user("m5", 5.0, "@fairy"),
    ]
    fd = _front_desk()
    event = _event("m5")
    event.set_extra(
        "angelheart_decision_context",
        {"recent_dialogue": recent_dialogue, "historical_context": [], "boundary_ts": 5.0},
    )
    req = SimpleNamespace(
        contexts=[], prompt="", image_urls=[], extra_user_content_parts=[], system_prompt=""
    )

    asyncio.run(fd.rewrite_prompt_for_llm(CHAT_ID, event, req))

    old_message = _context_for(req, "很早的图")
    assert _image_urls(old_message) == []
    assert any(f"[Image Ref 1] {old}" in part.get("text", "") for part in old_message["content"])
    # 只有 data URI 的老图：不带本体，也不把 base64 抄进路径行
    cache_failed_context = _context_for(req, "缓存失败的老图")
    assert _image_urls(cache_failed_context) == []
    assert "CACHE_FAILED_IMAGE" not in str(cache_failed_context["content"])
    assert "[Image Ref 1] (未缓存，无法查看)" in str(cache_failed_context["content"])

    [recent_png_url] = _image_urls(_context_for(req, "获奖名单"))
    assert recent_png_url.startswith("data:image/png;base64,")
    [recent_bmp_url] = _image_urls(_context_for(req, "位图"))
    assert recent_bmp_url.startswith("data:image/webp;base64,")
    # 读不出的图拿掉，不留坏块；路径行还在
    assert _image_urls(_context_for(req, "缓存被清掉的图")) == []

    # 上下文里不再有任何本地路径形式的图片块
    assert all(
        url.startswith("data:")
        for message in req.contexts
        if isinstance(message.get("content"), list)
        for url in _image_urls(message)
    )
    # 历史图片留在原消息里，不挂到当前这一轮
    assert req.extra_user_content_parts == []


def test_debounce_window_wider_than_limit_keeps_window_images(tmp_path, monkeypatch):
    monkeypatch.setattr(front_desk_module, "RECENT_IMAGE_MESSAGE_LIMIT", 2)
    before = _write_image(tmp_path, "before.png", "PNG")
    window_first = _write_image(tmp_path, "window-first.png", "PNG")
    recent_dialogue = [
        _user("w0", 1.0, "窗口之前", before),
        _user("w1", 2.0, "窗口第一条", window_first),
        _user("w2", 3.0, "窗口第二条"),
        _user("w3", 4.0, "窗口第三条"),
        _user("w4", 5.0, "@fairy"),
    ]
    fd = _front_desk()
    fd.context.debounce_manager.get_start_message_id.return_value = "w1"
    fd.context.debounce_manager.get_end_message_id.return_value = "w4"
    event = _event("w4")
    event.set_extra(
        "angelheart_decision_context",
        {"recent_dialogue": recent_dialogue, "historical_context": [], "boundary_ts": 5.0},
    )
    req = SimpleNamespace(
        contexts=[], prompt="", image_urls=[], extra_user_content_parts=[], system_prompt=""
    )

    asyncio.run(fd.rewrite_prompt_for_llm(CHAT_ID, event, req))

    # 窗口第一条在最近两条之外，但秘书是连同它一起看的，图要保留
    [window_url] = _image_urls(_context_for(req, "窗口第一条"))
    assert window_url.startswith("data:image/png;base64,")
    # 窗口之前、又在最近两条之外：只留路径
    assert _image_urls(_context_for(req, "窗口之前")) == []
