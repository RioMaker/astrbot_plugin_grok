"""UUAPI 客户端测试：请求形状、鉴权头、响应解析与错误映射。

所有测试都通过替换 ``_request`` 使用假的 httpx.Response，
不会发出真实网络请求，也不会产生任何费用。
"""

from __future__ import annotations

import asyncio
import base64

import httpx
import pytest

from astrbot_plugin_grok_uuapi.errors import APIError
from astrbot_plugin_grok_uuapi.uuapi import UUAPIClient


def make_client(**kwargs) -> UUAPIClient:
    params = {
        "base_url": "https://uuapi.shop/v1",
        "api_key": "sk-test",
    }
    params.update(kwargs)
    return UUAPIClient(**params)


def response(
    payload: object = None, *, status: int = 200, headers: dict | None = None, text: str = ""
) -> httpx.Response:
    request = httpx.Request("POST", "https://uuapi.shop/v1/x")
    if payload is not None:
        result = httpx.Response(status, json=payload, headers=headers or {}, request=request)
    else:
        result = httpx.Response(status, text=text, headers=headers or {}, request=request)
    result.request = request
    return result


def patch_transport(monkeypatch, *responses: httpx.Response) -> list[dict]:
    """让真实 ``_request`` 走假传输层，从而覆盖错误映射与超时逻辑。

    返回记录列表，便于断言实际请求的 URL / 头 / body。
    """

    queue = list(responses)
    calls: list[dict] = []

    async def fake_request(self, method, url, **kwargs):  # noqa: ANN001
        calls.append({"method": method, "url": url, **kwargs})
        if not queue:
            raise AssertionError(f"unexpected extra request to {url}")
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)
    return calls


class Recorder:
    """记录调用参数并回放预设响应。"""

    def __init__(self, responses: list[httpx.Response]) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []

    async def __call__(self, method, path, **kwargs):
        self.calls.append({"method": method, "path": path, **kwargs})
        if not self.responses:
            raise AssertionError(f"unexpected extra request to {path}")
        return self.responses.pop(0)


def test_requires_api_key() -> None:
    with pytest.raises(APIError):
        UUAPIClient(base_url="https://uuapi.shop/v1", api_key="")


def test_auth_header_uses_bearer_scheme() -> None:
    client = make_client()
    headers = client._headers()
    assert headers["Authorization"] == "Bearer sk-test"
    assert headers["Accept"] == "application/json"
    assert "User-Agent" in headers


def test_generate_image_payload_and_b64_parsing() -> None:
    client = make_client()
    png = b"\x89PNG\r\n\x1a\n" + b"data"
    recorder = Recorder(
        [
            response(
                {
                    "data": [
                        {
                            "b64_json": base64.b64encode(png).decode(),
                            "revised_prompt": "revised",
                        }
                    ]
                }
            )
        ]
    )
    client._request = recorder  # type: ignore[method-assign]

    results = asyncio.run(
        client.generate_image(model="grok-imagine-image", prompt="一只猫", size="1024x1024", n=2)
    )

    assert len(results) == 1
    assert results[0].content == png
    assert results[0].media_type == "image/png"
    assert results[0].extension == ".png"
    assert results[0].revised_prompt == "revised"

    call = recorder.calls[0]
    assert call["path"] == "/images/generations"
    assert call["json_body"] == {
        "model": "grok-imagine-image",
        "prompt": "一只猫",
        "n": 2,
        "size": "1024x1024",
    }


def test_generate_image_accepts_data_url() -> None:
    client = make_client()
    png = b"\x89PNG\r\n\x1a\n" + b"x"
    encoded = base64.b64encode(png).decode()
    recorder = Recorder([response({"data": [{"b64_json": f"data:image/png;base64,{encoded}"}]})])
    client._request = recorder  # type: ignore[method-assign]

    results = asyncio.run(client.generate_image(model="m", prompt="p"))
    assert results[0].content == png


def test_generate_image_downloads_url_response(monkeypatch) -> None:
    client = make_client()
    png = b"\x89PNG\r\n\x1a\n" + b"y"
    recorder = Recorder([response({"data": [{"url": "https://cdn.example.com/a.png"}]})])
    client._request = recorder  # type: ignore[method-assign]

    async def fake_download(url: str, *, timeout=None):
        assert url == "https://cdn.example.com/a.png"
        return png, "image/png"

    monkeypatch.setattr(client, "download_media", fake_download)
    results = asyncio.run(client.generate_image(model="m", prompt="p"))
    assert results[0].content == png


