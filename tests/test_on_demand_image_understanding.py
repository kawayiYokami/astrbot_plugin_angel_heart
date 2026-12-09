from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

from astrbot_plugin_angel_heart.core.conversation_ledger import ConversationLedger


def _png_bytes() -> bytes:
    from io import BytesIO

    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", (1, 1), (255, 255, 255)).save(buffer, format="PNG")
    return buffer.getvalue()


def _bmp_bytes() -> bytes:
    from io import BytesIO

    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", (2, 2), (10, 20, 30)).save(buffer, format="BMP")
    return buffer.getvalue()


def _ledger_with_image(chat_id: str, path: str) -> ConversationLedger:
    ledger = object.__new__(ConversationLedger)
    ledger._lock = threading.Lock()
    ledger._compression_locks = {}
    ledger._ledgers = {
        chat_id: {
            "messages": [
                {
                    "role": "user",
                    "timestamp": 1.0,
                    "content": [
                        {"type": "text", "text": "看看这张图"},
                        {"type": "image_url", "cache_path": path},
                    ],
                }
            ],
            "current_summary": "",
        }
    }
    return ledger


def test_describe_image_uses_requested_ledger_image_and_focus():
    chat_id = "aiocqhttp:GroupMessage:10000"
    path = "file:///tmp/ledger-image.png"
    ledger = _ledger_with_image(chat_id, path)
    calls = []

    async def load_image_bytes(value: str) -> bytes:
        assert value == path
        return b"image-bytes"

    class Provider:
        async def text_chat(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(completion_text="右下角文字是 ERROR 42")

    ledger._load_image_bytes = load_image_bytes
    ledger._build_caption_image_data_url = lambda _data: "data:image/webp;base64,TEST"

    result = asyncio.run(
        ledger.describe_image(
            chat_id=chat_id,
            path=path,
            focus="读取右下角的报错文字",
            caption_provider_id="vision",
            astr_context=SimpleNamespace(get_provider_by_id=lambda _id: Provider()),
        )
    )

    assert result == "右下角文字是 ERROR 42"
    assert calls == [
        {
            "prompt": (
                "请只依据这张图片回答下面的关注点。若图片无法确认，请明确说明无法确认，"
                "不要补充未在图片中出现的内容。\n\n"
                "关注点：读取右下角的报错文字"
            ),
            "image_urls": ["data:image/webp;base64,TEST"],
        }
    ]
    message = ledger._ledgers[chat_id]["messages"][0]
    assert "image_caption" not in message
    assert message["content"][1]["cache_path"] == path


def test_view_chat_image_rejects_path_outside_current_ledger():
    chat_id = "aiocqhttp:GroupMessage:10000"
    ledger = _ledger_with_image(chat_id, "file:///tmp/ledger-image.png")

    async def load_image_bytes(value: str) -> bytes:
        raise AssertionError("账本外路径不应触发图片读取")

    ledger._load_image_bytes = load_image_bytes

    result = asyncio.run(
        ledger.view_chat_image(
            chat_id=chat_id,
            path="file:///tmp/not-in-ledger.png",
            focus="读取文字",
            caption_provider_id="vision",
            astr_context=SimpleNamespace(),
        )
    )

    assert "不在本会话的图片记录里" in result


def test_view_chat_image_returns_image_content_when_model_sees_images():
    chat_id = "aiocqhttp:GroupMessage:10000"
    path = "file:///tmp/ledger-image.png"
    ledger = _ledger_with_image(chat_id, path)

    async def load_image_bytes(value: str) -> bytes:
        assert value == path
        return _png_bytes()

    ledger._load_image_bytes = load_image_bytes

    result = asyncio.run(
        ledger.view_chat_image(
            chat_id=chat_id,
            path=path,
            focus="读取文字",
            caption_provider_id="vision",
            astr_context=SimpleNamespace(
                get_using_provider=lambda _chat_id: SimpleNamespace(
                    provider_config={"modalities": ["text", "image"]}
                )
            ),
        )
    )

    assert result.content[0].type == "image"
    assert result.content[0].mimeType == "image/png"


def test_view_chat_image_reencodes_unknown_format_so_mime_matches_bytes():
    chat_id = "aiocqhttp:GroupMessage:10000"
    path = "file:///tmp/ledger-image.bmp"
    ledger = _ledger_with_image(chat_id, path)

    async def load_image_bytes(value: str) -> bytes:
        assert value == path
        return _bmp_bytes()

    ledger._load_image_bytes = load_image_bytes

    result = asyncio.run(
        ledger.view_chat_image(
            chat_id=chat_id,
            path=path,
            caption_provider_id="vision",
            astr_context=SimpleNamespace(
                get_using_provider=lambda _chat_id: SimpleNamespace(
                    provider_config={"modalities": ["text", "image"]}
                )
            ),
        )
    )

    # BMP 不在 Provider 通吃的那几种里：标签写 image/png 就得真是 PNG 字节
    assert result.content[0].type == "image"
    assert result.content[0].mimeType == "image/png"
    import base64
    from io import BytesIO

    from PIL import Image

    with Image.open(BytesIO(base64.b64decode(result.content[0].data))) as img:
        assert img.format == "PNG"


def test_view_chat_image_reports_undecodable_bytes():
    chat_id = "aiocqhttp:GroupMessage:10000"
    path = "file:///tmp/ledger-image.webp"
    ledger = _ledger_with_image(chat_id, path)

    async def load_image_bytes(value: str) -> bytes:
        assert value == path
        return b"definitely-not-an-image"

    ledger._load_image_bytes = load_image_bytes

    result = asyncio.run(
        ledger.view_chat_image(
            chat_id=chat_id,
            path=path,
            caption_provider_id="vision",
            astr_context=SimpleNamespace(
                get_using_provider=lambda _chat_id: SimpleNamespace(
                    provider_config={"modalities": ["text", "image"]}
                )
            ),
        )
    )

    # 解不开的字节不许发出去，否则就是下一个 400
    assert isinstance(result, str)
    assert "不是有效图片" in result


def test_view_chat_image_falls_back_to_description_for_text_only_model():
    chat_id = "aiocqhttp:GroupMessage:10000"
    path = "file:///tmp/ledger-image.png"
    ledger = _ledger_with_image(chat_id, path)

    async def load_image_bytes(value: str) -> bytes:
        return b"image-bytes"

    class Provider:
        async def text_chat(self, **kwargs):
            return SimpleNamespace(completion_text="图里写着 ERROR 42")

    ledger._load_image_bytes = load_image_bytes
    ledger._build_caption_image_data_url = lambda _data: "data:image/webp;base64,TEST"

    result = asyncio.run(
        ledger.view_chat_image(
            chat_id=chat_id,
            path=path,
            focus="读取文字",
            caption_provider_id="vision",
            astr_context=SimpleNamespace(
                get_using_provider=lambda _chat_id: SimpleNamespace(
                    provider_config={"modalities": ["text"]}
                ),
                get_provider_by_id=lambda _id: Provider(),
            ),
        )
    )

    assert result == "图里写着 ERROR 42"


def test_describe_image_requires_configured_provider():
    chat_id = "aiocqhttp:GroupMessage:10000"
    ledger = _ledger_with_image(chat_id, "file:///tmp/ledger-image.png")

    result = asyncio.run(
        ledger.describe_image(
            chat_id=chat_id,
            path="file:///tmp/ledger-image.png",
            focus="读取文字",
            caption_provider_id="",
            astr_context=SimpleNamespace(get_provider_by_id=lambda _id: None),
        )
    )

    assert result == "图片理解不可用：未配置 image_caption_provider_id。"


def test_describe_image_rejects_missing_provider():
    chat_id = "aiocqhttp:GroupMessage:10000"
    ledger = _ledger_with_image(chat_id, "file:///tmp/ledger-image.png")

    result = asyncio.run(
        ledger.describe_image(
            chat_id=chat_id,
            path="file:///tmp/ledger-image.png",
            focus="读取文字",
            caption_provider_id="vision",
            astr_context=SimpleNamespace(get_provider_by_id=lambda _id: None),
        )
    )

    assert result == "图片理解不可用：找不到已配置的图片理解 Provider。"


def test_describe_image_returns_provider_failure_as_tool_result():
    chat_id = "aiocqhttp:GroupMessage:10000"
    path = "file:///tmp/ledger-image.png"
    ledger = _ledger_with_image(chat_id, path)

    async def load_image_bytes(_value: str) -> bytes:
        return b"image-bytes"

    class FailingProvider:
        async def text_chat(self, **_kwargs):
            raise RuntimeError("upstream failed")

    ledger._load_image_bytes = load_image_bytes
    ledger._build_caption_image_data_url = lambda _data: "data:image/webp;base64,TEST"

    result = asyncio.run(
        ledger.describe_image(
            chat_id=chat_id,
            path=path,
            focus="读取文字",
            caption_provider_id="vision",
            astr_context=SimpleNamespace(
                get_provider_by_id=lambda _id: FailingProvider()
            ),
        )
    )

    assert result == "图片理解失败：视觉 Provider 调用异常：upstream failed"
