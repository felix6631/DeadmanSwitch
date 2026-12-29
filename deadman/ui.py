"""tkinter 데스크톱 UI.

- 메인 창: 상태 / 설정 / 부고 문자 / 연락처 / 기록 탭. 창을 닫으면 트레이로 숨는다.
- 생존 확인 팝업: 주기가 되면 항상 위에 뜨는 작은 창. '무사합니다'를 누르면 체크인.
- 발동 화면: 응답 대기시간이 지나면 화면을 덮는 창. 노트북 앞의 측근이 장례 정보를 입력하고
  미리보기 → 동의 체크 → '확인'을 눌러야만 문자가 나간다. 본인은 같은 화면에서 취소할 수 있다.
"""

from __future__ import annotations

import logging
import queue
import threading
import tkinter as tk
from datetime import datetime
from tkinter import messagebox, scrolledtext, ttk
from typing import Callable

from . import db, system
from .core import PROMPT, TRIGGER, Switch, SwitchError
from .messages import FUNERAL_FIELDS, SYSTEM_FIELDS, byte_length, message_type, render

log = logging.getLogger("deadman.ui")

TICK_MS = 15_000
FONT = ("Malgun Gothic", 10)
FONT_BIG = ("Malgun Gothic", 14, "bold")
FONT_TITLE = ("Malgun Gothic", 18, "bold")

STATUS_LABEL = {
    "disarmed": "꺼짐 — 생존 확인을 하지 않습니다",
    "armed": "켜짐 — 주기마다 생존 확인 창을 띄웁니다",
    "prompting": "생존 확인 대기 중",
    "triggered": "발동됨 — 발송 확인 대기 중",
    "sending": "부고 발송 중",
    "sent": "부고 발송 완료",
}

SAMPLE_INFO = {
    "funeral_hall": "OO병원 장례식장 3호실",
    "departure": "12월 3일 오전 8시",
    "burial": "OO추모공원",
    "chief_mourner": "OOO",
    "note": "",
}


def fmt_local(iso: str | None) -> str:
    dt = db.parse_iso(iso)
    return dt.astimezone().strftime("%Y-%m-%d %H:%M") if dt else "-"


