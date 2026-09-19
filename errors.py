"""插件统一错误类型。

所有错误对象都带有一个可以安全展示给聊天用户的 ``public_message``，
以及一个只写进日志、不应出现在聊天里的 ``detail``。
"""

from __future__ import annotations


class GrokSuiteError(Exception):
    """插件内所有可预期错误的基类。"""

    def __init__(self, public_message: str, *, detail: str = "") -> None:
        super().__init__(detail or public_message)
        self.public_message = public_message
        self.detail = detail or public_message


class ConfigurationError(GrokSuiteError):
    """配置缺失、格式错误或互相矛盾。"""


class APIError(GrokSuiteError):
    """上游 UUAPI 无法完成请求。"""


class MediaError(GrokSuiteError):
    """图片/视频等媒体读取、下载或校验失败。"""


class QuotaDenied(GrokSuiteError):
    """限流、冷却或配额不足。

    ``retry_after`` 为建议等待秒数，``reason`` 为机器可读的原因标识。
    """

    def __init__(
        self,
        public_message: str,
        *,
        detail: str = "",
        reason: str = "denied",
        retry_after: float = 0.0,
    ) -> None:
        super().__init__(public_message, detail=detail)
        self.reason = reason
        self.retry_after = max(0.0, float(retry_after))
