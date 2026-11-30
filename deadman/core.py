"""데드맨 스위치 상태 머신 (UI와 무관한 순수 로직).

상태 흐름
    disarmed ─켜기─▶ armed ─(마지막 체크인 + 주기 도달)─▶ prompting ─(응답 대기시간 초과)─▶ triggered
                       ▲                                     │                              │
                       └──────────── 체크인("무사합니다") ───┴──────────────────────────────┘

    triggered ─(측근이 발동 화면에서 장례 정보 입력 후 '확인')─▶ sending ─▶ sent

- prompting: 생존 확인 팝업이 떠 있는 상태.
- 응답 대기시간은 **앱이 실제로 돌고 있던 시간만** 센다. 노트북이 꺼져 있거나 절전이던 시간은
  세지 않으므로, 오래 꺼 두었다 켜도 바로 발동되지 않고 팝업부터 뜬다.
- 문자는 오직 발동 화면에서 '확인'을 눌렀을 때만 나간다. 그 전에는 아무 문자도 보내지 않는다.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta
from typing import Callable

from . import db
from .messages import FUNERAL_FIELDS, message_type, normalize_phone, render, validate_template
from .senders import Sender, build_sender

log = logging.getLogger("deadman.core")

# tick 사이 간격이 이보다 길면 노트북이 꺼져 있었거나 절전이었다고 보고 응답 대기시간에 넣지 않는다.
MAX_TICK_GAP = timedelta(minutes=2)
STALE_SENDING = timedelta(minutes=5)
SUBJECT = "[부고]"

PROMPT = "prompt"
TRIGGER = "trigger"


class SwitchError(Exception):
    """사용자에게 그대로 보여줄 수 있는 오류."""


class Switch:
    def __init__(
        self,
        db_path: str,
        clock: Callable[[], datetime] = db.now_utc,
        sender: Sender | None = None,
    ) -> None:
        self.db_path = db_path
        self.clock = clock
        self._sender = sender  # 테스트용 주입. 없으면 설정값으로 만든다.
        db.init_db(db_path)

    # ------------------------------------------------------------- 공통
    def conn(self) -> sqlite3.Connection:
        return db.connect(self.db_path)

    def sender(self) -> Sender:
        if self._sender is not None:
            return self._sender
        s = self.settings()
        return build_sender(
            s["sms_provider"], s["solapi_api_key"], s["solapi_api_secret"], s["sms_sender"]
        )

    def settings(self) -> dict:
        conn = self.conn()
        try:
            return dict(conn.execute("SELECT * FROM settings WHERE id = 1").fetchone())
        finally:
            conn.close()

    def save_settings(self, values: dict) -> None:
        owner_name = str(values.get("owner_name", "")).strip()
        try:
            interval = int(values["interval_hours"])
            window = int(values["response_window_hours"])
        except (KeyError, ValueError) as exc:
            raise SwitchError("주기와 응답 대기시간은 숫자(시간)로 입력하세요.") from exc
        if not 1 <= interval <= 24 * 365:
            raise SwitchError("확인 주기는 1시간 ~ 1년 사이여야 합니다.")
        if not 1 <= window <= 24 * 90:
            raise SwitchError("응답 대기시간은 1시간 ~ 90일 사이여야 합니다.")
        template = str(values.get("template", ""))
        try:
            validate_template(template)
        except ValueError as exc:
            raise SwitchError(str(exc)) from exc
        provider = values.get("sms_provider", "console")
        if provider not in ("console", "solapi"):
            raise SwitchError("발송 방식이 올바르지 않습니다.")
        sms_sender = str(values.get("sms_sender", "")).strip()
        if sms_sender:
            try:
                sms_sender = normalize_phone(sms_sender)
            except ValueError as exc:
                raise SwitchError(f"발신번호: {exc}") from exc
        conn = self.conn()
        try:
            with db.transaction(conn):
                conn.execute(
                    """UPDATE settings SET owner_name = ?, interval_hours = ?,
                       response_window_hours = ?, template = ?, sms_provider = ?,
                       solapi_api_key = ?, solapi_api_secret = ?, sms_sender = ? WHERE id = 1""",
                    (
                        owner_name,
                        interval,
                        window,
                        template,
                        provider,
                        str(values.get("solapi_api_key", "")).strip(),
                        str(values.get("solapi_api_secret", "")).strip(),
                        sms_sender,
                    ),
                )
                db.log_event(conn, "settings_saved")
        finally:
            conn.close()

    @staticmethod
    def _state(conn: sqlite3.Connection) -> sqlite3.Row:
        return conn.execute("SELECT * FROM state WHERE id = 1").fetchone()

    def status(self) -> dict:
        conn = self.conn()
        try:
            st = dict(self._state(conn))
            s = conn.execute("SELECT interval_hours, response_window_hours FROM settings").fetchone()
            last = db.parse_iso(st["last_checkin_at"])
            st["next_prompt_at"] = db.iso(last + timedelta(hours=s["interval_hours"])) if last else None
            st["response_window_seconds"] = s["response_window_hours"] * 3600
            st["contacts"] = conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]
            return st
        finally:
            conn.close()

    # ------------------------------------------------------------ 연락처
    def contacts(self) -> list[dict]:
        conn = self.conn()
        try:
            return [dict(r) for r in conn.execute("SELECT * FROM contacts ORDER BY name")]
        finally:
            conn.close()

    def save_contact(self, name: str, phone: str, memo: str = "", cid: int | None = None) -> None:
        name = name.strip()
        if not name:
            raise SwitchError("이름을 입력하세요.")
        try:
            phone = normalize_phone(phone)
        except ValueError as exc:
            raise SwitchError(str(exc)) from exc
        conn = self.conn()
        try:
            if cid is None:
                conn.execute(
                    "INSERT INTO contacts (name, phone, memo) VALUES (?, ?, ?)",
                    (name, phone, memo.strip()),
                )
            else:
                conn.execute(
                    "UPDATE contacts SET name = ?, phone = ?, memo = ? WHERE id = ?",
                    (name, phone, memo.strip(), cid),
                )
        except sqlite3.IntegrityError as exc:
            raise SwitchError("이미 등록된 전화번호입니다.") from exc
        finally:
            conn.close()

    def delete_contact(self, cid: int) -> None:
        conn = self.conn()
        try:
            conn.execute("DELETE FROM contacts WHERE id = ?", (cid,))
        finally:
            conn.close()

    # ---------------------------------------------------------- 상태 전이
    def arm(self) -> None:
        s = self.settings()
        problems = []
        if not s["owner_name"]:
            problems.append("본인 이름")
        if not self.contacts():
            problems.append("연락처 1명 이상")
        if problems:
            raise SwitchError("켜기 전에 다음을 설정하세요: " + ", ".join(problems))
        conn = self.conn()
        try:
            with db.transaction(conn):
                if self._state(conn)["status"] != "disarmed":
                    raise SwitchError("이미 켜져 있습니다.")
                self._reset_cycle(conn, "armed")
                db.log_event(conn, "armed")
        finally:
            conn.close()

    def disarm(self) -> None:
        conn = self.conn()
        try:
            with db.transaction(conn):
                if self._state(conn)["status"] in ("sending", "sent"):
                    raise SwitchError("이미 발송이 시작되었습니다. 초기화를 사용하세요.")
                conn.execute(
                    "UPDATE state SET status = 'disarmed', prompt_started_at = NULL, "
                    "unanswered_seconds = 0, triggered_at = NULL WHERE id = 1"
                )
                db.log_event(conn, "disarmed")
        finally:
            conn.close()

    def checkin(self, via: str = "버튼") -> None:
        conn = self.conn()
        try:
            with db.transaction(conn):
                status = self._state(conn)["status"]
                if status not in ("armed", "prompting", "triggered"):
                    raise SwitchError("스위치가 켜져 있지 않습니다.")
                self._reset_cycle(conn, "armed")
                db.log_event(conn, "checkin", via + (" (발동 취소)" if status == "triggered" else ""))
        finally:
            conn.close()

    def reset(self) -> None:
        conn = self.conn()
        try:
            with db.transaction(conn):
                if self._state(conn)["status"] == "sending":
                    raise SwitchError("발송이 진행 중입니다.")
                n = conn.execute("DELETE FROM dispatches").rowcount
                conn.execute(
                    "UPDATE state SET status = 'disarmed', last_checkin_at = NULL, "
                    "prompt_started_at = NULL, unanswered_seconds = 0, triggered_at = NULL, "
                    "funeral_info = NULL, sent_at = NULL WHERE id = 1"
                )
                db.log_event(conn, "reset", f"발송 기록 {n}건 삭제")
        finally:
            conn.close()

    def _reset_cycle(self, conn: sqlite3.Connection, status: str) -> None:
        now = db.iso(self.clock())
        conn.execute(
            "UPDATE state SET status = ?, last_checkin_at = ?, prompt_started_at = NULL, "
            "unanswered_seconds = 0, triggered_at = NULL, last_tick_at = ? WHERE id = 1",
            (status, now, now),
        )

    def tick(self) -> str | None:
        """주기적으로 호출한다. 띄워야 할 화면을 돌려준다: PROMPT, TRIGGER, 또는 None."""
        now = self.clock()
        conn = self.conn()
        try:
            with db.transaction(conn):
                st = self._state(conn)
                s = conn.execute("SELECT * FROM settings WHERE id = 1").fetchone()
                last_tick = db.parse_iso(st["last_tick_at"])
                gap = now - last_tick if last_tick else None
                awake = gap is not None and timedelta(0) <= gap <= MAX_TICK_GAP
                conn.execute("UPDATE state SET last_tick_at = ? WHERE id = 1", (db.iso(now),))
                status = st["status"]

                if status == "armed":
                    due = db.parse_iso(st["last_checkin_at"]) + timedelta(hours=s["interval_hours"])
                    if now >= due:
                        conn.execute(
                            "UPDATE state SET status = 'prompting', prompt_started_at = ?, "
                            "unanswered_seconds = 0 WHERE id = 1",
                            (db.iso(now),),
                        )
                        db.log_event(conn, "prompt")
                        return PROMPT
                    return None

                if status == "prompting":
                    unanswered = st["unanswered_seconds"] + (gap.total_seconds() if awake else 0)
                    if unanswered >= s["response_window_hours"] * 3600:
                        conn.execute(
                            "UPDATE state SET status = 'triggered', triggered_at = ?, "
                            "unanswered_seconds = ? WHERE id = 1",
                            (db.iso(now), unanswered),
                        )
                        db.log_event(conn, "triggered", f"응답 없이 {unanswered / 3600:.1f}시간 경과")
                        return TRIGGER
                    conn.execute(
                        "UPDATE state SET unanswered_seconds = ? WHERE id = 1", (unanswered,)
                    )
                    return PROMPT

                if status == "triggered":
                    return TRIGGER  # 확인 대기 중에는 발동 화면을 계속 앞으로 띄운다
                return None  # sending/sent 는 결과 화면을 강제로 띄우지 않는다
        finally:
            conn.close()

    # -------------------------------------------------------------- 발송
    @staticmethod
    def _clean_info(info: dict[str, str]) -> dict[str, str]:
        return {k: str(info.get(k, "") or "").strip() for k in FUNERAL_FIELDS}

    def render_all(self, info: dict[str, str]) -> list[dict]:
        s = self.settings()
        rows = []
        for c in self.contacts():
            try:
                text = render(
                    s["template"],
                    {**self._clean_info(info), "owner_name": s["owner_name"], "recipient_name": c["name"]},
                )
                kind = message_type(text)
            except ValueError as exc:
                raise SwitchError(str(exc)) from exc
            rows.append({**c, "contact_id": c["id"], "text": text, "type": kind})
        return rows

    def confirm_send(self, info: dict[str, str]) -> None:
        """측근이 발동 화면에서 '확인'을 눌렀을 때. 연락처 전원에게 발송한다."""
        clean = self._clean_info(info)
        rows = self.render_all(clean)
        if not rows:
            raise SwitchError("등록된 연락처가 없습니다.")
        sender = self.sender()  # 설정 오류는 상태를 바꾸기 전에 드러나게 한다
        conn = self.conn()
        try:
            with db.transaction(conn):
                if self._state(conn)["status"] != "triggered":
                    raise SwitchError("발송할 수 있는 상태가 아닙니다.")
                conn.execute("DELETE FROM dispatches")
                conn.executemany(
                    "INSERT INTO dispatches (contact_id, name, phone, text, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    [(r["contact_id"], r["name"], r["phone"], r["text"], db.iso(self.clock())) for r in rows],
                )
                conn.execute(
                    "UPDATE state SET status = 'sending', funeral_info = ? WHERE id = 1",
                    (json.dumps(clean, ensure_ascii=False),),
                )
                db.log_event(conn, "confirmed", f"{len(rows)}명에게 발송 시작")
            self._send_dispatches(conn, sender)
        finally:
            conn.close()

    def retry_failed(self) -> None:
        conn = self.conn()
        try:
            if self._state(conn)["status"] not in ("sending", "sent"):
                raise SwitchError("발송 기록이 없습니다.")
            self._send_dispatches(conn, self.sender())
        finally:
            conn.close()

    def _send_dispatches(self, conn: sqlite3.Connection, sender: Sender) -> None:
        stale = db.iso(self.clock() - STALE_SENDING)
        claim_cond = "(status IN ('pending', 'failed') OR (status = 'sending' AND updated_at < ?))"
        ids = [r["id"] for r in conn.execute(f"SELECT id FROM dispatches WHERE {claim_cond} ORDER BY id", (stale,))]
        for did in ids:
            # 행 단위로 선점해서 한 사람에게 두 번 가지 않게 한다.
            claimed = conn.execute(
                f"UPDATE dispatches SET status = 'sending', attempts = attempts + 1, updated_at = ? "
                f"WHERE id = ? AND {claim_cond}",
                (db.iso(self.clock()), did, stale),
            ).rowcount
            if not claimed:
                continue
            row = conn.execute("SELECT phone, text FROM dispatches WHERE id = ?", (did,)).fetchone()
            try:
                result = sender.send(row["phone"], row["text"], SUBJECT)
                ok, pid, err = result.ok, result.provider_id, result.error
            except Exception as exc:  # noqa: BLE001
                log.exception("dispatch failed")
                ok, pid, err = False, None, str(exc)
            conn.execute(
                "UPDATE dispatches SET status = ?, provider_id = ?, error = ?, updated_at = ? WHERE id = ?",
                ("sent" if ok else "failed", pid, err, db.iso(self.clock()), did),
            )
        with db.transaction(conn):
            counts = dict(conn.execute("SELECT status, COUNT(*) FROM dispatches GROUP BY status").fetchall())
            if self._state(conn)["status"] == "sending" and not counts.get("pending") and not counts.get("sending"):
                conn.execute(
                    "UPDATE state SET status = 'sent', sent_at = ? WHERE id = 1", (db.iso(self.clock()),)
                )
            db.log_event(conn, "dispatch_round", f"성공 {counts.get('sent', 0)}, 실패 {counts.get('failed', 0)}")

    def dispatches(self) -> list[dict]:
        conn = self.conn()
        try:
            return [dict(r) for r in conn.execute("SELECT * FROM dispatches ORDER BY id")]
        finally:
            conn.close()

    def events(self, limit: int = 200) -> list[dict]:
        conn = self.conn()
        try:
            return [
                dict(r)
                for r in conn.execute("SELECT at, kind, detail FROM events ORDER BY id DESC LIMIT ?", (limit,))
            ]
        finally:
            conn.close()

    def test_sms(self, phone: str) -> str:
        try:
            to = normalize_phone(phone)
        except ValueError as exc:
            raise SwitchError(str(exc)) from exc
        sender = self.sender()
        result = sender.send(to, "[데드맨 스위치] 테스트 문자입니다. 발송 설정이 정상입니다.")
        conn = self.conn()
        try:
            db.log_event(conn, "test_sms", f"{to}: {'성공' if result.ok else result.error}")
        finally:
            conn.close()
        if not result.ok:
            raise SwitchError(f"발송 실패: {result.error}")
        return sender.name
