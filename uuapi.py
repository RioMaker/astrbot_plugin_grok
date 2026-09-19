"""UUAPI（OpenAI 兼容网关）异步客户端。

对接文档：https://uuapi.shop/docs

* 文生图  ``POST {base}/images/generations``  JSON
* 图生图  ``POST {base}/images/edits``        ``multipart/form-data``
* 视频/对话 ``POST {base}/chat/completions``  JSON

``base`` 已经包含 ``/v1``。请求统一带 ``Authorization: Bearer <key>``。

成本可控性：所有请求都有超时；返回的图片会做大小、协议和私网地址校验，
避免上游返回任意 URL 时被当成 SSRF 入口。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import ipaddress
import json
import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

import httpx

from .errors import APIError

# 上游可能把视频地址放在文本/markdown 里，这里做一次宽松提取。
_URL_RE = re.compile(r"https?://[^\s\"'<>\)\]]+", re.IGNORECASE)
_VIDEO_SUFFIXES = (".mp4", ".webm", ".mov", ".m4v", ".mkv")


@dataclass(slots=True)
class ImageResult:
    content: bytes
    media_type: str
    revised_prompt: str = ""

    @property
    def extension(self) -> str:
        return {
            "image/jpeg": ".jpg",
            "image/webp": ".webp",
            "image/png": ".png",
            "image/gif": ".gif",
        }.get(self.media_type, ".png")


@dataclass(slots=True)
class ChatResult:
    text: str
    sources: list[str] = field(default_factory=list)
    reasoning: str = ""


class UUAPIClient:
    """极简但健壮的 UUAPI 客户端。"""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        user_agent: str = "AstrBot-GrokSuite/1.0",
        image_timeout: float = 180.0,
        video_timeout: float = 600.0,
        chat_timeout: float = 90.0,
        max_media_mb: int = 60,
        edit_image_field: str = "image",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        if not api_key:
            raise APIError("尚未配置 API Key。")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.user_agent = user_agent
        self.image_timeout = max(15.0, float(image_timeout))
        self.video_timeout = max(30.0, float(video_timeout))
        self.chat_timeout = max(10.0, float(chat_timeout))
        self.max_media_bytes = max(1, int(max_media_mb)) * 1024 * 1024
        self.edit_image_field = (
            edit_image_field if edit_image_field in {"image", "image[]"} else "image"
        )
        self.extra_headers = {
            str(key): str(value) for key, value in (extra_headers or {}).items()
        }

    # ------------------------------------------------------------------
    # 基础请求
    # ------------------------------------------------------------------
    def _headers(self, *, json_body: bool = True) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "User-Agent": self.user_agent,
            "Accept": "application/json",
        }
        if json_body:
            headers["Content-Type"] = "application/json"
        headers.update(self.extra_headers)
        return headers

    def _timeout(self, total: float) -> httpx.Timeout:
        return httpx.Timeout(total, connect=min(30.0, total))

    @staticmethod
    def _error_detail(response: httpx.Response) -> str:
        try:
            payload = response.json()
            error = payload.get("error", payload) if isinstance(payload, dict) else payload
            if isinstance(error, dict):
                upstream = str(error.get("message") or error.get("code") or error)
            else:
                upstream = str(error)
        except Exception:
            upstream = response.text
        request_id = next(
            (
                response.headers.get(name)
                for name in ("x-request-id", "request-id", "x-trace-id", "cf-ray")
                if response.headers.get(name)
            ),
            "",
        )
        parts = [f"http_status={response.status_code}"]
        if request_id:
            parts.append(f"request_id={request_id[:120]}")
        parts.append(f"upstream={upstream[:600]}")
        return " ".join(parts)

    @classmethod
    def _http_error(cls, response: httpx.Response, *, operation: str) -> APIError:
        status = response.status_code
        if status in {401, 403}:
            message = f"{operation}鉴权失败，请检查 API Key 与分组权限。"
        elif status == 404:
            message = f"{operation}接口不存在（HTTP 404），请检查 API 地址与模型名。"
        elif status == 429:
            message = f"{operation}被限流或上游额度不足，请稍后重试。"
        elif status in {400, 413, 422}:
            message = f"{operation}请求被拒绝，可能是参数不兼容或内容未通过上游审核。"
        elif status >= 500:
            message = f"{operation}上游服务暂时异常（HTTP {status}），请稍后重试。"
        else:
            message = f"{operation}返回错误（HTTP {status}）。"
        return APIError(message, detail=cls._error_detail(response))

    async def _request(
        self,
        method: str,
        path: str,
        *,
        operation: str,
        timeout: float,
        json_body: dict[str, object] | None = None,
        form_data: dict[str, str] | None = None,
        files: list[tuple[str, tuple[str, bytes, str]]] | None = None,
    ) -> httpx.Response:
        url = f"{self.base_url}{path}"
        try:
            async with httpx.AsyncClient(
                headers=self._headers(json_body=json_body is not None),
                timeout=self._timeout(timeout),
                follow_redirects=True,
            ) as client:
                response = await client.request(
                    method,
                    url,
                    json=json_body,
                    data=form_data,
                    files=files,  # type: ignore[arg-type]
                )
        except httpx.TimeoutException as exc:
            raise APIError(
                f"{operation}超时（超过 {timeout:.0f} 秒），可稍后重试或在配置中调大超时。",
                detail=f"operation={operation} path={path} timeout={timeout} error={exc}",
            ) from exc
        except httpx.HTTPError as exc:
            raise APIError(
                f"无法连接{operation}，请检查 API 地址与网络。",
                detail=f"operation={operation} path={path} error={type(exc).__name__}: {exc}",
            ) from exc
        if response.status_code >= 400:
            raise self._http_error(response, operation=operation)
        return response

    async def _post_json(
        self,
        path: str,
        payload: dict[str, object],
        *,
        operation: str,
        timeout: float,
    ) -> dict[str, object]:
        response = await self._request(
            "POST", path, operation=operation, timeout=timeout, json_body=payload
        )
        try:
            data = response.json()
        except json.JSONDecodeError as exc:
            raise APIError(
                f"{operation}返回了无法解析的响应。", detail=response.text[:400]
            ) from exc
        if not isinstance(data, dict):
            raise APIError(f"{operation}返回格式不正确。")
        return data

    # ------------------------------------------------------------------
    # 图片
    # ------------------------------------------------------------------
    async def generate_image(
        self, *, model: str, prompt: str, size: str = "", n: int = 1
    ) -> list[ImageResult]:
        payload: dict[str, object] = {
            "model": model,
            "prompt": prompt,
            "n": max(1, min(10, int(n))),
        }
        if size:
            payload["size"] = size
        data = await self._post_json(
            "/images/generations",
            payload,
            operation="生图",
            timeout=self.image_timeout,
        )
        return await self._parse_images(data, operation="生图")

    async def edit_image(
        self,
        *,
        model: str,
        prompt: str,
        sources: list[tuple[str, bytes, str]],
        size: str = "",
        n: int = 1,
    ) -> list[ImageResult]:
        if not sources:
            return await self.generate_image(model=model, prompt=prompt, size=size, n=n)
        form_data: dict[str, str] = {
            "model": model,
            "prompt": prompt,
            "n": str(max(1, min(10, int(n)))),
        }
        if size:
            form_data["size"] = size
        files: list[tuple[str, tuple[str, bytes, str]]] = [
            (self.edit_image_field, source) for source in sources
        ]
        response = await self._request(
            "POST",
            "/images/edits",
            operation="参考图生图",
            timeout=self.image_timeout,
            form_data=form_data,
            files=files,
        )
        try:
            data = response.json()
        except json.JSONDecodeError as exc:
            raise APIError("参考图生图返回了无法解析的响应。") from exc
        if not isinstance(data, dict):
            raise APIError("参考图生图返回格式不正确。")
        return await self._parse_images(data, operation="参考图生图")

    async def _parse_images(
        self, payload: dict[str, object], *, operation: str
    ) -> list[ImageResult]:
        items = payload.get("data")
        if not isinstance(items, list) or not items:
            # 少数网关直接把单张图放在顶层。
            items = [payload]
        results: list[ImageResult] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            revised_prompt = str(item.get("revised_prompt") or "")
            encoded = item.get("b64_json") or item.get("image_base64")
            if encoded:
                content = self._decode_base64(str(encoded))
                results.append(
                    ImageResult(
                        content,
                        self._detect_image_type(content),
                        revised_prompt,
                    )
                )
                continue
            url = str(item.get("url") or "").strip()
            if url:
                content, media_type = await self.download_media(url)
                results.append(ImageResult(content, media_type, revised_prompt))
        if not results:
            raise APIError(
                f"{operation}没有返回图片数据。",
                detail=json.dumps(payload, ensure_ascii=False)[:400],
            )
        return results

    def _decode_base64(self, value: str) -> bytes:
        encoded = value.strip()
        if encoded.startswith("data:"):
            _, _, encoded = encoded.partition(",")
        if len(encoded) > (self.max_media_bytes * 4 // 3) + 8192:
            raise APIError("返回的图片超过允许的大小上限。")
        try:
            content = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise APIError("返回的 Base64 图片无效。") from exc
        if not content:
            raise APIError("返回的图片内容为空。")
        if len(content) > self.max_media_bytes:
            raise APIError("返回的图片超过允许的大小上限。")
        return content

    # ------------------------------------------------------------------
    # 视频
    # ------------------------------------------------------------------
    async def generate_video(
        self,
        *,
        model: str,
        prompt: str,
        sources: list[tuple[str, bytes, str]] | None = None,
        size: str = "",
        duration: int = 0,
        use_async: bool = True,
    ) -> bytes:
        """视频生成。

        网关对视频的暴露方式并不统一，``/videos/generations`` 与
        ``/images/generations`` 都可能是视频入口，因此按优先级依次尝试，
        任一步拿到可下载的媒体地址即返回视频字节：

        1. ``POST /videos/generations``（当前网关已注册的视频路由）
        2. ``POST /images/generations``（部分实现把视频放在图片路由）
        3. ``POST /chat/completions``（兼容把视频塞进对话响应的实现）

        若响应只返回任务号，会自动轮询 ``GET /videos/{id}`` 与
        ``GET /images/tasks/{id}`` 直到出片或超时。

        ``use_async`` 仅为兼容旧配置保留，当前网关没有图片异步路由。
        """

        payload: dict[str, object] = {"model": model, "prompt": prompt}
        if size:
            payload["size"] = size
        if duration:
            payload["duration"] = int(duration)

        errors: list[str] = []
        for path, operation in (
            ("/videos/generations", "视频生成"),
            ("/images/generations", "视频生成(图片路由)"),
        ):
            try:
                data = await self._post_json(
                    path, payload, operation=operation, timeout=self.video_timeout
                )
            except APIError as exc:
                errors.append(f"{path}: {exc.public_message}")
                continue
            video = await self._video_from_payload(data)
            if video:
                return video
            task_id = self._extract_task_id(data)
            if task_id:
                with contextlib.suppress(APIError):
                    return await self._poll_video_task(task_id)

        try:
            video = await self._video_via_chat(
                model=model, prompt=prompt, sources=sources, size=size, duration=duration
            )
            if video:
                return video
        except APIError as exc:
            errors.append(f"chat: {exc.public_message}")

        raise APIError(
            "视频生成失败：所有可用接口都没有返回可下载的视频。"
            "请确认当前 API Key 的分组已开通视频生成权限，并核对视频模型名。",
            detail=" | ".join(errors)[:800] or "no attempts recorded",
        )

    async def _poll_video_task(self, task_id: str) -> bytes:
        """轮询视频任务，两个候选查询路由都尝试。"""

        interval = 5.0
        waited = 0.0
        last_error = ""
        while waited < self.video_timeout:
            await asyncio.sleep(interval)
            waited += interval
            for path in (f"/videos/{task_id}", f"/images/tasks/{task_id}"):
                try:
                    response = await self._request(
                        "GET",
                        path,
                        operation="视频生成(轮询)",
                        timeout=self.chat_timeout,
                    )
                except APIError as exc:
                    last_error = exc.public_message
                    continue
                with contextlib.suppress(json.JSONDecodeError):
                    data = response.json()
                    if not isinstance(data, dict):
                        continue
                    state = str(data.get("status") or data.get("state") or "").casefold()
                    if state in {"failed", "error", "cancelled", "canceled"}:
                        raise APIError(
                            "视频生成任务在上游失败。",
                            detail=json.dumps(data, ensure_ascii=False)[:400],
                        )
                    video = await self._video_from_payload(data)
                    if video:
                        return video
        raise APIError(
            "视频生成超时，上游任务没有在限定时间内完成。",
            detail=last_error or f"task_id={task_id}",
        )

    @staticmethod
    def _extract_task_id(payload: dict[str, object]) -> str:
        for key in ("task_id", "id", "request_id"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                return value
        data = payload.get("data")
        if isinstance(data, dict):
            for key in ("task_id", "id"):
                value = data.get(key)
                if isinstance(value, str) and value:
                    return value
        return ""

    async def _video_from_payload(self, payload: dict[str, object]) -> bytes:
        url = self._extract_video_url(payload)
        if not url:
            return b""
        content, _media_type = await self.download_media(url, timeout=self.video_timeout)
        return content

    async def _video_via_chat(
        self,
        *,
        model: str,
        prompt: str,
        sources: list[tuple[str, bytes, str]] | None,
        size: str,
        duration: int,
    ) -> bytes:
        """把视频请求退化成 ``chat/completions``，兼容参考图输入。"""

        content: list[dict[str, object]] = [{"type": "text", "text": prompt}]
        for _name, data, media_type in sources or []:
            encoded = base64.b64encode(data).decode("ascii")
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{media_type};base64,{encoded}"},
                }
            )
        inner: dict[str, object] = {
            "model": model,
            "stream": False,
            "messages": [{"role": "user", "content": content}],
        }
        if size:
            inner["size"] = size
        if duration:
            inner["duration"] = int(duration)
        data = await self._post_json(
            "/chat/completions",
            inner,
            operation="视频生成",
            timeout=self.video_timeout,
        )
        return await self._video_from_payload(data)

    @classmethod
    def _extract_video_url(cls, payload: dict[str, object]) -> str:
        for key in ("video_url", "url", "video", "output", "download_url"):
            value = payload.get(key)
            if isinstance(value, str) and value.startswith("http"):
                return value
        items = payload.get("data")
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    for key in ("url", "video_url", "download_url"):
                        value = item.get(key)
                        if isinstance(value, str) and value.startswith("http"):
                            return value
        if isinstance(items, dict):
            for key in ("url", "video_url", "download_url"):
                value = items.get(key)
                if isinstance(value, str) and value.startswith("http"):
                    return value
        text = cls._extract_chat_text(payload)
        if not text:
            return ""
        candidates = _URL_RE.findall(text)
        for candidate in candidates:
            if candidate.casefold().split("?")[0].endswith(_VIDEO_SUFFIXES):
                return candidate
        return candidates[0] if candidates else ""

    @staticmethod
    def _extract_chat_text(payload: dict[str, object]) -> str:
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            return ""
        first = choices[0]
        if not isinstance(first, dict):
            return ""
        message = first.get("message")
        if not isinstance(message, dict):
            return str(first.get("text") or "")
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                str(part.get("text", ""))
                for part in content
                if isinstance(part, dict)
            )
        return ""

    # ------------------------------------------------------------------
    # 对话
    # ------------------------------------------------------------------
    async def chat(
        self,
        *,
        model: str,
        messages: list[dict[str, object]],
        search_mode: str = "auto",
        temperature: float = 0.6,
        max_tokens: int = 0,
        extra_body: dict[str, object] | None = None,
    ) -> ChatResult:
        payload: dict[str, object] = {
            "model": model,
            "stream": False,
            "temperature": float(temperature),
            "messages": messages,
        }
        if max_tokens > 0:
            payload["max_tokens"] = int(max_tokens)
        if search_mode == "on":
            payload["search_parameters"] = {"mode": "on"}
        elif search_mode == "off":
            payload["search_parameters"] = {"mode": "off"}
        if extra_body:
            payload.update(extra_body)

        data = await self._post_json(
            "/chat/completions",
            payload,
            operation="对话",
            timeout=self.chat_timeout,
        )
        text = self._extract_chat_text(data)
        reasoning = ""
        choices = data.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            message = choices[0].get("message")
            if isinstance(message, dict):
                reasoning = str(message.get("reasoning_content") or "")
        sources = self._extract_sources(data)
        if not text.strip():
            raise APIError(
                "对话接口没有返回内容。",
                detail=json.dumps(data, ensure_ascii=False)[:300],
            )
        return ChatResult(text=text, sources=sources, reasoning=reasoning)

    @staticmethod
    def _extract_sources(payload: dict[str, object]) -> list[str]:
        """从 ``citations`` / ``sources`` / 正文链接中收集引用来源。"""

        found: list[str] = []
        choices = payload.get("choices")
        containers: list[object] = [payload]
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            containers.append(choices[0])
            message = choices[0].get("message")
            if isinstance(message, dict):
                containers.append(message)
        for container in containers:
            if not isinstance(container, dict):
                continue
            for key in ("citations", "sources", "search_results", "references"):
                value = container.get(key)
                if not isinstance(value, list):
                    continue
                for item in value:
                    if isinstance(item, str) and item.startswith("http"):
                        found.append(item)
                    elif isinstance(item, dict):
                        url = item.get("url") or item.get("link")
                        if isinstance(url, str) and url.startswith("http"):
                            found.append(url)
        deduped: list[str] = []
        for url in found:
            if url not in deduped:
                deduped.append(url)
        return deduped

    # ------------------------------------------------------------------
    # 媒体下载
    # ------------------------------------------------------------------
    @staticmethod
    def _validate_url(url: str) -> None:
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise APIError("上游返回了不安全的媒体地址。")
        hostname = parsed.hostname.casefold()
        if hostname in {"localhost", "localhost.localdomain"} or hostname.endswith(
            ".local"
        ):
            raise APIError("上游返回了本地网络地址，已拒绝下载。")
        try:
            ip = ipaddress.ip_address(hostname)
        except ValueError:
            return
        if not ip.is_global:
            raise APIError("上游返回了私有网络地址，已拒绝下载。")

    async def download_media(
        self, url: str, *, timeout: float | None = None
    ) -> tuple[bytes, str]:
        self._validate_url(url)
        total_timeout = min(self.video_timeout if timeout is None else timeout, 600.0)
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout(total_timeout),
                follow_redirects=True,
                headers={"User-Agent": self.user_agent},
            ) as client, client.stream("GET", url) as response:
                response.raise_for_status()
                header_type = (
                    response.headers.get("content-type", "").split(";", 1)[0].strip()
                )
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > self.max_media_bytes:
                        raise APIError("下载的媒体文件超过允许的大小上限。")
                    chunks.append(chunk)
        except APIError:
            raise
        except httpx.HTTPError as exc:
            raise APIError(
                "无法下载上游返回的媒体文件。", detail=f"url={url[:200]} error={exc}"
            ) from exc
        content = b"".join(chunks)
        if not content:
            raise APIError("上游返回的媒体文件为空。")
        detected = self._detect_image_type(content)
        if detected:
            return content, detected
        return content, header_type or "application/octet-stream"

    @staticmethod
    def _detect_image_type(content: bytes) -> str:
        if content.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if content.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if content.startswith(b"RIFF") and content[8:12] == b"WEBP":
            return "image/webp"
        if content.startswith(b"GIF8"):
            return "image/gif"
        return ""

    @staticmethod
    def detect_media_type(content: bytes, fallback: str = "") -> str:
        detected = UUAPIClient._detect_image_type(content)
        if detected:
            return detected
        if content[4:8] == b"ftyp":
            return "video/mp4"
        if content.startswith(b"\x1a\x45\xdf\xa3"):
            return "video/webm"
        return fallback or "application/octet-stream"

    # ------------------------------------------------------------------
    # 工具方法
    # ------------------------------------------------------------------
    async def probe_models(self) -> list[str]:
        """尽力获取可用模型列表；失败时返回空列表，不抛异常。"""

        for path in ("/models", "/image/models"):
            try:
                response = await self._request(
                    "GET", path, operation="模型列表", timeout=min(30.0, self.chat_timeout)
                )
            except APIError:
                continue
            with contextlib.suppress(json.JSONDecodeError):
                data = response.json()
                items = data.get("data") if isinstance(data, dict) else None
                if isinstance(items, list):
                    names = [
                        str(item.get("id"))
                        for item in items
                        if isinstance(item, dict) and item.get("id")
                    ]
                    if names:
                        return names
        return []