def fmt_hours(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, m = divmod(seconds // 60, 60)
    return f"{h}시간 {m}분" if h else f"{m}분"


def fmt_phone(p: str) -> str:
    if len(p) == 11:
        return f"{p[:3]}-{p[3:7]}-{p[7:]}"
    if len(p) == 10:
        return f"{p[:3]}-{p[3:6]}-{p[6:]}"
    return p


def run_in_thread(root: tk.Misc, work: Callable[[], object], done: Callable[[object, Exception | None], None]) -> None:
    """발송처럼 오래 걸리는 작업을 작업 스레드에서 돌리고, 끝나면 UI 스레드에서 done 을 부른다."""
    box: dict = {}

    def target() -> None:
        try:
            box["result"] = work()
        except Exception as exc:  # noqa: BLE001
            box["error"] = exc

    t = threading.Thread(target=target, daemon=True)
    t.start()

    def poll() -> None:
        if t.is_alive():
            root.after(200, poll)
        else:
            done(box.get("result"), box.get("error"))

    poll()


# ====================================================================== 메인 앱
class App:
    def __init__(self, switch: Switch) -> None:
        self.sw = switch
        self.root = tk.Tk()
        self.root.title("데드맨 스위치")
        self.root.geometry("820x620")
        self.root.minsize(800, 620)
        # "*Font" 를 전역으로 걸면 ttk 스타일 글꼴(제목 등)을 덮어쓰므로 tk 위젯에만 건다.
        for cls in ("Text", "Entry", "Listbox", "Button", "Label", "Checkbutton", "Radiobutton"):
            self.root.option_add(f"*{cls}.Font", FONT)
        style = ttk.Style(self.root)
        style.configure(".", font=FONT)
        style.configure("Big.TButton", font=FONT_BIG, padding=10)
        style.configure("Title.TLabel", font=FONT_TITLE)
        style.configure("Big.TLabel", font=FONT_BIG)
        style.configure("Muted.TLabel", foreground="#666")
        style.configure("Danger.TButton", font=FONT_BIG, padding=10, foreground="#a33a2c")

        self.popup: CheckinPopup | None = None
        self.trigger: TriggerScreen | None = None
        self.tray = None
        self.ui_queue: queue.Queue[Callable[[], None]] = queue.Queue()

        self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)
        self._build()
        self.refresh_all()
        self._start_tray()
        self.root.after(200, self._drain_queue)
        self.root.after(500, self.tick)

    # ------------------------------------------------------------ 구성
    def _build(self) -> None:
        nb = ttk.Notebook(self.root)
        nb.pack(fill="both", expand=True, padx=8, pady=8)
        self.status_tab = StatusTab(nb, self)
        self.settings_tab = SettingsTab(nb, self)
        self.template_tab = TemplateTab(nb, self)
        self.contacts_tab = ContactsTab(nb, self)
        self.log_tab = LogTab(nb, self)
        nb.add(self.status_tab, text=" 상태 ")
        nb.add(self.settings_tab, text=" 설정 ")
        nb.add(self.template_tab, text=" 부고 문자 ")
        nb.add(self.contacts_tab, text=" 연락처 ")
        nb.add(self.log_tab, text=" 기록 ")
        nb.bind("<<NotebookTabChanged>>", lambda e: self.log_tab.refresh())

    def refresh_all(self) -> None:
        self.status_tab.refresh()
        self.contacts_tab.refresh()

    def error(self, exc: Exception, parent: tk.Misc | None = None) -> None:
        messagebox.showerror("데드맨 스위치", str(exc), parent=parent or self.root)

    # ------------------------------------------------------------ 주기 작업
    def tick(self) -> None:
        try:
            screen = self.sw.tick()
        except Exception:  # noqa: BLE001 - tick 실패로 감시가 멈추면 안 된다
            log.exception("tick failed")
            screen = None
        try:
            if screen == PROMPT:
                self.show_popup()
            elif screen == TRIGGER:
                self.close_popup()
                self.show_trigger()
            else:
                self.close_popup()
                if self.sw.status()["status"] not in ("sending", "sent"):
                    self.close_trigger()  # 체크인 등으로 취소됐으면 닫고, 발송 결과 화면은 남겨 둔다
            self.status_tab.refresh()
        finally:
            self.root.after(TICK_MS, self.tick)

    def show_popup(self) -> None:
        if self.popup is None or not self.popup.winfo_exists():
            self.popup = CheckinPopup(self)
        self.popup.refresh()
        self.popup.raise_up()

    def close_popup(self) -> None:
        if self.popup is not None and self.popup.winfo_exists():
            self.popup.destroy()
        self.popup = None

    def show_trigger(self) -> None:
        if self.trigger is None or not self.trigger.winfo_exists():
            self.trigger = TriggerScreen(self)
        self.trigger.raise_up()

    def close_trigger(self) -> None:
        if self.trigger is not None and self.trigger.winfo_exists():
            self.trigger.destroy()
        self.trigger = None

    def checkin(self, via: str, parent: tk.Misc | None = None) -> None:
        try:
            self.sw.checkin(via=via)
        except SwitchError as exc:
            self.error(exc, parent)
            return
        self.close_popup()
        self.close_trigger()
        self.status_tab.refresh()

    # ------------------------------------------------------------ 트레이
    def _start_tray(self) -> None:
        try:
            import pystray
            from PIL import Image, ImageDraw
        except ImportError:
            log.warning("pystray/Pillow 가 없어 트레이 아이콘 없이 실행합니다.")
            return
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.ellipse((4, 4, 60, 60), fill=(47, 74, 109, 255))
        d.rectangle((28, 14, 36, 50), fill=(255, 255, 255, 255))
        d.rectangle((18, 24, 46, 31), fill=(255, 255, 255, 255))

        def later(fn: Callable[[], None]) -> Callable[..., None]:
            return lambda *_: self.ui_queue.put(fn)

        menu = pystray.Menu(
            pystray.MenuItem("열기", later(self.show_main), default=True),
            pystray.MenuItem("지금 체크인", later(lambda: self.checkin("트레이"))),
            pystray.MenuItem("종료", later(self.quit)),
        )
        self.tray = pystray.Icon("deadman", img, "데드맨 스위치", menu)
        self.tray.run_detached()

    def _drain_queue(self) -> None:
        while True:
            try:
                fn = self.ui_queue.get_nowait()
            except queue.Empty:
                break
            fn()
        self.root.after(200, self._drain_queue)

    def show_main(self) -> None:
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()
        self.refresh_all()

    def hide_to_tray(self) -> None:
        if self.tray is None:
            self.root.iconify()
            return
        self.root.withdraw()

    def quit(self) -> None:
        status = self.sw.status()["status"]
        if status != "disarmed" and not messagebox.askyesno(
            "데드맨 스위치",
            "종료하면 생존 확인과 발동이 멈춥니다. 정말 종료할까요?\n"
            "(창만 닫으면 트레이에서 계속 실행됩니다)",
            parent=self.root,
        ):
            return
        if self.tray is not None:
            self.tray.stop()
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


# ====================================================================== 탭들
class StatusTab(ttk.Frame):
    def __init__(self, parent: tk.Misc, app: App) -> None:
        super().__init__(parent, padding=16)
        self.app = app
        self.title = ttk.Label(self, style="Title.TLabel")
        self.title.pack(anchor="w")
        self.detail = ttk.Label(self, justify="left")
        self.detail.pack(anchor="w", pady=(10, 16))
        row = ttk.Frame(self)
        row.pack(anchor="w")
        self.btn_checkin = ttk.Button(row, text="지금 체크인", style="Big.TButton",
                                      command=lambda: app.checkin("메인 창"))
        self.btn_arm = ttk.Button(row, text="스위치 켜기", style="Big.TButton", command=self.arm)
        self.btn_disarm = ttk.Button(row, text="스위치 끄기", command=self.disarm)
        self.btn_reset = ttk.Button(row, text="초기화", command=self.reset)
        self.btn_open = ttk.Button(row, text="발동 화면 열기", command=app.show_trigger)
        for b in (self.btn_checkin, self.btn_arm, self.btn_disarm, self.btn_reset, self.btn_open):
            b.pack(side="left", padx=(0, 8))
        self.mode = ttk.Label(self, style="Muted.TLabel")
        self.mode.pack(anchor="w", pady=(18, 0))

    def refresh(self) -> None:
        st = self.app.sw.status()
        s = self.app.sw.settings()
        status = st["status"]
        self.title.configure(text=STATUS_LABEL.get(status, status))
        lines = [f"연락처 {st['contacts']}명 · 확인 주기 {s['interval_hours']}시간 · 응답 대기 {s['response_window_hours']}시간"]
        if status in ("armed", "prompting", "triggered"):
            lines.append(f"마지막 체크인: {fmt_local(st['last_checkin_at'])}")
        if status == "armed":
            lines.append(f"다음 생존 확인: {fmt_local(st['next_prompt_at'])}")
        if status == "prompting":
            left = st["response_window_seconds"] - st["unanswered_seconds"]
            lines.append(f"생존 확인 창이 떠 있습니다. 노트북이 켜진 상태로 {fmt_hours(left)} 더 응답이 없으면 발동합니다.")
        if status == "triggered":
            lines.append(f"발동 시각: {fmt_local(st['triggered_at'])}")
        if status == "sent":
            lines.append(f"발송 완료: {fmt_local(st['sent_at'])}")
        self.detail.configure(text="\n".join(lines))

        def show(btn: ttk.Button, on: bool) -> None:
            btn.pack(side="left", padx=(0, 8)) if on else btn.pack_forget()

        for b in (self.btn_checkin, self.btn_arm, self.btn_disarm, self.btn_reset, self.btn_open):
            b.pack_forget()
        show(self.btn_checkin, status in ("armed", "prompting", "triggered"))
        show(self.btn_arm, status == "disarmed")
        show(self.btn_disarm, status in ("armed", "prompting", "triggered"))
        show(self.btn_open, status in ("triggered", "sending", "sent"))
        show(self.btn_reset, status in ("sent", "triggered"))
        self.mode.configure(
            text="발송 방식: 테스트 모드 (실제 문자가 나가지 않음)" if s["sms_provider"] == "console"
            else "발송 방식: SOLAPI 문자"
        )

    def arm(self) -> None:
        try:
            self.app.sw.arm()
        except SwitchError as exc:
            self.app.error(exc)
        self.refresh()

    def disarm(self) -> None:
        if messagebox.askyesno("데드맨 스위치", "스위치를 끄면 생존 확인을 하지 않습니다. 끌까요?"):
            try:
                self.app.sw.disarm()
            except SwitchError as exc:
                self.app.error(exc)
            self.app.close_popup()
            self.app.close_trigger()
            self.refresh()

    def reset(self) -> None:
        if messagebox.askyesno("데드맨 스위치", "발송 기록을 지우고 꺼진 상태로 되돌립니다. 계속할까요?"):
            try:
                self.app.sw.reset()
            except SwitchError as exc:
                self.app.error(exc)
            self.app.close_trigger()
            self.refresh()


class SettingsTab(ttk.Frame):
    def __init__(self, parent: tk.Misc, app: App) -> None:
        super().__init__(parent, padding=16)
        self.app = app
        s = app.sw.settings()
        self.vars = {
            "owner_name": tk.StringVar(value=s["owner_name"]),
            "interval_hours": tk.StringVar(value=str(s["interval_hours"])),
            "response_window_hours": tk.StringVar(value=str(s["response_window_hours"])),
            "sms_provider": tk.StringVar(value=s["sms_provider"]),
            "solapi_api_key": tk.StringVar(value=s["solapi_api_key"]),
            "solapi_api_secret": tk.StringVar(value=s["solapi_api_secret"]),
            "sms_sender": tk.StringVar(value=s["sms_sender"]),
        }
        self.test_to = tk.StringVar()
        self.autostart = tk.BooleanVar(value=system.autostart_enabled())

        r = 0

        def row(label: str, widget: tk.Widget, hint: str = "") -> None:
            nonlocal r
            ttk.Label(self, text=label).grid(row=r, column=0, sticky="w", pady=4, padx=(0, 12))
            widget.grid(row=r, column=1, sticky="we", pady=(4, 0 if hint else 4))
            r += 1
            if hint:
                # 옆 칸에 두면 긴 설명이 입력칸을 밀어내 선택지가 잘리므로 아래에 둔다.
                ttk.Label(self, text=hint, style="Muted.TLabel").grid(row=r, column=1, sticky="w")
                r += 1

        self.columnconfigure(1, weight=1)
        row("본인 이름", ttk.Entry(self, textvariable=self.vars["owner_name"]), "부고 문자에 들어갑니다")
        row("생존 확인 주기 (시간)", ttk.Entry(self, textvariable=self.vars["interval_hours"], width=8),
            "마지막 체크인 후 이 시간이 지나면 확인 창을 띄웁니다")
        row("응답 대기 (시간)", ttk.Entry(self, textvariable=self.vars["response_window_hours"], width=8),
            "확인 창에 이 시간 동안 응답이 없으면 발동 (노트북이 켜져 있던 시간만 셈)")

        ttk.Separator(self).grid(row=r, column=0, columnspan=2, sticky="we", pady=8)
        r += 1
        prov = ttk.Frame(self)
        ttk.Radiobutton(prov, text="테스트 모드 (보내지 않음)", value="console",
                        variable=self.vars["sms_provider"]).pack(side="left")
        ttk.Radiobutton(prov, text="SOLAPI 문자", value="solapi",
                        variable=self.vars["sms_provider"]).pack(side="left", padx=12)
        row("발송 방식", prov)
        row("SOLAPI API Key", ttk.Entry(self, textvariable=self.vars["solapi_api_key"]))
        row("SOLAPI API Secret", ttk.Entry(self, textvariable=self.vars["solapi_api_secret"], show="•"))
        row("발신번호", ttk.Entry(self, textvariable=self.vars["sms_sender"]), "SOLAPI에 사전 등록한 번호")

        test = ttk.Frame(self)
        ttk.Entry(test, textvariable=self.test_to, width=16).pack(side="left")
        ttk.Button(test, text="테스트 문자 보내기", command=self.test_sms).pack(side="left", padx=8)
        row("테스트 받을 번호", test, "저장한 설정으로 1통 보냅니다")

        ttk.Separator(self).grid(row=r, column=0, columnspan=2, sticky="we", pady=8)
        r += 1
        cb = ttk.Checkbutton(self, text="Windows 시작 시 자동 실행", variable=self.autostart,
                             command=self.toggle_autostart)
        if not system.autostart_supported():
            cb.state(["disabled"])
        cb.grid(row=r, column=0, columnspan=2, sticky="w")
        r += 1
        ttk.Label(self, text=f"데이터 위치: {db.data_dir()}", style="Muted.TLabel", wraplength=640).grid(
            row=r, column=0, columnspan=2, sticky="w", pady=(6, 0))
        r += 1
        ttk.Button(self, text="저장", style="Big.TButton", command=self.save).grid(
            row=r, column=0, sticky="w", pady=(16, 0))

    def values(self) -> dict:
        return {
            **self.app.sw.settings(),
            **{k: v.get() for k, v in self.vars.items()},
            "template": self.app.template_tab.text_value(),
        }

    def save(self) -> None:
        try:
            self.app.sw.save_settings(self.values())
        except SwitchError as exc:
            self.app.error(exc)
            return
        messagebox.showinfo("데드맨 스위치", "저장했습니다.")
        self.app.status_tab.refresh()

    def test_sms(self) -> None:
        to = self.test_to.get()
        try:
            self.app.sw.save_settings(self.values())
        except SwitchError as exc:
            self.app.error(exc)
            return

        def done(result: object, err: Exception | None) -> None:
            if err:
                self.app.error(err)
            elif result == "console":
                messagebox.showinfo("데드맨 스위치", "테스트 모드라 실제로 보내지 않았습니다 (기록 탭에 남음).")
            else:
                messagebox.showinfo("데드맨 스위치", f"{to} 로 테스트 문자를 보냈습니다. 수신을 확인하세요.")

        run_in_thread(self, lambda: self.app.sw.test_sms(to), done)

    def toggle_autostart(self) -> None:
        try:
            system.set_autostart(self.autostart.get())
        except OSError as exc:
            self.app.error(exc)
            self.autostart.set(system.autostart_enabled())


class TemplateTab(ttk.Frame):
    def __init__(self, parent: tk.Misc, app: App) -> None:
        super().__init__(parent, padding=16)
        self.app = app
        self.columnconfigure(0, weight=1)
        self.columnconfigure(1, weight=1)
        self.rowconfigure(1, weight=1)
        ttk.Label(self, text="템플릿").grid(row=0, column=0, sticky="w")
        ttk.Label(self, text="미리보기 (예시 값)").grid(row=0, column=1, sticky="w", padx=(12, 0))
        self.text = scrolledtext.ScrolledText(self, wrap="word", height=14, font=FONT, undo=True)
        self.text.grid(row=1, column=0, sticky="nsew")
        self.text.insert("1.0", app.sw.settings()["template"])
        self.preview = scrolledtext.ScrolledText(self, wrap="word", height=14, font=FONT, state="disabled",
                                                 background="#f4f4f2")
        self.preview.grid(row=1, column=1, sticky="nsew", padx=(12, 0))
        self.info = ttk.Label(self, style="Muted.TLabel")
        self.info.grid(row=2, column=1, sticky="w", padx=(12, 0), pady=4)
        fields = "  ".join(f"{{{k}}} {v}" for k, v in {**SYSTEM_FIELDS, **FUNERAL_FIELDS}.items())
        ttk.Label(self, text="쓸 수 있는 자리표시자:\n" + fields + "\n값이 비어 있는 자리표시자가 있는 줄은 문자에서 빠집니다.",
                  style="Muted.TLabel", wraplength=740, justify="left").grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Button(self, text="저장", style="Big.TButton", command=lambda: app.settings_tab.save()).grid(
            row=4, column=0, sticky="w", pady=(12, 0))
        self.text.bind("<<Modified>>", self._on_modified)
        self.update_preview()

    def text_value(self) -> str:
        return self.text.get("1.0", "end-1c")

    def _on_modified(self, _event: object) -> None:
        if self.text.edit_modified():
            self.text.edit_modified(False)
            self.after_idle(self.update_preview)

    def update_preview(self) -> None:
        owner = self.app.sw.settings()["owner_name"] or "홍길동"
        try:
            out = render(self.text_value(), {**SAMPLE_INFO, "owner_name": owner, "recipient_name": "김철수"})
            info = f"{message_type(out)} · {byte_length(out)}바이트 (90바이트 넘으면 LMS 요금)"
        except ValueError as exc:
            out, info = "", f"오류: {exc}"
        self.preview.configure(state="normal")
        self.preview.delete("1.0", "end")
        self.preview.insert("1.0", out)
        self.preview.configure(state="disabled")
        self.info.configure(text=info)


class ContactsTab(ttk.Frame):
    def __init__(self, parent: tk.Misc, app: App) -> None:
        super().__init__(parent, padding=16)
        self.app = app
        self.editing: int | None = None
        self.name, self.phone, self.memo = tk.StringVar(), tk.StringVar(), tk.StringVar()

        form = ttk.Frame(self)
        form.pack(fill="x")
        for label, var, width in (("이름", self.name, 12), ("전화번호", self.phone, 16), ("메모", self.memo, 24)):
            ttk.Label(form, text=label).pack(side="left")
            ttk.Entry(form, textvariable=var, width=width).pack(side="left", padx=(4, 12))
        self.btn_save = ttk.Button(form, text="추가", command=self.save)
        self.btn_save.pack(side="left")
        ttk.Button(form, text="새로 입력", command=self.clear).pack(side="left", padx=4)

        self.tree = ttk.Treeview(self, columns=("name", "phone", "memo"), show="headings", selectmode="browse")
        for col, text, w in (("name", "이름", 140), ("phone", "전화번호", 140), ("memo", "메모", 300)):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=w, anchor="w")
        self.tree.pack(fill="both", expand=True, pady=10)
        self.tree.bind("<<TreeviewSelect>>", self.on_select)

        bottom = ttk.Frame(self)
        bottom.pack(fill="x")
        ttk.Button(bottom, text="선택 삭제", command=self.delete).pack(side="left")
        self.count = ttk.Label(bottom, style="Muted.TLabel")
        self.count.pack(side="right")

    def refresh(self) -> None:
        self.tree.delete(*self.tree.get_children())
        rows = self.app.sw.contacts()
        for c in rows:
            self.tree.insert("", "end", iid=str(c["id"]), values=(c["name"], fmt_phone(c["phone"]), c["memo"]))
        self.count.configure(text=f"{len(rows)}명")

    def on_select(self, _e: object) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        c = next((c for c in self.app.sw.contacts() if str(c["id"]) == sel[0]), None)
        if c:
            self.editing = c["id"]
            self.name.set(c["name"])
            self.phone.set(fmt_phone(c["phone"]))
            self.memo.set(c["memo"])
            self.btn_save.configure(text="수정 저장")

    def clear(self) -> None:
        self.editing = None
        for v in (self.name, self.phone, self.memo):
            v.set("")
        self.btn_save.configure(text="추가")
        self.tree.selection_remove(self.tree.selection())

    def save(self) -> None:
        try:
            self.app.sw.save_contact(self.name.get(), self.phone.get(), self.memo.get(), self.editing)
        except SwitchError as exc:
            self.app.error(exc)
            return
        self.clear()
        self.refresh()
        self.app.status_tab.refresh()

    def delete(self) -> None:
        sel = self.tree.selection()
        if sel and messagebox.askyesno("데드맨 스위치", "선택한 연락처를 삭제할까요?"):
            self.app.sw.delete_contact(int(sel[0]))
            self.clear()
            self.refresh()
            self.app.status_tab.refresh()


