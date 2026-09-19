"""媒体参数解析与事件图片提取测试。"""

from __future__ import annotations

import asyncio
import base64

import pytest

from astrbot_plugin_grok_uuapi import media
from astrbot_plugin_grok_uuapi.errors import MediaError
from tests.astrbot_stubs import At, Image, Plain, Reply


# ----------------------------------------------------------------------
# 尺寸
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("1:1", "1024x1024"),
        ("2:3", "1024x1536"),
        ("3:2", "1536x1024"),
        ("9:16", "720x1280"),
        ("16:9", "1280x720"),
        ("1024x1024", "1024x1024"),
        ("1792X1024", "1792x1024"),
        ("garbage", "1024x1024"),
        ("", "1024x1024"),
    ],
)
def test_parse_size(token: str, expected: str) -> None:
    assert media.parse_size(token, default="1024x1024") == expected


def test_find_size_removes_token_from_prompt() -> None:
    text, size = media.find_size("3:2 一只猫在屋顶", default="1024x1024")
    assert size == "1536x1024"
    assert text == "一只猫在屋顶"


def test_find_count_removes_number_and_respects_range() -> None:
    text, count = media.find_count("4 一只可爱的猫咪", default=1, maximum=10)
    assert (text, count) == ("一只可爱的猫咪", 4)

    # 超出范围的数字不会被当成数量，也不会被吞掉。
    text, count = media.find_count("99 猫", default=1, maximum=10)
    assert (text, count) == ("99 猫", 1)


def test_find_duration_only_accepts_allowed_values() -> None:
    text, duration = media.find_duration("10 夜晚海边", default=6, allowed=(6, 10, 15))
    assert (text, duration) == ("夜晚海边", 10)

    text, duration = media.find_duration("7 夜晚海边", default=6, allowed=(6, 10, 15))
    assert (text, duration) == ("7 夜晚海边", 6)


def test_find_duration_accepts_second_suffix() -> None:
    text, duration = media.find_duration("15秒 樱花飘落", default=6, allowed=(6, 10, 15))
    assert (text, duration) == ("樱花飘落", 15)


def test_combined_parameters_any_order() -> None:
    text, count = media.find_count("4 3:2 日落海滩", default=1, maximum=10)
    text, size = media.find_size(text, default="1024x1024")
    assert (count, size, text) == (4, "1536x1024", "日落海滩")


# ----------------------------------------------------------------------
# 事件解析
# ----------------------------------------------------------------------
class FakeEvent:
    def __init__(self, messages=None, message_str: str = "") -> None:
        self._messages = list(messages or [])
        self._message_str = message_str
        self.message_obj = type("Obj", (), {"message": self._messages})()

    def get_messages(self):
        return list(self._messages)

    def get_message_str(self) -> str:
        return self._message_str


def test_event_plain_text_falls_back_to_chain() -> None:
    event = FakeEvent([Plain("你好"), At(qq="1"), Plain("世界")])
    assert media.event_plain_text(event) == "你好世界"


def test_event_plain_text_prefers_message_str() -> None:
    event = FakeEvent([Plain("chain")], message_str="message_str")
    assert media.event_plain_text(event) == "message_str"


def test_event_images_include_replied_images() -> None:
    quoted = Image(path="quoted.png")
    event = FakeEvent([Image(path="direct.png"), Reply(chain=[quoted])])
    found = media.event_images(event)
    assert len(found) == 2
    assert found[0].path == "direct.png"
    assert found[1].path == "quoted.png"


def test_event_images_can_exclude_replies() -> None:
    event = FakeEvent([Image(path="direct.png"), Reply(chain=[Image(path="q.png")])])
    assert len(media.event_images(event, include_reply=False)) == 1


def test_detect_image_type_recognises_common_formats() -> None:
    assert media.detect_image_type(b"\x89PNG\r\n\x1a\n" + b"x") == "image/png"
    assert media.detect_image_type(b"\xff\xd8\xff\xe0") == "image/jpeg"
    assert media.detect_image_type(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"
    assert media.detect_image_type(b"GIF89a") == "image/gif"
    with pytest.raises(MediaError):
        media.detect_image_type(b"not an image")


# ----------------------------------------------------------------------
# 读取参考图
# ----------------------------------------------------------------------
def test_image_bytes_reads_file_and_reports_media_type(tmp_path) -> None:
    path = tmp_path / "ref.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"payload")
    component = Image(path=str(path))

    async def scenario():
        return await media.image_bytes(component, max_bytes=1024)

    content, media_type = asyncio.run(scenario())
    assert content.startswith(b"\x89PNG")
    assert media_type == "image/png"


def test_image_bytes_rejects_oversized_file(tmp_path) -> None:
    path = tmp_path / "big.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 4096)

    async def scenario():
        return await media.image_bytes(Image(path=str(path)), max_bytes=64)

    with pytest.raises(MediaError):
        asyncio.run(scenario())


def test_image_bytes_falls_back_to_base64() -> None:
    payload = b"\xff\xd8\xff\xe0jpegdata"
    encoded = base64.b64encode(payload).decode()

    class Base64OnlyImage(Image):
        def __init__(self) -> None:
            super().__init__(path="")

        async def convert_to_file_path(self) -> str:
            return ""

        async def convert_to_base64(self) -> str:
            return f"data:image/jpeg;base64,{encoded}"

    async def scenario():
        return await media.image_bytes(Base64OnlyImage(), max_bytes=1024)

    content, media_type = asyncio.run(scenario())
    assert content == payload
    assert media_type == "image/jpeg"


def test_collect_sources_limits_count_and_names_files(tmp_path) -> None:
    paths = []
    for index in range(3):
        path = tmp_path / f"p{index}.png"
        path.write_bytes(b"\x89PNG\r\n\x1a\n" + bytes([index]))
        paths.append(path)

    event = FakeEvent([Image(path=str(p)) for p in paths])

    async def scenario():
        return await media.collect_sources(event, max_images=2, max_bytes=1024)

    sources = asyncio.run(scenario())
    assert len(sources) == 2
    assert sources[0][0] == "reference_01.png"
    assert sources[1][0] == "reference_02.png"
    assert all(source[2] == "image/png" for source in sources)


def test_collect_sources_returns_empty_without_images() -> None:
    async def scenario():
        return await media.collect_sources(
            FakeEvent([Plain("hi")]), max_images=2, max_bytes=1024
        )

    assert asyncio.run(scenario()) == []
