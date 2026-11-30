"""메시지 발송 채널.

- ConsoleSender: 실제로 보내지 않고 로그에만 남긴다 (기본값, 테스트용).
- SolapiSender : SOLAPI(솔라피) 문자 API v4로 SMS/LMS를 보낸다.

카카오톡은 부수 채널로 계획되어 있으며 같은 Sender 인터페이스로 붙일 수 있다.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol

import httpx

from .messages import message_type

log = logging.getLogger("deadman.sender")


@dataclass
class SendResult:
    ok: bool
    provider_id: str | None = None
    error: str | None = None


class Sender(Protocol):
    name: str

    def send(self, to: str, text: str, subject: str = "") -> SendResult: ...


class ConsoleSender:
    name = "console"

    def __init__(self) -> None:
        self.outbox: list[tuple[str, str]] = []

    def send(self, to: str, text: str, subject: str = "") -> SendResult:
        kind = message_type(text)
        self.outbox.append((to, text))
        log.warning("[DRY-RUN %s] to=%s\n%s", kind, to, text)
        return SendResult(ok=True, provider_id=f"console-{len(self.outbox)}")


class SolapiSender:
    """SOLAPI v4 단건 발송.

    주의: SOLAPI 공식 문서를 이 저장소 작업 중 확인하지 못했다. 실제 키로
    앱의 '테스트 문자' 버튼으로 먼저 동작을 확인할 것.
    """

    name = "solapi"
    URL = "https://api.solapi.com/messages/v4/send"

    def __init__(self, api_key: str, api_secret: str, sender: str, timeout: float = 15.0):
        if not (api_key and api_secret and sender):
            raise ValueError("SOLAPI_API_KEY, SOLAPI_API_SECRET, DMS_SMS_SENDER 가 모두 필요합니다.")
        self.api_key = api_key
        self.api_secret = api_secret
        self.sender = sender
        self.client = httpx.Client(timeout=timeout)

    def _auth_header(self) -> str:
        date = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        salt = secrets.token_hex(16)
        signature = hmac.new(
            self.api_secret.encode(), (date + salt).encode(), hashlib.sha256
        ).hexdigest()
        return f"HMAC-SHA256 apiKey={self.api_key}, date={date}, salt={salt}, signature={signature}"

    def send(self, to: str, text: str, subject: str = "") -> SendResult:
        kind = message_type(text)
        message: dict[str, str] = {"to": to, "from": self.sender, "text": text, "type": kind}
        if kind == "LMS" and subject:
            message["subject"] = subject
        try:
            resp = self.client.post(
                self.URL,
                json={"message": message},
                headers={"Authorization": self._auth_header()},
            )
        except httpx.HTTPError as exc:
            return SendResult(ok=False, error=f"네트워크 오류: {exc}")
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code >= 400:
            msg = body.get("errorMessage") or body.get("errorCode") or resp.text[:200]
            return SendResult(ok=False, error=f"HTTP {resp.status_code}: {msg}")
        status = str(body.get("statusCode", ""))
        if status and not status.startswith("2"):
            return SendResult(ok=False, error=f"{status}: {body.get('statusMessage', '')}")
        return SendResult(ok=True, provider_id=body.get("messageId"))


def build_sender(provider: str, api_key: str = "", api_secret: str = "", sender: str = "") -> Sender:
    if provider == "solapi":
        return SolapiSender(api_key, api_secret, sender)
    if provider == "console":
        return ConsoleSender()
    raise ValueError(f"알 수 없는 발송 방식: {provider}")