class LogTab(ttk.Frame):
    def __init__(self, parent: tk.Misc, app: App) -> None:
        super().__init__(parent, padding=16)
        self.app = app
        self.tree = ttk.Treeview(self, columns=("at", "kind", "detail"), show="headings")
        for col, text, w in (("at", "시각", 140), ("kind", "종류", 120), ("detail", "내용", 460)):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=w, anchor="w")
        self.tree.pack(fill="both", expand=True)

    def refresh(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for e in self.app.sw.events():
            self.tree.insert("", "end", values=(fmt_local(e["at"]), e["kind"], e["detail"]))


# ================================================================ 생존 확인 팝업
class CheckinPopup(tk.Toplevel):
    def __init__(self, app: App) -> None:
        super().__init__(app.root)
        self.app = app
        self.title("생존 확인")
        self.resizable(False, False)
        self.attributes("-topmost", True)
        self.protocol("WM_DELETE_WINDOW", lambda: None)  # 닫기로 무시할 수 없게
        frame = ttk.Frame(self, padding=24)
        frame.pack()
        ttk.Label(frame, text="생존 확인", style="Title.TLabel").pack()
        self.msg = ttk.Label(frame, justify="center")
        self.msg.pack(pady=(8, 16))
        ttk.Button(frame, text="무사합니다", style="Big.TButton",
                   command=lambda: app.checkin("생존 확인 창", self)).pack(fill="x")
        self.update_idletasks()
        w, h = self.winfo_width(), self.winfo_height()
        x = (self.winfo_screenwidth() - w) // 2
        y = (self.winfo_screenheight() - h) // 3
        self.geometry(f"+{x}+{y}")

    def refresh(self) -> None:
        st = self.app.sw.status()
        left = st["response_window_seconds"] - st["unanswered_seconds"]
        self.msg.configure(
            text=f"{self.app.sw.settings()['owner_name']}님, 무사하시면 아래 버튼을 눌러 주세요.\n"
            f"노트북이 켜진 상태로 {fmt_hours(left)} 더 응답이 없으면\n부고 발송 화면으로 바뀝니다."
        )

    def raise_up(self) -> None:
        self.deiconify()
        self.lift()
        self.attributes("-topmost", True)
        try:
            self.bell()
        except tk.TclError:
            pass


# ==================================================================== 발동 화면
class TriggerScreen(tk.Toplevel):
    def __init__(self, app: App) -> None:
        super().__init__(app.root)
        self.app = app
        self.title("데드맨 스위치 — 부고 발송")
        self.attributes("-topmost", True)
        try:
            self.state("zoomed")
        except tk.TclError:
            self.geometry("900x700")
        self.protocol("WM_DELETE_WINDOW", self.withdraw)
        self.info_vars = {k: tk.StringVar() for k in FUNERAL_FIELDS}
        self.agree = tk.BooleanVar()
        self.busy = False

        outer = ttk.Frame(self, padding=32)
        outer.pack(fill="both", expand=True)
        top = ttk.Frame(outer)
        top.pack(fill="x")
        owner = app.sw.settings()["owner_name"]
        ttk.Label(top, text=f"{owner}님의 부고 발송", style="Title.TLabel").pack(side="left")
        self.cancel_btn = ttk.Button(top, text=f"{owner}입니다, 무사합니다 (취소)",
                                     command=lambda: app.checkin("발동 화면", self))
        self.cancel_btn.pack(side="right")
        self.body = ttk.Frame(outer)
        self.body.pack(fill="both", expand=True, pady=(20, 0))

        status = app.sw.status()
        if status["status"] in ("sending", "sent"):
            self.show_result()
        else:
            self.show_form()

    def raise_up(self) -> None:
        self.deiconify()
        self.lift()
        self.attributes("-topmost", True)

    def _clear(self) -> None:
        for w in self.body.winfo_children():
            w.destroy()

    def _info(self) -> dict[str, str]:
        return {k: v.get() for k, v in self.info_vars.items()}

    # 1단계: 장례 정보 입력
    def show_form(self) -> None:
        self._clear()
        st = self.app.sw.status()
        owner = self.app.sw.settings()["owner_name"]
        ttk.Label(
            self.body,
            text=(
                f"{owner}님이 생존 확인에 응답하지 않아 이 화면이 열렸습니다 ({fmt_local(st['triggered_at'])}).\n"
                "실제 상황이 아니라면 아무것도 누르지 말고 창을 닫거나, 본인이라면 오른쪽 위 '취소'를 누르세요.\n"
                "아래 '확인'을 누르기 전에는 아무에게도 문자가 가지 않습니다."
            ),
            justify="left",
            foreground="#8a5a00",
        ).pack(anchor="w")
        ttk.Label(self.body, text="1. 장례 정보 입력 (모르는 항목은 비워 두세요)", style="Big.TLabel").pack(
            anchor="w", pady=(20, 8))
        form = ttk.Frame(self.body)
        form.pack(anchor="w", fill="x")
        form.columnconfigure(1, weight=1)
        for i, (key, label) in enumerate(FUNERAL_FIELDS.items()):
            ttk.Label(form, text=label).grid(row=i, column=0, sticky="w", pady=4, padx=(0, 12))
            ttk.Entry(form, textvariable=self.info_vars[key], width=60).grid(row=i, column=1, sticky="w", pady=4)
        ttk.Button(self.body, text="다음: 발송 내용 확인", style="Big.TButton", command=self.show_preview).pack(
            anchor="w", pady=20)

    # 2단계: 미리보기 + 동의 + 확인
    def show_preview(self) -> None:
        try:
            rows = self.app.sw.render_all(self._info())
        except SwitchError as exc:
            self.app.error(exc, self)
            return
        self._clear()
        self.agree.set(False)
        owner = self.app.sw.settings()["owner_name"]
        ttk.Label(self.body, text=f"2. 발송 내용 확인 — {len(rows)}명에게 보냅니다. 보낸 뒤에는 되돌릴 수 없습니다.",
                  style="Big.TLabel").pack(anchor="w", pady=(0, 8))
        cols = ttk.Frame(self.body)
        cols.pack(fill="both", expand=True)
        cols.columnconfigure(0, weight=1)
        cols.columnconfigure(1, weight=1)
        cols.rowconfigure(1, weight=1)
        ttk.Label(cols, text=f"미리보기 ({rows[0]['name']}님께 가는 문자 · {rows[0]['type']})" if rows else "").grid(
            row=0, column=0, sticky="w")
        ttk.Label(cols, text="받는 사람").grid(row=0, column=1, sticky="w", padx=(12, 0))
        pv = scrolledtext.ScrolledText(cols, wrap="word", height=12, font=FONT)
        pv.insert("1.0", rows[0]["text"] if rows else "")
        pv.configure(state="disabled")
        pv.grid(row=1, column=0, sticky="nsew")
        tree = ttk.Treeview(cols, columns=("name", "phone", "type"), show="headings", height=12)
        for col, text, w in (("name", "이름", 120), ("phone", "번호", 130), ("type", "종류", 60)):
            tree.heading(col, text=text)
            tree.column(col, width=w)
        for r in rows:
            tree.insert("", "end", values=(r["name"], fmt_phone(r["phone"]), r["type"]))
        tree.grid(row=1, column=1, sticky="nsew", padx=(12, 0))

        ttk.Checkbutton(
            self.body, variable=self.agree, command=self._sync_confirm,
            text=f"{owner}님의 별세가 사실임을 확인했고, 위 내용으로 발송하는 데 동의합니다.",
        ).pack(anchor="w", pady=(16, 8))
        row = ttk.Frame(self.body)
        row.pack(anchor="w")
        ttk.Button(row, text="← 수정", command=self.show_form).pack(side="left")
        self.confirm_btn = ttk.Button(row, text="확인 — 부고 발송", style="Danger.TButton", command=self.confirm)
        self.confirm_btn.pack(side="left", padx=12)
        self.confirm_btn.state(["disabled"])

    def _sync_confirm(self) -> None:
        self.confirm_btn.state(["!disabled"] if self.agree.get() and not self.busy else ["disabled"])

    def confirm(self) -> None:
        if not self.agree.get() or self.busy:
            return
        self.busy = True
        self._sync_confirm()
        self.cancel_btn.state(["disabled"])
        self.confirm_btn.configure(text="발송 중…")

        def done(_r: object, err: Exception | None) -> None:
            self.busy = False
            if err:
                self.cancel_btn.state(["!disabled"])
                self.app.error(err, self)
                if self.app.sw.status()["status"] == "triggered":
                    self.confirm_btn.configure(text="확인 — 부고 발송")
                    self._sync_confirm()
                    return
            self.show_result()
            self.app.status_tab.refresh()

        run_in_thread(self, lambda: self.app.sw.confirm_send(self._info()), done)

    # 3단계: 결과
    def show_result(self) -> None:
        self._clear()
        self.cancel_btn.pack_forget()
        rows = self.app.sw.dispatches()
        sent = sum(r["status"] == "sent" for r in rows)
        failed = sum(r["status"] == "failed" for r in rows)
        ttk.Label(self.body, text=f"발송 결과 — 성공 {sent}명 · 실패 {failed}명 · 전체 {len(rows)}명",
                  style="Big.TLabel").pack(anchor="w")
        if failed:
            ttk.Button(self.body, text=f"실패한 {failed}명에게 다시 보내기", style="Big.TButton",
                       command=self.retry).pack(anchor="w", pady=12)
        tree = ttk.Treeview(self.body, columns=("name", "phone", "status"), show="headings")
        for col, text, w in (("name", "이름", 140), ("phone", "번호", 140), ("status", "상태", 420)):
            tree.heading(col, text=text)
            tree.column(col, width=w, anchor="w")
        label = {"sent": "발송됨", "pending": "대기", "sending": "진행 중"}
        for r in rows:
            st = label.get(r["status"]) or f"실패: {r['error'] or ''}"
            tree.insert("", "end", values=(r["name"], fmt_phone(r["phone"]), st))
        tree.pack(fill="both", expand=True, pady=12)

    def retry(self) -> None:
        if self.busy:
            return
        self.busy = True

        def done(_r: object, err: Exception | None) -> None:
            self.busy = False
            if err:
                self.app.error(err, self)
            self.show_result()

        run_in_thread(self, self.app.sw.retry_failed, done)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    lock = system.acquire_single_instance()
    if lock is None:
        root = tk.Tk()
        root.withdraw()
        messagebox.showinfo("데드맨 스위치", "이미 실행 중입니다. 트레이 아이콘을 확인하세요.")
        return 1
    app = App(Switch(db.default_db_path()))
    app.run()
    lock.close()
    return 0