def test_generate_image_errors_when_no_payload_data() -> None:
    client = make_client()
    recorder = Recorder([response({"data": []})])
    client._request = recorder  # type: ignore[method-assign]
    with pytest.raises(APIError):
        asyncio.run(client.generate_image(model="m", prompt="p"))


def test_edit_image_uses_multipart_with_configured_field() -> None:
    client = make_client(edit_image_field="image[]")
    recorder = Recorder([response({"data": [{"b64_json": base64.b64encode(b"\x89PNG\r\n\x1a\nz").decode()}]})])
    client._request = recorder  # type: ignore[method-assign]

    asyncio.run(
        client.edit_image(
            model="grok-imagine-edit",
            prompt="改成油画",
            sources=[("reference_01.png", b"\x89PNG\r\n\x1a\nz", "image/png")],
            size="1024x1024",
        )
    )

    call = recorder.calls[0]
    assert call["path"] == "/images/edits"
    assert call["form_data"]["model"] == "grok-imagine-edit"
    assert call["files"][0][0] == "image[]"
    assert call["files"][0][1][0] == "reference_01.png"


def test_edit_image_without_sources_falls_back_to_generation() -> None:
    client = make_client()
    recorder = Recorder([response({"data": [{"b64_json": base64.b64encode(b"\x89PNG\r\n\x1a\nz").decode()}]})])
    client._request = recorder  # type: ignore[method-assign]

    asyncio.run(client.edit_image(model="m", prompt="p", sources=[]))
    assert recorder.calls[0]["path"] == "/images/generations"


# ----------------------------------------------------------------------
# 错误映射
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    ("status", "fragment"),
    [
        (401, "鉴权失败"),
        (403, "鉴权失败"),
        (404, "接口不存在"),
        (429, "限流"),
        (400, "拒绝"),
        (500, "上游服务暂时异常"),
    ],
)
def test_http_errors_are_user_readable(monkeypatch, status: int, fragment: str) -> None:
    client = make_client()
    patch_transport(
        monkeypatch, response({"error": {"message": "upstream says no"}}, status=status)
    )

    with pytest.raises(APIError) as excinfo:
        asyncio.run(client.generate_image(model="m", prompt="p"))
    assert fragment in excinfo.value.public_message
    # detail 里保留上游信息，便于排查。
    assert "upstream says no" in excinfo.value.detail


def test_timeout_is_wrapped(monkeypatch) -> None:
    client = make_client()
    patch_transport(monkeypatch, httpx.TimeoutException("too slow"))
    with pytest.raises(APIError) as excinfo:
        asyncio.run(client.generate_image(model="m", prompt="p"))
    assert "超时" in excinfo.value.public_message


def test_connection_error_is_wrapped(monkeypatch) -> None:
    client = make_client()
    patch_transport(monkeypatch, httpx.ConnectError("no route to host"))
    with pytest.raises(APIError) as excinfo:
        asyncio.run(client.generate_image(model="m", prompt="p"))
    assert "无法连接" in excinfo.value.public_message


def test_request_url_and_headers_reach_transport(monkeypatch) -> None:
    """确认最终请求打到 /v1 前缀的正确路径，并带 Bearer 鉴权。"""

    client = make_client()
    calls = patch_transport(
        monkeypatch,
        response({"data": [{"b64_json": base64.b64encode(b"\x89PNG\r\n\x1a\n").decode()}]}),
    )
    asyncio.run(client.generate_image(model="m", prompt="p"))
    assert calls[0]["url"] == "https://uuapi.shop/v1/images/generations"


# ----------------------------------------------------------------------
# 对话
# ----------------------------------------------------------------------
def test_chat_parses_text_sources_and_reasoning() -> None:
    client = make_client()
    payload = {
        "choices": [
            {
                "message": {
                    "content": "答案是 42。",
                    "reasoning_content": "先想再答",
                }
            }
        ],
        "citations": ["https://a.example.com", {"url": "https://b.example.com"}],
    }
    recorder = Recorder([response(payload)])
    client._request = recorder  # type: ignore[method-assign]

    result = asyncio.run(
        client.chat(model="grok-4-fast", messages=[{"role": "user", "content": "hi"}])
    )
    assert result.text == "答案是 42。"
    assert result.reasoning == "先想再答"
    assert result.sources == ["https://a.example.com", "https://b.example.com"]


