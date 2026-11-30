"""전화번호 정규화, 부고 템플릿 렌더링, SMS/LMS 판별."""

from __future__ import annotations

import re
import string

SMS_MAX_BYTES = 90
LMS_MAX_BYTES = 2000

# 템플릿에서 쓸 수 있는 장례 정보 필드 (신뢰인이 입력)
FUNERAL_FIELDS: dict[str, str] = {
    "funeral_hall": "빈소 (장례식장, 호실)",
    "departure": "발인 일시",
    "burial": "장지",
    "chief_mourner": "상주",
    "note": "추가 안내 (계좌, 조문 안내 등)",
}
# 시스템이 채우는 필드
SYSTEM_FIELDS: dict[str, str] = {
    "owner_name": "본인 이름 (설정값)",
    "recipient_name": "받는 사람 이름 (연락처)",
}
ALLOWED_FIELDS = set(FUNERAL_FIELDS) | set(SYSTEM_FIELDS)


class TemplateError(ValueError):
    pass


def normalize_phone(raw: str) -> str:
    digits = re.sub(r"\D", "", raw or "")
    if digits.startswith("82") and len(digits) >= 11:
        digits = "0" + digits[2:]
    if not re.fullmatch(r"0\d{8,10}", digits):
        raise ValueError(f"올바르지 않은 전화번호입니다: {raw!r}")
    return digits


def _placeholders(text: str) -> list[str]:
    names = []
    for _, field, _, _ in string.Formatter().parse(text):
        if field is None:
            continue
        if field == "" or not field.isidentifier():
            raise TemplateError(f"템플릿 자리표시자 형식이 잘못되었습니다: {{{field}}}")
        names.append(field)
    return names


def validate_template(template: str) -> None:
    if not template.strip():
        raise TemplateError("템플릿이 비어 있습니다.")
    try:
        names = _placeholders(template)
    except ValueError as exc:  # 짝이 맞지 않는 중괄호 등
        raise TemplateError(str(exc)) from exc
    unknown = sorted(set(names) - ALLOWED_FIELDS)
    if unknown:
        raise TemplateError(f"알 수 없는 자리표시자: {', '.join(unknown)}")


def render(template: str, values: dict[str, str]) -> str:
    """템플릿을 채운다. 자리표시자가 있는 줄인데 값이 모두 비어 있으면 그 줄은 지운다."""
    validate_template(template)
    clean = {k: (values.get(k) or "").strip() for k in ALLOWED_FIELDS}
    out: list[str] = []
    for line in template.split("\n"):
        names = _placeholders(line)
        if names and all(not clean[n] for n in names):
            continue
        out.append(line.format(**clean))
    text = "\n".join(out)
    text = re.sub(r"\n{3,}", "\n\n", text)  # 줄을 지우며 생긴 빈 줄 정리
    return text.strip()


def byte_length(text: str) -> int:
    """국내 문자 과금 기준(EUC-KR, 한글 2바이트)에 가까운 길이."""
    return len(text.encode("cp949", errors="replace"))


def message_type(text: str) -> str:
    n = byte_length(text)
    if n <= SMS_MAX_BYTES:
        return "SMS"
    if n <= LMS_MAX_BYTES:
        return "LMS"
    raise ValueError(f"메시지가 너무 깁니다 ({n}바이트, 최대 {LMS_MAX_BYTES}바이트).")
