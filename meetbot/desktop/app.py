"""Small Windows window: pick the sources, press record, get an mp3 (and optionally upload it)."""

import json
import logging
import os
import queue
import re
import shutil
import threading
import time
import tkinter as tk
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timedelta
from pathlib import Path
from tkinter import messagebox, ttk

from .. import startup
from ..platform_info import IS_MAC, IS_WINDOWS, app_dir, default_recordings_dir, mono_font, notify, open_folder, ui_font
from .audio import Device, LocalRecorder, auto_loopbacks, list_devices
from ..addresses import parse_addresses
from . import direct, permissions
from .client import fetch_bots, fetch_meetings, set_mail_to, set_meeting, upload
from .localcal import ICS_EVERY, OUTLOOK_EVERY, meeting_dicts, new_source, read_source
from .micuse import other_programs_using_mic
from .schedule import (END_GRACE, QUIET_AFTER_END, SOUND_LEVEL, MicWatch, due_meeting, next_meeting, parse_meetings,
                       quiet_text, stop_reason)
from .single import claim
from .tray import Tray

log = logging.getLogger(__name__)
APP_DIR = app_dir()
SETTINGS_PATH = APP_DIR / "desktop.json"
NO_MIC = "（不錄麥克風）"
AUTO_LOOP = "（自動：錄所有播放裝置）"  # listen to every playback device at once (e.g. both modes of a Bluetooth headset)
NOTICE = "⚠ 錄音前請先告知與會者，並遵守公司規定與當地法規。這個工具不會在會議裡顯示任何錄音提示。"


@dataclass
class Settings:
    save_dir: str = str(default_recordings_dir())
    server_url: str = ""
    password: str = ""
    auto_upload: bool = True
    # Direct mode (no MeetBot server): upload to the transcription site, then mail the result.
    transcribe_url: str = ""
    my_email: str = ""
    mail_organizer: bool = False
    direct_jobs: list = field(default_factory=list)  # see direct.py
    split_channels: bool = False
    loopback_name: str = ""
    loopback_auto: bool = True  # record every playback device at once, instead of the one named above
    mic_name: str = ""
    auto_calendar: bool = False
    handled: dict = field(default_factory=dict)  # meeting key -> iso time it was started or declined
    notified: dict = field(default_factory=dict)  # recording id -> iso time its transcript result was announced
    quiet_seconds: int = QUIET_AFTER_END  # fallback: after the meeting's scheduled end, this much silence stops it
    end_grace_seconds: int = END_GRACE  # the meeting program let go of the microphone this long ago -> stop
    # Own calendar (used when there is no server address): the sources the user connected, and the meetings
    # ticked for recording (key -> iso time it was ticked).
    local_sources: list = field(default_factory=list)
    local_selected: dict = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> "Settings":
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            known = {f.name for f in fields(cls)}
            return cls(**{k: v for k, v in data.items() if k in known})
        except (OSError, ValueError, TypeError):
            return cls()

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=1), encoding="utf-8")