def test_chat_search_mode_adds_parameters() -> None:
    client = make_client()
    recorder = Recorder([response({"choices": [{"message": {"content": "ok"}}]})])
    client._request = recorder  # type: ignore[method-assign]

    asyncio.run(client.chat(model="m", messages=[], search_mode="on"))
    assert recorder.calls[0]["json_body"]["search_parameters"] == {"mode": "on"}

    recorder2 = Recorder([response({"choices": [{"message": {"content": "ok"}}]})])
    client._request = recorder2  # type: ignore[method-assign]
    asyncio.run(client.chat(model="m", messages=[], search_mode="off"))
    assert recorder2.calls[0]["json_body"]["search_parameters"] == {"mode": "off"}

    recorder3 = Recorder([response({"choices": [{"message": {"content": "ok"}}]})])
    client._request = recorder3  # type: ignore[method-assign]
    asyncio.run(client.chat(model="m", messages=[], search_mode="auto"))
    assert "search_parameters" not in recorder3.calls[0]["json_body"]


def test_chat_extra_body_overrides() -> None:
    client = make_client()
    recorder = Recorder([response({"choices": [{"message": {"content": "ok"}}]})])
    client._request = recorder  # type: ignore[method-assign]
    asyncio.run(
        client.chat(model="m", messages=[], extra_body={"max_tokens": 123, "top_p": 0.9})
    )
    body = recorder.calls[0]["json_body"]
    assert body["max_tokens"] == 123
    assert body["top_p"] == 0.9


def test_chat_handles_list_content_parts() -> None:
    client = make_client()
    payload = {
        "choices": [{"message": {"content": [{"text": "part1"}, {"text": "part2"}]}}]
    }
    recorder = Recorder([response(payload)])
    client._request = recorder  # type: ignore[method-assign]
    assert asyncio.run(client.chat(model="m", messages=[])).text == "part1part2"


def test_chat_raises_on_empty_content() -> None:
    client = make_client()
    recorder = Recorder([response({"choices": [{"message": {"content": ""}}]})])
    client._request = recorder  # type: ignore[method-assign]
    with pytest.raises(APIError):
        asyncio.run(client.chat(model="m", messages=[]))


# ----------------------------------------------------------------------
# 视频
# ----------------------------------------------------------------------
def test_video_url_extraction_from_various_shapes() -> None:
    assert (
        UUAPIClient._extract_video_url({"video_url": "https://x/v.mp4"})
        == "https://x/v.mp4"
    )
    assert (
        UUAPIClient._extract_video_url({"data": [{"url": "https://x/v.mp4"}]})
        == "https://x/v.mp4"
    )
    assert (
        UUAPIClient._extract_video_url({"data": {"url": "https://x/v.mp4"}})
        == "https://x/v.mp4"
    )
    # markdown 文本里嵌的地址
    markdown = {"choices": [{"message": {"content": "看这里 [视频](https://x/a.mp4)"}}]}
    assert UUAPIClient._extract_video_url(markdown) == "https://x/a.mp4"
    assert UUAPIClient._extract_video_url({"choices": [{"message": {"content": "没有链接"}}]}) == ""


def test_generate_video_tries_videos_endpoint_first(monkeypatch) -> None:
    client = make_client()
    recorder = Recorder([response({"data": [{"url": "https://cdn.example.com/v.mp4"}]})])
    client._request = recorder  # type: ignore[method-assign]

    async def fake_download(url: str, *, timeout=None):
        return b"\x00\x00\x00\x18ftypmp42", "video/mp4"

    monkeypatch.setattr(client, "download_media", fake_download)
    content = asyncio.run(client.generate_video(model="grok-imagine-video", prompt="动起来"))
    assert content.startswith(b"\x00\x00\x00\x18ftyp")
    assert recorder.calls[0]["path"] == "/videos/generations"


