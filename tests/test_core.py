from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from deadman.core import PROMPT, TRIGGER, Switch, SwitchError
from deadman.messages import message_type, normalize_phone, render
from deadman.senders import ConsoleSender, SendResult

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw) -> None:
        self.now += timedelta(**kw)


class FlakySender(ConsoleSender):
    def __init__(self) -> None:
        super().__init__()
        self.fail_numbers: set[str] = set()

    def send(self, to, text, subject=""):
        if to in self.fail_numbers:
            return SendResult(ok=False, error="테스트 실패")
        return super().send(to, text, subject)


@pytest.fixture
def env(tmp_path):
    clock = Clock()
    sender = FlakySender()
    sw = Switch(str(tmp_path / "t.sqlite3"), clock=clock, sender=sender)
    s = sw.settings()
    sw.save_settings(
        {
            **s,
            "owner_name": "홍길동",
            "interval_hours": 24,
            "response_window_hours": 6,
            "template": "[부고] {owner_name}님 별세\n빈소: {funeral_hall}\n발인: {departure}\n{note}",
        }
    )
    for i in range(3):
        sw.save_contact(f"친구{i}", f"010-5555-000{i}")
    return sw, sender, clock


def run_awake(sw: Switch, clock: Clock, hours: float, step_minutes: int = 2) -> str | None:
    """노트북이 켜진 채로 hours 시간 동안 2분마다 tick (MAX_TICK_GAP 이내)."""
    result = None
    for _ in range(int(hours * 60 / step_minutes)):
        clock.advance(minutes=step_minutes)
        result = sw.tick()
    return result


def jump(sw: Switch, clock: Clock, hours: float) -> str | None:
    """시간을 한 번에 건너뛰고 tick (armed 단계에서는 tick 간격이 결과에 영향을 주지 않는다)."""
    clock.advance(hours=hours)
    return sw.tick()


def to_trigger(sw: Switch, clock: Clock) -> None:
    sw.arm()
    assert jump(sw, clock, 24) == PROMPT
    assert run_awake(sw, clock, 6.1) == TRIGGER


# ------------------------------------------------------------------ 메시지
def test_normalize_phone():
    assert normalize_phone("010-1234-5678") == "01012345678"
    assert normalize_phone("+82 10 1234 5678") == "01012345678"
    with pytest.raises(ValueError):
        normalize_phone("12345")


def test_render_drops_empty_lines():
    text = render(
        "부고 {owner_name}\n빈소: {funeral_hall}\n장지: {burial}\n\n{note}",
        {"owner_name": "홍길동", "funeral_hall": "OO장례식장"},
    )
    assert text == "부고 홍길동\n빈소: OO장례식장"


def test_message_type():
    assert message_type("가" * 45) == "SMS"
    assert message_type("가" * 46) == "LMS"


# ---------------------------------------------------------------- 상태 머신
def test_arm_requires_setup(tmp_path):
    sw = Switch(str(tmp_path / "x.sqlite3"), clock=Clock(), sender=ConsoleSender())
    with pytest.raises(SwitchError, match="본인 이름"):
        sw.arm()


def test_prompt_after_interval(env):
    sw, sender, clock = env
    sw.arm()
    assert jump(sw, clock, 23.9) is None
    assert jump(sw, clock, 0.2) == PROMPT
    assert sw.status()["status"] == "prompting"
    assert sender.outbox == []  # 확인 전에는 아무 문자도 보내지 않는다


def test_checkin_on_prompt_resets(env):
    sw, _, clock = env
    sw.arm()
    jump(sw, clock, 25)
    sw.checkin()
    assert sw.status()["status"] == "armed"
    assert jump(sw, clock, 23) is None


def test_trigger_after_response_window_awake_time(env):
    sw, sender, clock = env
    sw.arm()
    assert jump(sw, clock, 24.5) == PROMPT
    assert run_awake(sw, clock, 5) == PROMPT
    assert run_awake(sw, clock, 1.5) == TRIGGER
    assert sw.status()["status"] == "triggered"
    assert sender.outbox == []  # 발동만으로는 문자가 나가지 않는다


def test_laptop_off_time_does_not_count(env):
    sw, _, clock = env
    sw.arm()
    sw.tick()
    # 노트북을 2주 꺼 두었다가 켬 → 바로 발동되지 않고 팝업부터
    clock.advance(days=14)
    assert sw.tick() == PROMPT
    assert sw.status()["unanswered_seconds"] == 0
    # 팝업이 뜬 뒤 1시간 켜져 있다가 절전 3일, 다시 켜짐 → 여전히 팝업
    run_awake(sw, clock, 1)
    clock.advance(days=3)
    assert sw.tick() == PROMPT
    assert sw.status()["unanswered_seconds"] == pytest.approx(3600, abs=61)
    # 나머지 5시간 넘게 켜져 있으면 발동
    assert run_awake(sw, clock, 5.1) == TRIGGER


def test_checkin_cancels_trigger(env):
    sw, _, clock = env
    to_trigger(sw, clock)
    assert sw.status()["status"] == "triggered"
    sw.checkin(via="발동 화면")
    assert sw.status()["status"] == "armed"
    assert sw.tick() is None


def test_disarmed_never_prompts(env):
    sw, _, clock = env
    assert jump(sw, clock, 48) is None


def test_confirm_sends_to_all(env):
    sw, sender, clock = env
    to_trigger(sw, clock)
    info = {"funeral_hall": "OO병원 장례식장 1호실", "departure": "1월 3일 오전 8시"}
    preview = sw.render_all(info)
    assert len(preview) == 3 and "OO병원" in preview[0]["text"]
    assert sender.outbox == []  # 미리보기는 발송하지 않음

    sw.confirm_send(info)
    assert sw.status()["status"] == "sent"
    assert sorted(n for n, _ in sender.outbox) == ["01055550000", "01055550001", "01055550002"]
    assert all("1월 3일" in t and "{" not in t for _, t in sender.outbox)

    with pytest.raises(SwitchError):
        sw.confirm_send(info)  # 두 번 눌러도 다시 보내지 않는다
    assert len(sender.outbox) == 3


def test_confirm_only_when_triggered(env):
    sw, sender, _ = env
    sw.arm()
    with pytest.raises(SwitchError):
        sw.confirm_send({})
    assert sender.outbox == []


def test_retry_only_failed(env):
    sw, sender, clock = env
    to_trigger(sw, clock)
    sender.fail_numbers.add("01055550001")
    sw.confirm_send({})
    assert sorted(d["status"] for d in sw.dispatches()) == ["failed", "sent", "sent"]

    sender.fail_numbers.clear()
    sw.retry_failed()
    assert all(d["status"] == "sent" for d in sw.dispatches())
    assert len(sender.outbox) == 3  # 성공한 사람에게는 다시 가지 않음


def test_reset_after_sent(env):
    sw, _, clock = env
    to_trigger(sw, clock)
    sw.confirm_send({})
    sw.reset()
    assert sw.status()["status"] == "disarmed" and sw.dispatches() == []


def test_settings_validation(env):
    sw, *_ = env
    s = sw.settings()
    with pytest.raises(SwitchError):
        sw.save_settings({**s, "template": "{unknown}"})
    with pytest.raises(SwitchError):
        sw.save_settings({**s, "interval_hours": 0})


def test_duplicate_contact(env):
    sw, *_ = env
    with pytest.raises(SwitchError, match="이미"):
        sw.save_contact("중복", "01055550000")