def clock(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


class App:
    def __init__(self, root: tk.Tk, settings_path: Path = SETTINGS_PATH, use_tray: bool = False, background: bool = False):
        self.root = root
        self.settings_path = settings_path
        self.in_tray = False  # the window is hidden and only the tray icon shows
        self.tray: Tray | None = Tray(self._tray_action) if use_tray and Tray.available else None
        self.s = Settings.load(settings_path)
        self.defaults = direct.load_defaults()  # meetbot-defaults.json from whoever handed out the program
        if not self.s.transcribe_url:
            self.s.transcribe_url = str(self.defaults.get("transcribe_url", ""))
        self.events: queue.Queue = queue.Queue()
        self.rec: LocalRecorder | None = None
        self.busy = False
        self.exit_after = False
        # Calendar-driven recording
        self.meetings: list[dict] = []  # latest list from the server, times parsed
        self.poll_error: str | None = None
        self.poll_cfg: tuple[str, str] | None = None  # (server url, password) while polling is on
        self.poll_interval = 30.0  # seconds between asking the server
        self.countdown_seconds = 15
        self.countdown_win: tk.Toplevel | None = None
        self.auto_meeting: dict | None = None  # the meeting the running recording was started for
        self.last_sound = time.monotonic()
        self.mic_watch = MicWatch()  # other programs' use of the microphone during an automatic recording
        self._mic_idle_since: float | None = None
        self._mic_checked = 0.0
        self._poll_wake = threading.Event()
        # Own calendar, read by the worker thread: source id -> its events / when to read it next
        self._local_events: dict[str, list] = {}
        self._local_due: dict[str, float] = {}
        self.local_status: dict[str, str | None] = {}  # source id -> problem message, or None when it reads fine
        self.local_counts: dict[str, int] = {}
        self.loopbacks: list[Device]
        self.mics: list[Device]
        self.loopbacks, self.mics, default_loop, default_mic = list_devices()
        self._build(default_loop, default_mic)
        self._sync_cfg()
        threading.Thread(target=self._calendar_loop, name="calendar-poll", daemon=True).start()
        self._direct_wake = threading.Event()
        threading.Thread(target=self._direct_loop, name="direct-upload", daemon=True).start()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.bind_all("<Command-q>" if IS_MAC else "<Control-q>", lambda e: self.quit_app())
        if self.tray is not None and not self.tray.start():
            self.tray = None
        # Started at sign-in: stay out of the way if the calendar recording is already set up.
        if background and self.tray is not None and self.s.auto_calendar and self.s.server_url:
            self._hide_to_tray(first_time=False)
        elif background and self.tray is not None:
            self.status_var.set("還沒設定行事曆自動錄音。請填好伺服器網址並勾選「依行事曆自動錄音」，之後這個視窗會自己縮到系統匣。")
        self._poll()

    # ---- window --------------------------------------------------------------------------

    def _build(self, default_loop: Device | None, default_mic: Device | None) -> None:
        root = self.root
        root.title("會議錄音（桌面版）")
        root.resizable(False, False)
        # Pixel width of the form, scaled with the screen's DPI so long texts wrap at the window edge.
        wrap = int(500 * root.winfo_fpixels("1i") / 96)
        self.notebook = ttk.Notebook(root)
        self.notebook.grid(sticky="nsew")
        f = ttk.Frame(self.notebook, padding=14)
        self.notebook.add(f, text="  錄音  ")
        self._build_meetings_tab(wrap)
        row = 0

        ttk.Label(f, text="會議名稱（選填）").grid(row=row, column=0, sticky="w")
        self.title_var = tk.StringVar()
        self.title_entry = ttk.Entry(f, textvariable=self.title_var, width=46)
        self.title_entry.grid(row=row, column=1, columnspan=2, sticky="ew", pady=3)
        row += 1

        ttk.Label(f, text="對方的聲音（播放裝置）").grid(row=row, column=0, sticky="w")
        self.loop_box = ttk.Combobox(f, values=[AUTO_LOOP] + [d.name.removesuffix(" [Loopback]") for d in self.loopbacks],
                                     state="readonly", width=44)
        self.loop_box.grid(row=row, column=1, columnspan=2, sticky="ew", pady=3)
        self.loop_box.current(0 if self.s.loopback_auto or not self.loopbacks
                              else 1 + self._pick(self.loopbacks, self.s.loopback_name, default_loop))
        row += 1

        ttk.Label(f, text="我的麥克風").grid(row=row, column=0, sticky="w")
        self.mic_box = ttk.Combobox(f, values=[NO_MIC] + [d.name for d in self.mics], state="readonly", width=44)
        self.mic_box.grid(row=row, column=1, columnspan=2, sticky="ew", pady=3)
        self.mic_box.current(0 if self.s.mic_name == NO_MIC or not self.mics
                             else 1 + self._pick(self.mics, self.s.mic_name, default_mic))
        row += 1

        self.refresh_btn = ttk.Button(f, text="↻ 重新偵測音訊裝置", command=self._refresh_devices)
        self.refresh_btn.grid(row=row, column=1, sticky="w", pady=(0, 2))
        ttk.Label(f, text="（剛連上藍牙耳機時按一下）", foreground="#6b7280").grid(row=row, column=2, sticky="w", pady=(0, 2))
        row += 1

        self.split_var = tk.BooleanVar(value=self.s.split_channels)
        self.split_check = ttk.Checkbutton(f, text="分開左右聲道（左 = 我，右 = 對方，方便分辨誰在說話）", variable=self.split_var)
        self.split_check.grid(row=row, column=0, columnspan=3, sticky="w", pady=(2, 8))
        row += 1

        self.button = tk.Button(f, text="●  開始錄音", font=(ui_font(), 13, "bold"), width=16,
                                bg="#2563eb", fg="white", activebackground="#1d4ed8", activeforeground="white",
                                relief="flat", command=self.toggle)
        self.button.grid(row=row, column=0, columnspan=2, sticky="w", pady=4, ipady=4)
        self.time_label = ttk.Label(f, text="00:00:00", font=(mono_font(), 18))
        self.time_label.grid(row=row, column=2, sticky="e")
        row += 1

        self.meters = {}
        for key, label in (("sys", "對方的聲音"), ("mic", "我的聲音")):
            ttk.Label(f, text=label).grid(row=row, column=0, sticky="w")
            bar = ttk.Progressbar(f, maximum=100, length=300)
            bar.grid(row=row, column=1, columnspan=2, sticky="ew", pady=2)
            self.meters[key] = bar
            row += 1

        self.status_var = tk.StringVar(value="準備好了。開會前按「開始錄音」，會議結束後按「停止錄音」。")
        ttk.Label(f, textvariable=self.status_var, wraplength=wrap, font=(ui_font(), 10, "bold")
                  ).grid(row=row, column=0, columnspan=3, sticky="w", pady=(8, 2))
        row += 1

        up = ttk.LabelFrame(f, text="錄完後自動上傳轉錄、寄會議摘要", padding=8)
        up.grid(row=row, column=0, columnspan=3, sticky="ew", pady=6)
        up.columnconfigure(1, weight=1)
        self.auto_var = tk.BooleanVar(value=self.s.auto_upload)
        ttk.Checkbutton(up, text="自動上傳", variable=self.auto_var).grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(up, text="轉錄網站網址").grid(row=1, column=0, sticky="w")
        self.tx_var = tk.StringVar(value=self.s.transcribe_url)
        ttk.Entry(up, textvariable=self.tx_var, width=40).grid(row=1, column=1, sticky="ew", pady=2)
        ttk.Label(up, text="我的 email").grid(row=2, column=0, sticky="w")
        self.mail_var = tk.StringVar(value=self.s.my_email)
        ttk.Entry(up, textvariable=self.mail_var, width=40).grid(row=2, column=1, sticky="ew", pady=2)
        self.mail_org_var = tk.BooleanVar(value=self.s.mail_organizer)
        ttk.Checkbutton(up, text="同時寄給會議召集人（行事曆上有召集人時）", variable=self.mail_org_var
                        ).grid(row=3, column=0, columnspan=2, sticky="w")
        ttk.Label(up, text="錄音會直接上傳到轉錄網站，轉錄完成後把會議摘要寄到你的 email。", foreground="#6b7280",
                  wraplength=wrap - 30).grid(row=4, column=0, columnspan=2, sticky="w", pady=(2, 4))
        # The MeetBot server is for administrators: folded away unless an address is already set.
        self.adv_var = tk.BooleanVar(value=bool(self.s.server_url))
        ttk.Checkbutton(up, text="進階：改用 MeetBot 伺服器（有架設才需要，一般使用者不用）", variable=self.adv_var,
                        command=self._toggle_advanced).grid(row=5, column=0, columnspan=2, sticky="w")
        self.url_var = tk.StringVar(value=self.s.server_url)
        self.pw_var = tk.StringVar(value=self.s.password)
        self._adv_widgets = [ttk.Label(up, text="伺服器網址"), ttk.Entry(up, textvariable=self.url_var, width=40),
                             ttk.Label(up, text="密碼"), ttk.Entry(up, textvariable=self.pw_var, show="•", width=40)]
        for i, w in enumerate(self._adv_widgets):
            w.grid(row=6 + i // 2, column=i % 2, sticky="w" if i % 2 == 0 else "ew", pady=2)
        self._toggle_advanced()
        row += 1

        cal = ttk.LabelFrame(f, text="依行事曆自動錄音", padding=8)
        cal.grid(row=row, column=0, columnspan=3, sticky="ew", pady=6)
        self.cal_var = tk.BooleanVar(value=self.s.auto_calendar)
        ttk.Checkbutton(cal, text="會議開始前自動倒數並開始錄音（只錄在「即將到來的會議」分頁勾選的會議）",
                        variable=self.cal_var, command=self._toggle_calendar).grid(row=0, column=0, sticky="w")
        self.cal_status_var = tk.StringVar()
        ttk.Label(cal, textvariable=self.cal_status_var, wraplength=wrap - 30, foreground="#6b7280"
                  ).grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.url_var.trace_add("write", self._sync_cfg)  # uses the same server address and password as the upload
        self.pw_var.trace_add("write", self._sync_cfg)
        self.startup_var = tk.BooleanVar(value=startup.is_enabled("desktop"))
        ttk.Checkbutton(cal, text=("登入 Windows 時自動啟動，縮在右下角系統匣常駐（不用每次手動開）" if IS_WINDOWS else
                                   "登入 Mac 時自動啟動，縮在 Dock 常駐（不用每次手動開）" if IS_MAC else
                                   "登入時自動啟動，縮在系統匣常駐（不用每次手動開）"),
                        variable=self.startup_var, command=self._toggle_startup).grid(row=2, column=0, sticky="w", pady=(6, 0))
        row += 1

        ttk.Label(f, text="錄音存放位置").grid(row=row, column=0, sticky="w")
        self.dir_var = tk.StringVar(value=self.s.save_dir)
        ttk.Entry(f, textvariable=self.dir_var, width=36).grid(row=row, column=1, sticky="ew", pady=2)
        ttk.Button(f, text="開啟資料夾", command=self.open_folder).grid(row=row, column=2, sticky="e", padx=(6, 0))
        row += 1

        ttk.Label(f, text=NOTICE, wraplength=wrap, foreground="#6b7280").grid(row=row, column=0, columnspan=3, sticky="w", pady=(10, 0))
        self.locked = [self.title_entry, self.loop_box, self.mic_box, self.split_check, self.refresh_btn]

    # ---- upcoming meetings tab -----------------------------------------------------------

    def _build_meetings_tab(self, wrap: int) -> None:
        scale = self.root.winfo_fpixels("1i") / 96
        tab = ttk.Frame(self.notebook, padding=14)
        self.notebook.add(tab, text="  即將到來的會議  ")
        self.meet_hint = tk.StringVar()
        ttk.Label(tab, textvariable=self.meet_hint, wraplength=wrap, foreground="#6b7280", justify="left"
                  ).grid(row=0, column=0, columnspan=2, sticky="w")
        # Own-calendar sources (only without a server): what is connected, and buttons to connect more
        self.meet_sources = ttk.Frame(tab)
        self.meet_sources.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        self._src_sig = None
        canvas = tk.Canvas(tab, width=wrap, height=int(330 * scale), highlightthickness=0)
        bar = ttk.Scrollbar(tab, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=bar.set)
        canvas.grid(row=2, column=0, sticky="nsew", pady=(8, 4))
        bar.grid(row=2, column=1, sticky="ns", pady=(8, 4))
        self.meet_inner = ttk.Frame(canvas)
        canvas.create_window((0, 0), window=self.meet_inner, anchor="nw")
        self.meet_inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        wheel = lambda e: canvas.yview_scroll(-1 * (e.delta // 120), "units")
        canvas.bind("<Enter>", lambda e: canvas.bind_all("<MouseWheel>", wheel))
        canvas.bind("<Leave>", lambda e: canvas.unbind_all("<MouseWheel>"))
        self.meet_status = tk.StringVar()
        ttk.Label(tab, textvariable=self.meet_status, wraplength=wrap, foreground="#b45309").grid(row=3, column=0, columnspan=2, sticky="w")
        self._meet_sig = None
        self._meet_wrap = int(wrap * 0.5)
        self._meet_vars: list[tk.BooleanVar] = []

    def _render_meetings(self) -> None:
        """Rebuild the list when what the server says changed (rebuilding every tick would eat clicks)."""
        now = datetime.now().astimezone()
        shown = [m for m in self.meetings if m["end"] > now]
        local = self._local_mode()
        self._render_sources(local)
        if local:
            self.meet_hint.set("勾選要錄的會議，由這台電腦錄（不用會議連結）。勾好的會議會在開始前 30 秒跳出倒數視窗，再自動開始。\n"
                               "會議清單來自你自己的行事曆，下面可以" + ("連結 Outlook 或" if IS_WINDOWS else ("連結 Mac 行事曆或" if IS_MAC else "")) + "貼上 ICS 連結。")
        else:
            self.meet_hint.set("勾選要錄的會議：「桌面錄音」是由這台電腦錄（不用會議連結），「機器人」是派機器人進會議。\n"
                               "兩個擇一；勾好的會議會在開始前 30 秒跳出倒數視窗，再自動開始。")
        if not local and self.poll_error and not shown:
            sig = ("error", self.poll_error)
        else:
            sig = (local,) + tuple((m["key"], bool(m.get("desktop")), bool(m.get("record")), m["title"], bool(m.get("meeting_url")),
                                    tuple(m.get("mail_wanted") or ()), tuple(m.get("mail_blocked") or ()), m.get("mail_source", ""),
                                    m.get("organizer_email", "")) for m in shown)
        if sig == self._meet_sig:
            return
        self._meet_sig = sig
        for w in self.meet_inner.winfo_children():
            w.destroy()
        self._meet_vars = []
        if sig[:1] == ("error",):
            ttk.Label(self.meet_inner, text=f"⚠ 讀不到行事曆：{self.poll_error}", wraplength=self._meet_wrap, foreground="#b45309").grid(sticky="w", pady=8)
            return
        if not shown:
            if local and not self.s.local_sources:
                text = "還沒連結行事曆。請按上面的" + ("「連結本機 Outlook」，或" if IS_WINDOWS else ("「連結 Mac 行事曆」，或" if IS_MAC else "")) + "「貼上 ICS 連結…」。"
            elif local:
                text = "未來 7 天沒有會議（或上面的行事曆讀取有問題，請看上方的訊息）。"
            else:
                text = "目前沒有即將到來的會議。\n（網頁「行事曆設定」連結過行事曆，這裡才看得到會議。）"
            ttk.Label(self.meet_inner, text=text, foreground="#6b7280", justify="left", wraplength=self._meet_wrap * 2).grid(sticky="w", pady=8)
            return
        weekdays = "一二三四五六日"
        for r, m in enumerate(shown):
            left = ttk.Frame(self.meet_inner)
            left.grid(row=r, column=0, sticky="w", padx=(0, 10), pady=4)
            ttk.Label(left, text=m["title"], wraplength=self._meet_wrap, font=(ui_font(), 10, "bold"), justify="left").grid(sticky="w")
            s, e = m["start"].astimezone(), m["end"].astimezone()
            ttk.Label(left, text=f"{s.month}/{s.day}（{weekdays[s.weekday()]}）{s:%H:%M}–{e:%H:%M}", foreground="#6b7280").grid(sticky="w")
            kinds = (("desktop", "桌面錄音", "desktop"),)
            if not local:  # the mail and bot parts belong to the server
                line, warn = self._mail_line(m)
                ttk.Label(left, text=line, wraplength=self._meet_wrap, foreground="#374151", justify="left").grid(sticky="w", pady=(2, 0))
                if warn:
                    ttk.Label(left, text=warn, wraplength=self._meet_wrap, foreground="#b45309", justify="left").grid(sticky="w")
                ttk.Button(self.meet_inner, text="收件者…", width=8, command=lambda m=m: self._edit_mail(m)).grid(row=r, column=3, padx=(6, 0))
                kinds += (("bot", "機器人", "record"),)
            for col, (kind, label, flag) in enumerate(kinds, start=1):
                var = tk.BooleanVar(value=bool(m.get(flag)))
                self._meet_vars.append(var)
                box = ttk.Checkbutton(self.meet_inner, text=label, variable=var,
                                      command=lambda m=m, k=kind, v=var: self._set_meeting(m, k, v))
                if kind == "bot" and not m.get("meeting_url"):
                    box.configure(state="disabled")  # nothing for a bot to join
                box.grid(row=r, column=col, padx=6)
        self.meet_inner.columnconfigure(0, weight=1)

    # ---- own calendar (no server) --------------------------------------------------------

    def _local_mode(self) -> bool:
        """With no server address the recorder reads the user's own calendar itself."""
        return not self.url_var.get().strip()

    def _render_sources(self, local: bool) -> None:
        """The panel above the list: connected calendars (with their state) and the buttons to connect more."""
        if not local:
            if self._src_sig != "hidden":
                self._src_sig = "hidden"
                self.meet_sources.grid_remove()
            return
        sig = (tuple((s["id"], s["name"]) for s in self.s.local_sources), tuple(sorted(self.local_status.items())),
               tuple(sorted(self.local_counts.items())))
        if sig == self._src_sig:
            return
        self._src_sig = sig
        self.meet_sources.grid()
        for w in self.meet_sources.winfo_children():
            w.destroy()
        top = ttk.Frame(self.meet_sources)
        top.grid(sticky="w")
        ttk.Label(top, text="我的行事曆：", font=(ui_font(), 10, "bold")).grid(row=0, column=0, sticky="w")
        if IS_WINDOWS:  # Outlook is read through COM, which only exists on Windows
            ttk.Button(top, text="連結本機 Outlook", command=self._add_outlook).grid(row=0, column=1, padx=(8, 4))
        elif IS_MAC:  # the Calendar app, which also shows Exchange / Outlook, Google and iCloud accounts
            ttk.Button(top, text="連結 Mac 行事曆（含 Outlook）", command=self._add_mac_calendar).grid(row=0, column=1, padx=(8, 4))
        ttk.Button(top, text="貼上 ICS 連結…", command=self._add_ics).grid(row=0, column=2, padx=4)
        for s in self.s.local_sources:
            row = ttk.Frame(self.meet_sources)
            row.grid(sticky="w", pady=(4, 0))
            problem = self.local_status.get(s["id"])
            if problem:
                state, color = f"⚠ {problem}", "#b45309"
            elif s["id"] in self.local_counts:
                state, color = f"✓ 讀到 {self.local_counts[s['id']]} 場會議", "#15803d"
            else:
                state, color = "讀取中…", "#6b7280"
            ttk.Label(row, text=s["name"], font=(ui_font(), 9, "bold")).grid(row=0, column=0, sticky="w")
            ttk.Label(row, text=state, foreground=color, wraplength=self._meet_wrap * 2 - 120, justify="left").grid(row=0, column=1, sticky="w", padx=8)
            ttk.Button(row, text="移除", width=5, command=lambda sid=s["id"]: self._remove_source(sid)).grid(row=0, column=2, padx=4)

    def _set_sources(self, sources: list) -> None:
        self.s.local_sources = sources
        self.save_settings()
        self._src_sig = None
        self._poll_wake.set()

    def _add_mac_calendar(self) -> None:
        if any(s["kind"] == "mac" for s in self.s.local_sources):
            self.meet_status.set("已經連結過 Mac 行事曆了。")
            return
        self.meet_status.set("正在讀取 Mac 的行事曆…（第一次 macOS 會問你要不要允許）")
        self._try_add(new_source("mac"))

    def _add_outlook(self) -> None:
        if any(s["kind"] == "outlook" for s in self.s.local_sources):
            self.meet_status.set("已經連結過本機 Outlook 了。")
            return
        self.meet_status.set("正在讀取 Outlook…")
        self._try_add(new_source("outlook"))

    def _try_add(self, source: dict) -> None:
        """Check that the calendar can be read before keeping it, so a wrong link is reported right away."""
        def work() -> None:
            try:
                events = read_source(source)
                self.events.put(("local_added", (source, len(events))))
            except Exception as e:
                self.events.put(("meeting_error", str(e)))

        threading.Thread(target=work, name="add-calendar", daemon=True).start()

    def _add_ics(self) -> None:
        win = tk.Toplevel(self.root)
        win.title("貼上 ICS 行事曆連結")
        win.transient(self.root)
        win.resizable(False, False)
        ttk.Label(win, text="貼上你的行事曆「ICS 訂閱連結」（以 https:// 或 webcal:// 開頭）。\n"
                            "Outlook 網頁版：設定 → 行事曆 → 共用行事曆 → 發佈行事曆 → 複製 ICS 連結。\n"
                            "Google 行事曆：設定 → 你的行事曆 → 整合行事曆 → 「iCal 格式的私人網址」。\n"
                            "這個連結等於你的行事曆密碼，請勿轉傳給別人。",
                  foreground="#6b7280", padding=(12, 12, 12, 6), justify="left").grid(sticky="w", columnspan=2)
        url = tk.StringVar()
        entry = ttk.Entry(win, textvariable=url, width=70)
        entry.grid(sticky="ew", padx=12, columnspan=2)
        err = tk.StringVar()
        ttk.Label(win, textvariable=err, foreground="#b91c1c", padding=(12, 4, 12, 0), wraplength=520).grid(sticky="w", columnspan=2)

        def add() -> None:
            link = url.get().strip()
            if not link.lower().startswith(("http://", "https://", "webcal://")):
                err.set("網址要以 https:// 或 webcal:// 開頭")
                return
            win.destroy()
            self.meet_status.set("正在讀取行事曆…")
            self._try_add(new_source("ics", url=link))

        ttk.Button(win, text="加入", command=add).grid(row=3, column=0, padx=12, pady=12, sticky="w")
        ttk.Button(win, text="取消", command=win.destroy).grid(row=3, column=1, padx=12, pady=12, sticky="e")
        entry.focus_set()
        win.bind("<Return>", lambda e: add())
        win.bind("<Escape>", lambda e: win.destroy())
        win.grab_set()

    def _remove_source(self, source_id: str) -> None:
        self.local_status.pop(source_id, None)
        self.local_counts.pop(source_id, None)
        self._set_sources([s for s in self.s.local_sources if s["id"] != source_id])
        self._meet_sig = None

    @staticmethod
    def _mail_line(m: dict) -> tuple[str, str]:
        """(who the transcription is mailed to, a warning about anyone left out) for a meeting row."""
        wanted, blocked, source = m.get("mail_wanted") or [], m.get("mail_blocked") or [], m.get("mail_source", "none")
        name = re.sub(r"\s*\(\d+\)\s*$", "", m.get("organizer_name") or "").strip()  # "Amy Lin (52214)" -> "Amy Lin"
        organizer = f"{name} <{m['organizer_email']}>" if name and m.get("organizer_email") else m.get("organizer_email", "")
        if source == "custom":
            line = "✉ 寄給（已自訂）：" + "、".join(wanted) if wanted else "✉ 不寄信（已自訂）"
        elif source == "organizer":
            line = f"✉ 寄給召集人：{organizer}"
        elif source == "default":
            line = "✉ 召集人不明，寄給預設收件者：" + "、".join(wanted)
        else:
            line = "✉ 找不到召集人的 email，不寄信"
        warn = ("⚠ 不在允許的網域，不會寄出：" + "、".join(blocked)) if blocked else ""
        return line, warn

    def _edit_mail(self, meeting: dict) -> None:
        """A small window to change who is mailed this meeting's transcription."""
        cfg = self.poll_cfg
        if cfg is None:
            return
        win = tk.Toplevel(self.root)
        win.title("修改收件者")
        win.transient(self.root)
        win.resizable(False, False)
        ttk.Label(win, text=meeting["title"], font=(ui_font(), 10, "bold"), wraplength=520, padding=(12, 12, 12, 2)).grid(sticky="w", columnspan=4)
        ttk.Label(win, text="轉錄完成後，摘要會寄給下面的人。多個 email 用逗號、分號或空白分開。\n"
                            "預設是召集人；你也可以改成別人，或再加上其他與會者。",
                  foreground="#6b7280", padding=(12, 0, 12, 6), justify="left").grid(sticky="w", columnspan=4)
        text = tk.StringVar(value=", ".join(meeting.get("mail_wanted") or []))
        entry = ttk.Entry(win, textvariable=text, width=64)
        entry.grid(sticky="ew", padx=12, columnspan=4)
        err = tk.StringVar()
        ttk.Label(win, textvariable=err, foreground="#b91c1c", padding=(12, 4, 12, 0), wraplength=520).grid(sticky="w", columnspan=4)

        def send(value: str | None) -> None:
            if value:
                try:
                    parse_addresses(value)
                except ValueError as e:
                    err.set(str(e))
                    return
            win.destroy()

            def work() -> None:
                try:
                    result = set_mail_to(cfg[0], cfg[1], meeting["key"], value)
                    self.events.put(("mail_saved", result))
                except Exception as e:
                    self.events.put(("meeting_error", str(e)))
                self.events.put(("meeting_refresh", None))

            threading.Thread(target=work, name="set-mail-to", daemon=True).start()

        ttk.Button(win, text="儲存", command=lambda: send(text.get().strip())).grid(row=4, column=0, padx=(12, 4), pady=12, sticky="w")
        ttk.Button(win, text="還原成召集人", command=lambda: send(None)).grid(row=4, column=1, padx=4, pady=12, sticky="w")
        ttk.Button(win, text="不寄信", command=lambda: send("")).grid(row=4, column=2, padx=4, pady=12, sticky="w")
        ttk.Button(win, text="取消", command=win.destroy).grid(row=4, column=3, padx=(4, 12), pady=12, sticky="e")
        win.columnconfigure(3, weight=1)
        entry.focus_set()
        entry.icursor("end")
        win.bind("<Return>", lambda e: send(text.get().strip()))
        win.bind("<Escape>", lambda e: win.destroy())
        win.grab_set()

    def _set_meeting(self, meeting: dict, kind: str, var: tk.BooleanVar) -> None:
        on = var.get()
        self.meet_status.set("")
        if on and kind == "desktop" and not self.cal_var.get():
            # Ticking a meeting only means something if the program is allowed to start recordings by itself.
            self.cal_var.set(True)
            self._toggle_calendar()
            self.meet_status.set("已自動打開「依行事曆自動錄音」。這個程式要保持開著（可以縮到右下角系統匣）。")
        if self._local_mode():
            if on:
                self.s.local_selected[meeting["key"]] = datetime.now().isoformat()
            else:
                self.s.local_selected.pop(meeting["key"], None)
            self.save_settings()
            self._poll_wake.set()  # rebuild the list at once (the worker thread owns the calendar data)
            return
        cfg = self.poll_cfg
        if cfg is None:
            return

        def work() -> None:
            try:
                set_meeting(cfg[0], cfg[1], meeting["key"], kind, on)
            except Exception as e:
                self.events.put(("meeting_error", str(e)))
            self.events.put(("meeting_refresh", None))

        threading.Thread(target=work, name="set-meeting", daemon=True).start()

    @staticmethod
    def _pick(devices: list[Device], saved_name: str, default: Device | None) -> int:
        for i, d in enumerate(devices):
            if saved_name and d.name == saved_name:
                return i
        for i, d in enumerate(devices):
            if default and d.index == default.index:
                return i
        return 0

    def open_folder(self) -> None:
        path = Path(self.dir_var.get())
        path.mkdir(parents=True, exist_ok=True)
        open_folder(path)

    def _set_locked(self, locked: bool) -> None:
        for w in self.locked:
            w.configure(state="disabled" if locked else ("readonly" if isinstance(w, ttk.Combobox) else "normal"))

    # ---- recording -----------------------------------------------------------------------

    def toggle(self) -> None:
        if self.busy:
            return
        self.start() if self.rec is None else self.stop()

    def _fail(self, message: str, quiet: bool) -> None:
        """A dialog when a person pressed the button; just the status line when it started by itself."""
        if quiet:
            self.status_var.set("⚠ " + message)
        else:
            messagebox.showerror("無法開始錄音", message)

    def _loop_choice(self):
        """What to listen to: every playback device (automatic), one chosen device, or nothing."""
        i = self.loop_box.current()
        if i <= 0:
            return auto_loopbacks(self.loopbacks) or None
        return self.loopbacks[i - 1]

    def _refresh_devices(self, quiet: bool = False) -> None:
        """Look for audio devices again (a headset connected after the program started is not in the old list)."""
        if self.rec is not None or self.busy:
            return
        loop_i, mic_i = self.loop_box.current(), self.mic_box.current()
        keep_loop = self.loopbacks[loop_i - 1].name if loop_i > 0 else None
        keep_mic = self.mics[mic_i - 1].name if mic_i > 0 else None
        try:
            loops, mics, default_loop, default_mic = list_devices()
        except Exception as e:
            if not quiet:
                messagebox.showerror("偵測失敗", f"讀取音訊裝置失敗：{e}")
            return
        self.loopbacks, self.mics = loops, mics
        self.loop_box.configure(values=[AUTO_LOOP] + [d.name.removesuffix(" [Loopback]") for d in loops])
        self.loop_box.current(0 if keep_loop is None or not loops else 1 + self._pick(loops, keep_loop, default_loop))
        self.mic_box.configure(values=[NO_MIC] + [d.name for d in mics])
        if mic_i == 0 or not mics:
            self.mic_box.current(0)
        else:
            self.mic_box.current(1 + self._pick(mics, keep_mic or "", default_mic))
        if not quiet:
            self.status_var.set(f"找到 {len(loops)} 個播放裝置、{len(mics)} 個麥克風。")

    def start(self, quiet: bool = False) -> None:
        self._refresh_devices(quiet=True)  # pick up a headset that was connected after the program started
        loop = self._loop_choice()
        mic_i = self.mic_box.current()
        mic = None if mic_i <= 0 else self.mics[mic_i - 1]
        if loop is None and mic is None:
            return self._fail("找不到可以錄的音訊裝置。", quiet)
        stamp = datetime.now()
        rec = LocalRecorder(Path(self.dir_var.get()) / ".work" / f"{stamp:%Y%m%d_%H%M%S}", loop, mic)
        log.info("start recording: loopback=%s mic=%s quiet=%s", [d.name for d in rec.loopbacks], mic.name if mic else None, quiet)
        try:
            rec.start()
        except Exception as e:
            log.error("recording could not start: %s", e)
            return self._fail(f"開啟音訊裝置失敗：{e}\n\n如果是麥克風被其他程式獨占，可以選「不錄麥克風」。", quiet)
        self.rec = rec
        self.last_sound = time.monotonic()
        self._live_warned = False
        self._check_screen_access(rec, quiet)
        self.save_settings()
        self._set_locked(True)
        self.button.configure(text="■  停止錄音", bg="#dc2626", activebackground="#b91c1c")
        self.status_var.set("錄音中…（可以最小化這個視窗，但不要關掉它）")

    def _check_screen_access(self, rec: LocalRecorder, quiet: bool) -> None:
        """macOS: the system audio needs the "Screen & System Audio Recording" permission. Without it the recording would run
        and quietly miss the other side, so say so now (recording goes on: the microphone is still worth having)."""
        if not any(getattr(d, "id", None) == "sck" for d in rec.loopbacks) or permissions.screen_access() is not False:
            return
        log.warning("screen recording permission is not granted to this program")
        permissions.request_screen_access()
        text = permissions.screen_denied_text()
        if quiet:
            self.status_var.set("⚠ " + text.replace("\n", ""))
        else:
            self._permission_dialog(text, permissions.SCREEN_PANE)

    def _permission_dialog(self, text: str, pane: str | None) -> None:
        if IS_MAC and pane and messagebox.askyesno("MeetBot 需要權限", text + "\n\n要現在開啟系統設定嗎？"):
            permissions.open_settings(pane)
        elif not (IS_MAC and pane):
            messagebox.showwarning("沒有錄到聲音", text)

    def _check_live_silence(self) -> None:
        """A microphone that has made no sound at all after a while is reported while the meeting still runs."""
        rec = self.rec
        if rec is None or not rec.recording or self._live_warned or rec.elapsed < permissions.LIVE_AFTER:
            return
        found = permissions.notes(rec.heard(), final=False)
        if found:
            self._live_warned = True
            log.warning("source dead while recording: %s", rec.heard())
            self.status_var.set("錄音中…\n⚠ " + found[0])
            self._notify("⚠ " + found[0].splitlines()[0])

    def stop(self, note: str = "") -> None:
        rec = self.rec
        self.busy = True
        rec.stop()
        self.button.configure(text="處理中…", bg="#6b7280", activebackground="#6b7280", state="disabled")
        job = dict(title=self.title_var.get().strip(), split=self.split_var.get(), save_dir=Path(self.dir_var.get()),
                   auto=self.auto_var.get(), url=self.url_var.get().strip(), password=self.pw_var.get(), note=note,
                   tx_url=direct.normalize_base(self.tx_var.get()), my_email=self.mail_var.get().strip(),
                   mail_organizer=self.mail_org_var.get(),
                   organizer_email=(self.auto_meeting or {}).get("organizer_email", ""),
                   organizer_name=(self.auto_meeting or {}).get("organizer_name", ""),
                   meeting_key=(self.auto_meeting or {}).get("key", ""))
        threading.Thread(target=self._finish, args=(rec, job), name="finish-recording").start()

    def _finish(self, rec: LocalRecorder, job: dict) -> None:
        """Worker thread: mix to mp3, then upload. Talks to the window only through self.events."""
        post = lambda kind, value=None: self.events.put((kind, value))
        out = None
        try:
            safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", job["title"]).strip() or "會議"
            out = job["save_dir"] / f"{rec.started_at:%Y%m%d_%H%M}_{safe}.mp3"
            n = 2
            while out.exists():
                out = out.with_name(f"{rec.started_at:%Y%m%d_%H%M}_{safe}_{n}.mp3")
                n += 1
            lead = f"{job['note']}\n" if job.get("note") else ""
            post("status", lead + "轉成 mp3 中…")
            rec.mix(out, "mp3", job["split"])
            shutil.rmtree(rec.workdir, ignore_errors=True)
            post("saved", out)
            silent = permissions.notes(rec.heard(), final=True)
            log.info("saved %s (%.0f s); heard=%s", out, rec.elapsed, rec.heard())
            if silent:
                post("warn", silent)
            lead += f"⚠ {silent[0]}\n" if silent else ""
            if job["auto"] and job["url"]:
                post("status", lead + "上傳中…")
                upload(job["url"], job["password"], out, job["title"] or safe, rec.started_at, rec.ended_at,
                       job["organizer_email"], job["organizer_name"], job["meeting_key"])
                post("status", lead + f"完成：已儲存並上傳到伺服器。\n{out}")
            elif job["auto"] and job["tx_url"]:
                warn = ""
                try:
                    to, blocked = direct.choose_recipients(job["my_email"], job["organizer_email"], job["mail_organizer"], self.defaults)
                    if blocked:
                        warn = f"\n⚠ 不在允許的網域，不會寄給：{'、'.join(blocked)}"
                    if not to:
                        warn += "\n⚠ 沒有收件者（請填「我的 email」），轉錄完成後不會寄信。"
                except ValueError as e:
                    to, warn = [], f"\n⚠ {e}，所以轉錄完成後不會寄信。"
                direct.add_job(self.s.direct_jobs, out, job["title"] or safe, rec.started_at, rec.ended_at, job["tx_url"], to,
                               organizer_name=job["organizer_name"])
                self._direct_wake.set()
                self.events.put(("save", None))
                post("status", lead + f"完成：已儲存。正在上傳到轉錄網站，轉錄完成後會通知你。{warn}\n{out}")
            else:
                post("status", lead + f"完成：已儲存到\n{out}")
        except Exception as e:
            log.exception("could not finish the recording")
            where = f"\n錄音檔已存在：{out}" if out is not None and out.exists() else f"\n原始錄音保留在：{rec.workdir}"
            post("error", f"{e}{where}")
        finally:
            post("idle")

    # ---- calendar-driven recording -------------------------------------------------------

    def _sync_cfg(self, *_) -> None:
        url = self.url_var.get().strip()
        # The server is asked whenever there is an address (the meetings tab needs the list even when automatic
        # recording is off); whether it may start recordings by itself is decided by the checkbox elsewhere.
        cfg = (url, self.pw_var.get()) if url else None
        changed = cfg != self.poll_cfg
        self.poll_cfg = cfg
        if changed and cfg is not None:
            # Ask right away, but only once typing has paused (every keystroke would otherwise hit the server).
            if getattr(self, "_wake_after", None):
                self.root.after_cancel(self._wake_after)
            self._wake_after = self.root.after(700, self._poll_wake.set)

    def _toggle_calendar(self) -> None:
        self._sync_cfg()
        self.save_settings()
        self._poll_wake.set()  # ask the server right away

    def _toggle_startup(self) -> None:
        try:
            if self.startup_var.get():
                startup.enable("desktop")
                host = self.url_var.get().strip().lower()
                local = "127.0.0.1" in host or "localhost" in host
                if local and "server" in startup.ENTRIES and not startup.is_enabled("server") and messagebox.askyesno(
                        "網頁伺服器", "伺服器網址指向這台電腦。\n\n要連網頁伺服器（行事曆與機器人）也一起設定成登入時自動啟動嗎？\n"
                        "桌面錄音要靠它讀行事曆，沒有它就不會自動錄音。"):
                    startup.enable("server")
            else:
                startup.disable("desktop")
        except Exception as e:
            self.startup_var.set(startup.is_enabled("desktop"))
            messagebox.showerror("無法設定開機啟動", str(e))

    def _toggle_advanced(self) -> None:
        for w in self._adv_widgets:
            w.grid() if self.adv_var.get() else w.grid_remove()

    def _direct_loop(self) -> None:
        """Worker thread: upload recordings to the transcription site, follow the jobs, mail the results."""
        while True:
            try:
                for level, text in direct.step(self.s.direct_jobs):
                    self.events.put(("direct", (level, text)))
                    self.events.put(("save", None))
            except Exception:  # never let the worker thread die
                pass
            busy = direct.active(self.s.direct_jobs)
            self._direct_wake.wait(10 if busy else 60)
            self._direct_wake.clear()

    def _calendar_loop(self) -> None:
        """Worker thread: ask the server for the meeting list now and then. Results go through self.events."""
        while True:
            cfg = self.poll_cfg
            if cfg:
                try:
                    self.events.put(("meetings", fetch_meetings(*cfg)))
                except Exception as e:
                    self.events.put(("poll_error", str(e)))
                else:
                    try:  # transcription results: nice to have, so trouble here is not reported
                        self.events.put(("bots", fetch_bots(*cfg)))
                    except Exception:
                        pass
            else:
                try:
                    self._local_tick()
                except Exception as e:  # never let the worker thread die
                    self.events.put(("local_status", {"": str(e)}))
            self._poll_wake.wait(self.poll_interval)
            self._poll_wake.clear()

    def _local_tick(self) -> None:
        """Own calendar: read the connected sources that are due, then publish the meeting list."""
        now = time.monotonic()
        sources = list(self.s.local_sources)
        ids = {s["id"] for s in sources}
        for gone in [k for k in self._local_events if k not in ids]:
            self._local_events.pop(gone, None)
            self._local_due.pop(gone, None)
        status, counts = {}, {}
        for s in sources:
            if s["id"] in self._local_events and self._local_due.get(s["id"], 0) > now:
                continue
            try:
                self._local_events[s["id"]] = read_source(s)
                status[s["id"]], counts[s["id"]] = None, len(self._local_events[s["id"]])
                self._local_due[s["id"]] = now + (ICS_EVERY if s["kind"] == "ics" else OUTLOOK_EVERY)
            except Exception as e:
                status[s["id"]] = str(e)
                self._local_due[s["id"]] = now + 60  # try again in a minute; the last good list stays in use
        self.events.put(("meetings", meeting_dicts(self._local_events, dict(self.s.local_selected))))
        if status or counts:
            self.events.put(("local_status", (status, counts)))

    def _cal_status(self) -> str:
        if not self.cal_var.get():
            return "關閉。打開後，這個視窗要保持開著，會議開始前才會自動錄音。"
        if self.poll_cfg is None:
            if not self.s.local_sources:
                return "請到「即將到來的會議」分頁連結你的行事曆，再勾選要錄的會議。"
            problems = [p for p in self.local_status.values() if p]
            if problems and not self.meetings:
                return f"⚠ 讀不到行事曆：{problems[0]}（會繼續重試，這段時間不會自動錄音）"
        elif self.poll_error:
            return f"⚠ 讀不到行事曆：{self.poll_error}（會繼續重試，這段時間不會自動錄音）"
        nxt = next_meeting(self.meetings, datetime.now().astimezone(), self.s.handled)
        if nxt is None:
            return "目前沒有排定的桌面錄音。請到「即將到來的會議」分頁，勾選要錄的會議的「桌面錄音」。"
        return f"下一場：{nxt['title']}（{nxt['start']:%m/%d %H:%M}）"

    def _mark_handled(self, meeting: dict) -> None:
        self.s.handled[meeting["key"]] = datetime.now().isoformat()
        self.save_settings()

    def _begin_countdown(self, meeting: dict) -> None:
        """Warn the user before recording starts by itself: nobody else in the meeting is told."""
        win = tk.Toplevel(self.root)
        win.title("即將自動錄音")
        win.attributes("-topmost", True)
        win.resizable(False, False)
        self.countdown_win = win
        remaining = [self.countdown_seconds]
        text = tk.StringVar()
        ttk.Label(win, textvariable=text, padding=16, justify="left", font=(ui_font(), 11)
                  ).grid(row=0, column=0, columnspan=2)

        def finish(go: bool) -> None:
            if self.countdown_win is not win:
                return
            self.countdown_win = None
            win.destroy()
            if go:
                self._start_auto(meeting)
            else:
                self._mark_handled(meeting)
                self.status_var.set(f"已取消「{meeting['title']}」的自動錄音")

        def tick() -> None:
            if self.countdown_win is not win:
                return
            if remaining[0] <= 0:
                return finish(True)
            text.set(f"「{meeting['title']}」{meeting['start']:%H:%M} 開始\n\n{remaining[0]} 秒後自動開始錄音（系統音源 + 麥克風）。\n"
                     "對方不會看到任何錄音提示，請確認已告知與會者。")
            remaining[0] -= 1
            win.after(1000, tick)

        ttk.Button(win, text="立即開始", command=lambda: finish(True)).grid(row=1, column=0, padx=8, pady=(0, 12))
        ttk.Button(win, text="取消這場", command=lambda: finish(False)).grid(row=1, column=1, padx=8, pady=(0, 12))
        win.protocol("WM_DELETE_WINDOW", lambda: finish(False))
        if not self.in_tray:
            self.root.deiconify()  # un-minimise; in the tray the countdown dialog alone pops up
        win.lift()
        win.focus_force()
        tick()

    def _start_auto(self, meeting: dict) -> None:
        self._mark_handled(meeting)
        if self.rec is not None or self.busy:  # the user started one by hand in the meantime
            self.status_var.set(f"已經在錄音了，略過「{meeting['title']}」的自動錄音")
            return
        self.title_var.set(meeting["title"])
        self.auto_meeting = meeting
        self.mic_watch, self._mic_idle_since, self._mic_checked = MicWatch(), None, 0.0
        self.start(quiet=True)
        if self.rec is None:
            self.auto_meeting = None
        else:
            self.status_var.set(
                f"自動錄音中：{meeting['title']}\n（會議視窗關閉、會議程式不再使用麥克風 {quiet_text(self.s.end_grace_seconds)}後自動停止；"
                f"偵測不到時，改成預定結束後連續 {quiet_text(self.s.quiet_seconds)}沒有聲音就停止）")
            self._notify(f"開始錄音：{meeting['title']}")

    def _watch_mic(self) -> None:
        """Note whether the meeting program still holds the microphone (read at most every 2 seconds)."""
        mono = time.monotonic()
        if mono - self._mic_checked < 2:
            return
        self._mic_checked = mono
        users = other_programs_using_mic()
        if users is None:  # Windows could not tell: leave things as they are
            return
        if users:
            self.mic_watch.seen, self._mic_idle_since = True, None
        elif self._mic_idle_since is None:
            self._mic_idle_since = mono
        self.mic_watch.idle_for = 0.0 if self._mic_idle_since is None else mono - self._mic_idle_since

    def _auto_tick(self) -> None:
        now = datetime.now().astimezone()
        if self.rec is None and not self.busy and self.countdown_win is None and self.cal_var.get() and (self.poll_cfg or self._local_mode()):
            due = due_meeting(self.meetings, now, self.s.handled)
            if due is not None:
                self._begin_countdown(due)
        if self.auto_meeting is not None and self.rec is not None and self.rec.recording:
            if any(v > SOUND_LEVEL for v in self.rec.levels.values()):
                self.last_sound = time.monotonic()
            listed = next((m for m in self.meetings if m["key"] == self.auto_meeting["key"]), None)
            self._watch_mic()
            reason = stop_reason(self.auto_meeting, listed, now, time.monotonic() - self.last_sound, self.s.quiet_seconds,
                                 self.mic_watch, self.s.end_grace_seconds)
            if reason:
                self.stop(note=f"自動停止：{reason}")

    # ---- tray / resident ------------------------------------------------------------------

    def _tray_action(self, action: str) -> None:
        """Called from the tray's thread."""
        self.events.put(("tray", action))

    def request_show(self) -> None:
        """Another launch of the program asked this one to come forward (any thread)."""
        self.events.put(("tray", "show"))

    def _notify(self, message: str) -> None:
        if self.tray is not None and self.in_tray:
            self.tray.notify(message)
        elif self.tray is None:
            notify("MeetBot", message)  # macOS / Linux without a tray icon: a system notification

    def _announce_transcripts(self, bots: list[dict]) -> None:
        """A Windows notification (from the tray icon) when the transcription of a recording has finished."""
        recent = (datetime.now() - timedelta(days=1)).isoformat()
        changed = False
        for b in bots:
            t = b.get("transcript") or {}
            if t.get("status") not in ("done", "failed") or b["id"] in self.s.notified:
                continue
            self.s.notified[b["id"]] = datetime.now().isoformat()
            changed = True
            if (t.get("done_at") or "") < recent:  # old news (e.g. finished while this program was off for days)
                continue
            name = b.get("title") or "會議錄音"
            msg = f"轉錄完成：{name}" if t["status"] == "done" else f"轉錄失敗：{name}"
            if self.tray is not None:
                self.tray.notify(msg + ("\n可以到網頁下載逐字稿與摘要。" if t["status"] == "done" else ""))
            else:
                self.status_var.set(msg)
                notify("MeetBot", msg)
        if changed:
            self.save_settings()

    def _show_window(self) -> None:
        self.in_tray = False
        self.root.deiconify()
        self.root.state("normal")
        self.root.lift()
        self.root.focus_force()

    def _hide_to_tray(self, first_time: bool = True) -> None:
        self.in_tray = True
        self.root.withdraw()
        if first_time:
            self.tray.notify("MeetBot 還在執行，會依行事曆自動錄音。要結束請在這個圖示上按右鍵。")

    def _tray_status(self) -> str:
        if self.rec is not None:
            what = self.auto_meeting["title"] if self.auto_meeting else (self.title_var.get().strip() or "會議")
            return f"錄音中：{what}"
        return "MeetBot：" + self._cal_status().split("。")[0]

    # ---- window updates ------------------------------------------------------------------

    def _poll(self) -> None:
        while True:
            try:
                kind, value = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "status":
                self.status_var.set(value)
            elif kind == "error":
                self.status_var.set("⚠ " + value)
                self._notify("⚠ " + value.splitlines()[0])
            elif kind == "warn":
                self._permission_dialog(*value)
            elif kind == "bots":
                self._announce_transcripts(value)
            elif kind == "direct":
                level, text = value
                prefix = "⚠ " if level == "bad" else ""
                if level in ("good", "bad"):
                    self._notify(prefix + text)
                if self.rec is None and not self.busy:  # do not overwrite what a running recording shows
                    self.status_var.set(prefix + text)
            elif kind == "save":
                self.save_settings()
            elif kind == "meeting_error":
                self.meet_status.set("⚠ " + value)
                self._meet_sig = None  # draw the server's real state again, undoing the tick that was just clicked
            elif kind == "local_status":
                status, counts = value if isinstance(value, tuple) else ({}, {})
                for sid, problem in status.items():
                    self.local_status[sid] = problem
                self.local_counts.update(counts)
            elif kind == "local_added":
                source, count = value
                self.local_status[source["id"]], self.local_counts[source["id"]] = None, count
                self._set_sources(self.s.local_sources + [source])
                self.meet_status.set(f"已連結「{source['name']}」，讀到 {count} 場會議。")
            elif kind == "meeting_refresh":
                self._poll_wake.set()
            elif kind == "mail_saved":
                self.meet_status.set("")
                if value.get("mail_blocked"):
                    messagebox.showwarning("部分收件者不會收到信", "這些地址不在允許寄送的網域，所以不會寄出：\n\n" + "\n".join(value["mail_blocked"]))
            elif kind == "tray":
                self._show_window() if value == "show" else self.quit_app(from_tray=True)
            elif kind == "meetings":
                self.meetings, self.poll_error = parse_meetings(value), None
            elif kind == "poll_error":
                self.poll_error = value
            elif kind == "idle":
                self.rec = None
                self.auto_meeting = None
                self.busy = False
                self._set_locked(False)
                self.button.configure(text="●  開始錄音", bg="#2563eb", activebackground="#1d4ed8", state="normal")
                for bar in self.meters.values():
                    bar["value"] = 0
                if self.exit_after:
                    if self.tray is not None:
                        self.tray.stop()
                    self.root.destroy()
                    return
        self._check_live_silence()
        if self.rec is not None and self.rec.recording:
            self.time_label.configure(text=clock(self.rec.elapsed))
            levels = self.rec.levels
            for key, bar in self.meters.items():
                bar["value"] = min(1.0, levels.get(key, 0.0) ** 0.5) * 100  # square root: quiet voices still show
        self._auto_tick()
        self._render_meetings()
        self.cal_status_var.set(self._cal_status())
        if self.tray is not None:
            self.tray.update(self._tray_status(), self.rec is not None)
        self.root.after(100, self._poll)

    def save_settings(self) -> None:
        loop_i, mic_i = self.loop_box.current(), self.mic_box.current()
        self.s = Settings(
            save_dir=self.dir_var.get(), server_url=self.url_var.get().strip(), password=self.pw_var.get(),
            auto_upload=self.auto_var.get(), split_channels=self.split_var.get(),
            transcribe_url=self.tx_var.get().strip(), my_email=self.mail_var.get().strip(),
            mail_organizer=self.mail_org_var.get(), direct_jobs=self.s.direct_jobs,
            loopback_auto=loop_i <= 0,
            loopback_name=self.loopbacks[loop_i - 1].name if loop_i > 0 and self.loopbacks else self.s.loopback_name,
            mic_name=NO_MIC if mic_i <= 0 else self.mics[mic_i - 1].name,
            auto_calendar=self.cal_var.get(), quiet_seconds=self.s.quiet_seconds, end_grace_seconds=self.s.end_grace_seconds,
            handled={k: v for k, v in self.s.handled.items() if v > (datetime.now() - timedelta(days=3)).isoformat()},
            notified={k: v for k, v in self.s.notified.items() if v > (datetime.now() - timedelta(days=3)).isoformat()},
            local_sources=list(self.s.local_sources),
            local_selected={k: v for k, v in self.s.local_selected.items() if v > (datetime.now() - timedelta(days=30)).isoformat()},
        )
        try:
            self.s.save(self.settings_path)
        except OSError:
            pass

    def on_close(self) -> None:
        """The window's X: with a tray icon the program keeps running there (recording or not)."""
        if self.tray is not None:
            self.save_settings()
            self._hide_to_tray()
        elif self.cal_var.get() and self.rec is None:
            # No tray icon here (macOS, some Linux desktops): keep running minimised so the calendar recording still
            # happens. The program is ended with Cmd+Q / Ctrl+Q.
            self.save_settings()
            self.root.iconify()
            if not getattr(self, "_told_minimise", False):
                self._told_minimise = True
                messagebox.showinfo("MeetBot 仍在執行", "視窗已縮小，程式會繼續依行事曆自動錄音。\n要結束請按 " + ("Cmd+Q。" if IS_MAC else "Ctrl+Q。"))
        else:
            self.quit_app()

    def quit_app(self, from_tray: bool = False) -> None:
        if from_tray and self.rec is not None:
            self._show_window()  # the question needs a window to sit on
        if self.rec is None:
            self.save_settings()
            if self.tray is not None:
                self.tray.stop()
            self.root.destroy()
        elif messagebox.askyesno("正在錄音", "要停止錄音、儲存之後再離開嗎？\n\n選「否」會繼續錄音。"):
            self.exit_after = True
            self.save_settings()
            if not self.busy:
                self.stop()


def main(background: bool = False) -> None:
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # crisp text on high-DPI screens
    except Exception:
        pass
    holder: dict = {}
    if not claim(lambda: holder["app"].request_show() if "app" in holder else None):
        return  # already running: that one was asked to show its window
    root = tk.Tk()
    try:
        holder["app"] = App(root, use_tray=True, background=background)
    except Exception as e:
        messagebox.showerror("無法啟動", f"讀取音訊裝置失敗：{e}")
        return
    root.mainloop()