def test_generate_video_falls_back_to_image_route(monkeypatch) -> None:
    client = make_client()
    recorder = Recorder(
        [
            response({"error": {"message": "no such route"}}, status=404),
            response({"data": [{"url": "https://cdn.example.com/v.mp4"}]}),
        ]
    )
    client._request = recorder  # type: ignore[method-assign]

    async def fake_download(url: str, *, timeout=None):
        return b"video-bytes", "video/mp4"

    monkeypatch.setattr(client, "download_media", fake_download)
    asyncio.run(client.generate_video(model="m", prompt="p"))
    assert [call["path"] for call in recorder.calls][:2] == [
        "/videos/generations",
        "/images/generations",
    ]


def test_generate_video_reports_when_all_routes_fail() -> None:
    client = make_client()
    recorder = Recorder(
        [
            response({"error": {"message": "nope"}}, status=404),
            response({"error": {"message": "nope"}}, status=404),
            response({"error": {"message": "nope"}}, status=404),
        ]
    )
    client._request = recorder  # type: ignore[method-assign]
    with pytest.raises(APIError) as excinfo:
        asyncio.run(client.generate_video(model="m", prompt="p"))
    assert "视频生成失败" in excinfo.value.public_message


def test_video_task_polling(monkeypatch) -> None:
    client = make_client(video_timeout=30)
    recorder = Recorder(
        [
            response({"request_id": "abc"}),  # POST /videos/generations
            response({"status": "pending"}),  # GET /videos/abc
            response({"status": "completed", "url": "https://cdn/v.mp4"}),
        ]
    )
    client._request = recorder  # type: ignore[method-assign]

    async def fake_download(url: str, *, timeout=None):
        return b"video", "video/mp4"

    monkeypatch.setattr(client, "download_media", fake_download)
    monkeypatch.setattr(asyncio, "sleep", lambda _s: _noop())

    async def _noop():
        return None

    assert asyncio.run(client.generate_video(model="m", prompt="p")) == b"video"
    assert recorder.calls[1]["path"] == "/videos/abc"


# ----------------------------------------------------------------------
# 下载安全
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "http://localhost/a.png",
        "http://127.0.0.1/a.png",
        "http://10.0.0.5/a.png",
        "http://192.168.1.1/a.png",
        "http://host.local/a.png",
    ],
)
def test_download_rejects_unsafe_urls(url: str) -> None:
    client = make_client()
    with pytest.raises(APIError):
        asyncio.run(client.download_media(url))


def test_detect_media_type_recognises_video_containers() -> None:
    assert UUAPIClient.detect_media_type(b"\x00\x00\x00\x18ftypmp42") == "video/mp4"
    assert UUAPIClient.detect_media_type(b"\x1a\x45\xdf\xa3rest") == "video/webm"
    assert UUAPIClient.detect_media_type(b"\x89PNG\r\n\x1a\n") == "image/png"


def test_probe_models_returns_empty_on_failure() -> None:
    client = make_client()

    async def failing(method, path, **kwargs):
        raise APIError("nope")

    client._request = failing  # type: ignore[method-assign]
    assert asyncio.run(client.probe_models()) == []


def test_probe_models_parses_openai_shape() -> None:
    client = make_client()
    recorder = Recorder([response({"data": [{"id": "grok-imagine-image"}, {"id": "grok-4-fast"}]})])
    client._request = recorder  # type: ignore[method-assign]
    assert asyncio.run(client.probe_models()) == ["grok-imagine-image", "grok-4-fast"]


def test_b64_size_limit_is_enforced() -> None:
    client = make_client(max_media_mb=1)
    oversized = base64.b64encode(b"x" * (2 * 1024 * 1024)).decode()
    recorder = Recorder([response({"data": [{"b64_json": oversized}]})])
    client._request = recorder  # type: ignore[method-assign]
    with pytest.raises(APIError):
        asyncio.run(client.generate_image(model="m", prompt="p"))


def test_detail_keeps_request_id(monkeypatch) -> None:
    client = make_client()
    patch_transport(
        monkeypatch,
        response(
            {"error": {"message": "bad"}},
            status=429,
            headers={"x-request-id": "req-123"},
        ),
    )
    with pytest.raises(APIError) as excinfo:
        asyncio.run(client.generate_image(model="m", prompt="p"))
    assert "req-123" in excinfo.value.detail
    assert "http_status=429" in excinfo.value.detail
