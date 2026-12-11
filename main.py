"""Modern CustomTkinter desktop application for daily life planning."""

from __future__ import annotations

import asyncio
import calendar as month_calendar
import ctypes
import logging
import math
import os
import sys
import threading
import time
import tkinter as tk
import traceback
import webbrowser
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from tkinter import TclError, filedialog
from typing import Any, Callable, Protocol

import customtkinter as ctk
import pystray
import requests
from PIL import Image, ImageDraw
from tkcalendar import Calendar, DateEntry

import ai_planner
import ash_assistant
from app_paths import resource_path
import database
from ui_components import (
    CATEGORY_COLORS,
    WEEKDAY_COLORS,
    Sidebar,
    create_badge,
    create_card,
    create_page_header,
    create_priority_badge,
)
from scheduler_voice import VoiceNotifier
from time_utils import format_time_12h
from version import APP_NAME, APP_VERSION, GITHUB_REPO

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


APP_TITLE = APP_NAME
SINGLE_INSTANCE_MUTEX_NAME = "StudyFlow_SingleInstance_Mutex_v1"
ERROR_ALREADY_EXISTS = 183
_SINGLE_INSTANCE_MUTEX: object | None = None
PAGE_NAMES = (
    "Weekly Routine",
    "Dashboard",
    "Add/Edit Schedule",
    "All Tasks",
    "AI Smart Planner",
    "Daily History",
    "Settings",
)
LOGGER = logging.getLogger(__name__)
CARD_SURFACE = ("#F8FAFC", "#1E293B")
SCROLL_INCREMENT = 20
MOUSEWHEEL_UNITS_PER_NOTCH = 4
VK_RCONTROL = 0xA3


def _version_tuple(value: str) -> tuple[int, int, int]:
    normalized = value.strip()
    if normalized[:1].casefold() == "v":
        normalized = normalized[1:]
    normalized = normalized.split("+", maxsplit=1)[0].split("-", maxsplit=1)[0]
    parts = normalized.split(".")
    if len(parts) != 3 or any(not part.isdecimal() for part in parts):
        raise ValueError(f"Invalid release version: {value!r}")
    return int(parts[0]), int(parts[1]), int(parts[2])


def _fetch_latest_release() -> tuple[str, str]:
    response = requests.get(
        f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
        headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=(5, 15),
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("GitHub returned an invalid release response.")
    tag_name = payload.get("tag_name")
    release_url = payload.get("html_url")
    if not isinstance(tag_name, str) or not tag_name.strip():
        raise ValueError("The latest GitHub release has no tag name.")
    expected_prefix = f"https://github.com/{GITHUB_REPO}/releases/"
    if not isinstance(release_url, str) or not release_url.startswith(
        expected_prefix
    ):
        raise ValueError("The latest GitHub release has an invalid page URL.")
    _version_tuple(tag_name)
    return tag_name, release_url


def _activate_existing_instance() -> None:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
    user32.FindWindowW.restype = ctypes.c_void_p
    user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    window = user32.FindWindowW(None, APP_TITLE)
    if window:
        user32.ShowWindow(window, 9)
        user32.SetForegroundWindow(window)


def _acquire_single_instance() -> bool:
    global _SINGLE_INSTANCE_MUTEX
    if sys.platform != "win32":
        return True
    if _SINGLE_INSTANCE_MUTEX is not None:
        return True

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_wchar_p,
    ]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    ctypes.set_last_error(0)
    mutex = kernel32.CreateMutexW(None, False, SINGLE_INSTANCE_MUTEX_NAME)
    if not mutex:
        raise ctypes.WinError(ctypes.get_last_error())
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        _activate_existing_instance()
        kernel32.CloseHandle(mutex)
        return False
    _SINGLE_INSTANCE_MUTEX = mutex
    return True


def _release_single_instance_mutex() -> None:
    global _SINGLE_INSTANCE_MUTEX
    mutex = _SINGLE_INSTANCE_MUTEX
    _SINGLE_INSTANCE_MUTEX = None
    if sys.platform != "win32" or mutex is None:
        return
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        if not kernel32.CloseHandle(mutex):
            raise ctypes.WinError(ctypes.get_last_error())
    except Exception:
        LOGGER.exception("Could not release the StudyFlow single-instance mutex.")


def _windows_autostart_available() -> bool:
    return sys.platform == "win32" and bool(getattr(sys, "frozen", False))


def _configure_windows_autostart(enabled: bool) -> None:
    if not _windows_autostart_available():
        if enabled:
            raise RuntimeError(
                "Windows startup registration is available in the installed app."
            )
        return

    import winreg

    run_key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER,
        run_key_path,
        0,
        winreg.KEY_SET_VALUE,
    ) as run_key:
        if enabled:
            command = f'"{sys.executable}" --start-minimized'
            winreg.SetValueEx(
                run_key,
                "StudyFlow",
                0,
                winreg.REG_SZ,
                command,
            )
        else:
            try:
                winreg.DeleteValue(run_key, "StudyFlow")
            except FileNotFoundError:
                pass


class _TrayIcon(Protocol):
    def run(self) -> None: ...

    def stop(self) -> None: ...


LIFE_TIME_BLOCKS = (
    ("00:00", "04:00", "Late Night\n12:00 AM – 04:00 AM"),
    ("04:00", "08:00", "Early Morning\n04:00 AM – 08:00 AM"),
    ("08:00", "12:00", "Morning\n08:00 AM – 12:00 PM"),
    ("12:00", "16:00", "Afternoon\n12:00 PM – 04:00 PM"),
    ("16:00", "20:00", "Evening\n04:00 PM – 08:00 PM"),
    ("20:00", "24:00", "Night\n08:00 PM – 12:00 AM"),
)


def _schedule_display_time(value: str) -> str:
    return format_time_12h(value, pad_hour="T" in value)


SCHEDULE_CATEGORIES = {
    "Class / Academic": "class",
    "Study / Reading": "study",
    "Work / Project": "project",
    "Assignment / Deadline": "assignment",
    "Gaming / Entertainment": "entertainment",
    "Outing / Hangout": "outing",
    "Fitness / Health": "fitness",
    "Personal / Daily Habit": "personal",
}
EVENT_TYPE_CATEGORIES = {
    event_type: category for category, event_type in SCHEDULE_CATEGORIES.items()
}
EVENT_TYPE_CATEGORIES["exam"] = "Assignment / Deadline"
CATEGORY_ALIASES = {
    "Class": "Class / Academic",
    "Study": "Study / Reading",
    "Self-Study": "Study / Reading",
    "Homework": "Work / Project",
    "Project / Work": "Work / Project",
    "Assignment": "Assignment / Deadline",
    "Exam": "Assignment / Deadline",
    "Exam / Deadline": "Assignment / Deadline",
    "Class Test (CT)": "Assignment / Deadline",
    "Personal": "Personal / Daily Habit",
}


def _canonical_category(category: str) -> str:
    return CATEGORY_ALIASES.get(category, category)


def _is_assignment_category(category: str) -> bool:
    return _canonical_category(category) == "Assignment / Deadline"


def _schedule_recurrence_badge(item: dict[str, Any]) -> str | None:
    record_type = item.get("record_type")
    if record_type == "class":
        recurrence = database.normalize_recurrence(item.get("recurrence"))
        return {
            "once": "ONE-TIME",
            "weekly": "WEEKLY",
            "daily": "DAILY",
            "custom_days": "CUSTOM DAYS",
        }[recurrence]
    if record_type == "schedule" or (
        record_type == "task"
        and (item.get("deadline") or item.get("schedule_blocks"))
    ):
        return "ONE-TIME"
    return None


SCHEDULE_RECURRENCES = (
    "One-time (Specific Date)",
    "Every Week",
    "Daily",
    "Custom Days",
)
SCHEDULE_DAY_NAMES = (
    "Saturday",
    "Sunday",
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
)


class _TimeInput:
    """A compact editable 12-hour time selector backed by 24-hour values."""

    HOURS = tuple(f"{hour:02d}" for hour in range(1, 13))
    MINUTES = tuple(f"{minute:02d}" for minute in range(0, 60, 5))

    def __init__(self, parent: ctk.CTkFrame, value: str, title: str = "") -> None:
        self.widget = ctk.CTkFrame(parent, fg_color="transparent")
        row_offset = 0
        if title:
            ctk.CTkLabel(
                self.widget,
                text=title,
                font=ctk.CTkFont(size=9, weight="bold"),
            ).grid(row=0, column=0, columnspan=3, sticky="w", padx=2)
            row_offset = 1
        controls = (
            ("HOUR", ctk.CTkOptionMenu(self.widget, values=list(self.HOURS), width=54)),
            (
                "MINUTE",
                ctk.CTkComboBox(
                    self.widget, values=list(self.MINUTES), width=64, state="normal"
                ),
            ),
            ("AM/PM", ctk.CTkOptionMenu(self.widget, values=["AM", "PM"], width=68)),
        )
        self.hour = controls[0][1]
        self.minute = controls[1][1]
        self.period = controls[2][1]
        for column, (label, control) in enumerate(controls):
            ctk.CTkLabel(
                self.widget,
                text=label,
                font=ctk.CTkFont(size=8, weight="bold"),
                text_color=("gray48", "gray62"),
            ).grid(row=row_offset, column=column, padx=2, sticky="w")
            control.grid(
                row=row_offset + 1, column=column, padx=2, pady=(1, 0), sticky="ew"
            )
        for column in range(3):
            self.widget.grid_columnconfigure(column, weight=1)
        self.set_time(value)

    def get(self) -> str:
        hour = int(self.hour.get())
        minute_text = self.minute.get().strip()
        if not minute_text.isdigit():
            raise ValueError("Minutes must be between 00 and 59.")
        minute = int(minute_text)
        if not 0 <= minute <= 59:
            raise ValueError("Minutes must be between 00 and 59.")
        hour_24 = hour % 12 + (12 if self.period.get() == "PM" else 0)
        return f"{hour_24:02d}:{minute:02d}"

    def set_time(self, value: str) -> None:
        parsed = datetime.strptime(value.strip(), "%H:%M")
        hour_24 = parsed.hour
        self.hour.set(f"{(hour_24 - 1) % 12 + 1:02d}")
        self.minute.set(f"{parsed.minute:02d}")
        self.period.set("PM" if hour_24 >= 12 else "AM")

    def configure(self, *, state: str) -> None:
        self.hour.configure(state=state)
        self.minute.configure(state=state)
        self.period.configure(state=state)

    def pack(self, **kwargs: Any) -> None:
        self.widget.pack(**kwargs)

    def grid(self, **kwargs: Any) -> None:
        self.widget.grid(**kwargs)


class AssistantOrb:
    WIDTH = 130
    HEIGHT = 130
    COLORS = ("#06B6D4", "#3B82F6", "#8B5CF6", "#EC4899")

    def __init__(
        self,
        master: ctk.CTk,
        on_stop: Callable[[], None],
    ) -> None:
        self.orb_window = ctk.CTkToplevel(master)
        self.window = self.orb_window
        self.window.title("Ash Voice Orb")
        self.window.overrideredirect(True)
        self.window.attributes("-topmost", True)
        try:
            self.window.attributes("-toolwindow", True)
        except TclError:
            LOGGER.debug("Tool-window orb styling is unavailable.")
        self.window.configure(fg_color="#010101")
        try:
            self.window.attributes("-transparentcolor", "#010101")
        except TclError:
            LOGGER.debug("Transparent-key orb windows are unavailable.")
        self.window.attributes("-alpha", 1.0)
        self._on_stop = on_stop
        self._destroyed = False
        self._state = "listening"
        self._phase = 0.0
        self._animation_after_id: str | None = None
        self._hide_after_id: str | None = None

        self.canvas = tk.Canvas(
            self.window,
            width=self.WIDTH,
            height=self.HEIGHT,
            bg="#010101",
            bd=0,
            highlightthickness=0,
        )
        self.canvas.pack()
        self.state_label = ctk.CTkLabel(
            self.window,
            text="Listening...",
            width=96,
            height=23,
            corner_radius=12,
            fg_color="#0F172A",
            text_color="#E2E8F0",
            font=ctk.CTkFont(size=10, weight="bold"),
        )
        self.state_label.pack(pady=(1, 5))
        for widget in (self.window, self.canvas, self.state_label):
            widget.bind("<Button-1>", self._stop_from_click)
        self.window.protocol("WM_DELETE_WINDOW", self._on_stop)

        screen_width = master.winfo_screenwidth()
        screen_height = master.winfo_screenheight()
        window_width = 160
        window_height = 163
        x = max(screen_width - window_width - 18, 0)
        y = max(screen_height - window_height - 45, 0)
        self.window.geometry(f"{window_width}x{window_height}+{x}+{y}")
        self.orb_window.withdraw()

    @property
    def destroyed(self) -> bool:
        return self._destroyed

    def _stop_from_click(self, _event: object) -> str:
        self._on_stop()
        return "break"

    def set_state(self, state: str) -> None:
        if self._destroyed:
            return
        self._cancel_hide()
        self._state = (
            state
            if state in {"listening", "thinking", "speaking", "error"}
            else "listening"
        )
        label = {
            "listening": "Listening...",
            "thinking": "Thinking...",
            "speaking": "Speaking...",
            "error": "Try again",
        }[self._state]
        self.state_label.configure(text=label)
        self.window.deiconify()
        self.window.attributes("-alpha", 1.0)
        if self._animation_after_id is None:
            self._animate()

    def _animate(self) -> None:
        if self._destroyed:
            return
        self._animation_after_id = None
        self._phase += 0.11
        canvas = self.canvas
        canvas.delete("orb")
        center = self.WIDTH / 2
        pulse = (math.sin(self._phase) + 1.0) / 2.0
        if self._state == "listening":
            base_radius = 33.0 + pulse * 3.0
            wave_size = 1.7
            rotation = self._phase * 9.0
        elif self._state == "speaking":
            base_radius = 32.0 + pulse * 5.0
            wave_size = 5.0 + pulse * 4.0
            rotation = self._phase * 38.0
        else:
            base_radius = 34.0
            wave_size = 2.5
            rotation = self._phase * 52.0

        for index, color in enumerate(self.COLORS):
            radius = base_radius + index * 4.0
            canvas.create_oval(
                center - radius,
                center - radius,
                center + radius,
                center + radius,
                outline=color,
                width=2 if index else 3,
                tags="orb",
            )
            canvas.create_arc(
                center - 49,
                center - 49,
                center + 49,
                center + 49,
                start=(rotation + index * 91) % 360,
                extent=48 + pulse * 12,
                style="arc",
                outline=color,
                width=4,
                tags="orb",
            )

        wave_points: list[float] = []
        for point in range(97):
            angle = (2 * math.pi * point) / 96
            radius = 24.0 + wave_size * math.sin(5 * angle - rotation / 20)
            wave_points.extend(
                (center + radius * math.cos(angle), center + radius * math.sin(angle))
            )
        canvas.create_line(
            *wave_points,
            fill=self.COLORS[1 if self._state != "error" else 3],
            width=3,
            smooth=True,
            tags="orb",
        )
        core_radius = 16.0 + pulse * (3.0 if self._state != "thinking" else 1.0)
        canvas.create_oval(
            center - core_radius,
            center - core_radius,
            center + core_radius,
            center + core_radius,
            fill="#2563EB",
            outline="#67E8F9",
            width=2,
            tags="orb",
        )
        canvas.create_oval(
            center - 8,
            center - 8,
            center + 8,
            center + 8,
            fill="#E0F2FE",
            outline="",
            tags="orb",
        )
        self._animation_after_id = self.window.after(33, self._animate)

    def schedule_hide(self, delay_ms: int = 400) -> None:
        if self._destroyed:
            return
        self._cancel_hide()
        self._hide_after_id = self.window.after(
            max(0, delay_ms),
            self._hide_when_due,
        )

    def _hide_when_due(self) -> None:
        self._hide_after_id = None
        self.hide()

    def _cancel_hide(self) -> None:
        if self._hide_after_id is not None:
            try:
                self.window.after_cancel(self._hide_after_id)
            except TclError:
                LOGGER.debug("Could not cancel the orb hide callback.")
            self._hide_after_id = None

    def hide(self) -> None:
        if self._destroyed:
            return
        self._cancel_hide()
        if self._animation_after_id is not None:
            try:
                self.window.after_cancel(self._animation_after_id)
            except TclError:
                LOGGER.debug("Could not cancel the orb animation callback.")
            self._animation_after_id = None
        self.window.withdraw()

    def destroy(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        self._cancel_hide()
        if self._animation_after_id is not None:
            try:
                self.window.after_cancel(self._animation_after_id)
            except TclError:
                LOGGER.debug("Could not cancel the orb animation callback.")
            self._animation_after_id = None
        try:
            self.window.destroy()
        except TclError:
            LOGGER.debug("Orb window was already closed.")


class StudyPlannerApp:
    def __init__(self) -> None:
        ctk.set_appearance_mode("System")
        ctk.set_default_color_theme("blue")
        self.root = ctk.CTk()
        self.root.title(APP_TITLE)
        self.root.geometry("1360x720")
        self.root.minsize(1000, 640)
        if sys.platform == "win32":
            app_icon = resource_path(Path("assets") / "studyflow.ico")
            if app_icon.is_file():
                self.root.iconbitmap(default=str(app_icon))
        self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)
        self.root.bind("<Unmap>", self._on_minimize)
        self.executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="study-planner")
        self.selected_day = date.today()
        self.active_page = "Dashboard"
        self._page_dirty = set(PAGE_NAMES)
        self._scrollable_frames: list[tuple[str, ctk.CTkScrollableFrame]] = []
        self._wheel_target: ctk.CTkScrollableFrame | None = None
        self._wheel_units = 0
        self._wheel_after_id: str | None = None
        self._closing = False
        self._voice_exit_pending = False
        self._exit_after_id: str | None = None
        self._wake_stop = threading.Event()
        self._assistant_busy = threading.Event()
        self._voice_stop = threading.Event()
        self.listener_generation = 0
        self._hotkey_stop = threading.Event()
        self._hold_to_talk_down = threading.Event()
        self._hold_to_talk_lock = threading.Lock()
        self._hold_to_talk_started_at = 0.0
        self._hold_to_talk_elapsed = 0.0
        self._hold_to_talk_capture_failed = False
        self._hotkey_thread: threading.Thread | None = None
        self._push_to_talk_thread: threading.Thread | None = None
        self._assistant_orb: AssistantOrb | None = None
        self.orb_window: ctk.CTkToplevel | None = None
        self._request_token = 0
        self._request_token_lock = threading.Lock()
        self._editing_task_id: int | None = None
        self._schedule_revision = 0
        self._schedule_lock = threading.Lock()
        self._tray_icon: _TrayIcon | None = None
        self._tray_thread: threading.Thread | None = None
        self._class_edit_id: int | None = None
        self._task_edit_id: int | None = None
        self._schedule_edit_id: int | None = None
        self._schedule_edit_task_id: int | None = None
        self._schedule_edit_day: date | None = None
        self._edit_return_page: str | None = None
        self._alarm_popup: ctk.CTkToplevel | None = None
        self._alarm_title_label: ctk.CTkLabel | None = None
        self._alarm_detail_label: ctk.CTkLabel | None = None
        self._task_checkin_popup: ctk.CTkToplevel | None = None
        self._task_checkin_status: ctk.CTkLabel | None = None
        self._task_checkin_actions: ctk.CTkFrame | None = None
        self._task_checkin_schedule_id: int | None = None
        self._task_checkin_task_id: int | None = None
        self._task_checkin_stop = threading.Event()
        self._task_checkin_thread: threading.Thread | None = None
        self._task_checkin_queue: list[tuple[int, int]] = []
        self._task_checkin_active = False
        self._task_checkin_waiting_for_action = False
        self._task_checkin_cancel_requested = False
        self._class_filter = "All"
        self._note_targets: dict[str, tuple[str, int | None]] = {}

        database.initialize_database()
        ash_assistant.initialize_audio()
        self.settings = database.get_settings()
        try:
            ash_assistant.configure_microphone_sensitivity(
                float(self.settings.get("mic_sensitivity", "1.0"))
            )
        except (TypeError, ValueError):
            LOGGER.warning("Invalid saved mic sensitivity; using 1.0×.")
            ash_assistant.configure_microphone_sensitivity(1.0)
        self.ash_voice_enabled = self.settings.get("ash_voice_enabled", "1") == "1"
        self.ash_enabled_flag = threading.Event()
        if self.ash_voice_enabled:
            self.ash_enabled_flag.set()
        ctk.set_appearance_mode(self.settings.get("appearance", "System"))
        self._build_shell()
        self._build_weekly_routine_page()
        self._build_dashboard()
        self._build_calendar_page()
        self._build_tasks_page()
        self._build_schedule_page()
        self._build_daily_history_page()
        self._build_settings_page()
        self._update_hold_to_talk_hint()
        self._assistant_orb = AssistantOrb(
            self.root,
            self._stop_assistant_voice,
        )
        self.orb_window = self._assistant_orb.window
        self.root.bind_all("<MouseWheel>", self._on_global_mousewheel)
        self.root.bind_all(
            "<Shift-MouseWheel>", self._on_global_shift_mousewheel
        )
        self.notifier = VoiceNotifier(
            on_event=self._on_reminder,
            on_alarm=self._show_alarm_popup,
            on_checkin=self._on_task_checkin,
        )
        self.notifier.start()
        self.navigate("Weekly Routine")
        self._refresh_dashboard(refresh_timeline=False)
        self.root.update_idletasks()
        if database.get_tasks(include_done=False):
            self.root.after_idle(
                lambda: self.generate_schedule(automatic=True)
            )
        self.root.after(60_000, self._refresh_clock)
        self._set_assistant_status(
            "Ash: Standby" if self.ash_voice_enabled else "Ash: Off"
        )
        self._start_hold_to_talk_key_listener()

    def _build_shell(self) -> None:
        self.page_background = self.root.cget("fg_color")
        self.root.grid_rowconfigure(0, weight=1)
        self.root.grid_columnconfigure(0, weight=0, minsize=195)
        self.root.grid_columnconfigure(1, weight=1)
        self.sidebar = Sidebar(self.root, self.navigate)
        self.sidebar.configure(width=195)
        self.sidebar.grid_propagate(False)
        self.sidebar.grid(row=0, column=0, sticky="ns")
        self.main_area = ctk.CTkFrame(self.root, corner_radius=0, fg_color="transparent")
        self.main_area.grid(row=0, column=1, sticky="nsew")
        self.main_area.grid_columnconfigure(0, weight=1)
        self.main_area.grid_rowconfigure(1, weight=1)

        self.topbar = ctk.CTkFrame(self.main_area, height=42, corner_radius=0)
        self.topbar.configure(fg_color="#141E30")
        self.topbar.grid(row=0, column=0, sticky="ew")
        self.topbar.grid_columnconfigure(0, weight=1)
        self.topbar.grid_propagate(False)
        self.page_title = ctk.CTkLabel(
            self.topbar,
            text="Weekly Routine",
            text_color="#F8FAFC",
            font=ctk.CTkFont(size=15, weight="bold"),
        )
        self.page_title.grid(row=0, column=0, padx=20, pady=6, sticky="w")
        self.clock_label = ctk.CTkLabel(
            self.topbar, text="", text_color=("#CBD5E1", "#CBD5E1")
        )
        self.clock_label.grid(row=0, column=1, padx=(8, 14))
        self.assistant_status = ctk.CTkLabel(
            self.topbar,
            text="Ash: Standby" if self.ash_voice_enabled else "Ash: Off",
            text_color=("#CBD5E1", "#CBD5E1"),
            width=132,
            height=28,
            corner_radius=8,
            fg_color=("#334155", "#334155"),
        )
        self.assistant_status.grid(row=0, column=2, padx=4)
        self.hold_to_talk_hint = ctk.CTkLabel(
            self.topbar,
            text="Hold Right Ctrl",
            width=112,
            height=25,
            corner_radius=12,
            fg_color=("#E2E8F0", "#334155"),
            text_color=("#475569", "#CBD5E1"),
            font=ctk.CTkFont(size=10),
        )
        self.hold_to_talk_hint.grid(row=0, column=3, padx=4)
        self.ash_voice_button = ctk.CTkButton(
            self.topbar,
            text="Ash: Enabled" if self.ash_voice_enabled else "Ash: Disabled",
            width=118,
            height=30,
            fg_color=("#059669", "#047857") if self.ash_voice_enabled else ("#475569", "#475569"),
            hover_color=("#047857", "#065f46") if self.ash_voice_enabled else ("#334155", "#334155"),
            command=self._toggle_ash_voice,
        )
        self.ash_voice_button.grid(row=0, column=4, padx=4, pady=5)
        self.theme_menu = ctk.CTkOptionMenu(
            self.topbar,
            values=["System", "Dark", "Light"],
            width=88,
            command=self._set_theme,
        )
        self.theme_menu.set(self.settings.get("appearance", "System"))
        self.theme_menu.grid(row=0, column=5, padx=(4, 16), pady=5)

        self.page_host = ctk.CTkFrame(self.main_area, fg_color="transparent")
        self.page_host.grid(row=1, column=0, sticky="nsew", padx=18, pady=(8, 10))
        self.page_host.grid_rowconfigure(0, weight=1)
        self.page_host.grid_columnconfigure(0, weight=1)
        self.pages: dict[str, ctk.CTkFrame] = {}
        self.clock_label.configure(text=datetime.now().strftime("%A, %B %d"))

    def _new_page(self, name: str) -> ctk.CTkFrame:
        page = ctk.CTkFrame(self.page_host, fg_color="transparent")
        page.grid(row=0, column=0, sticky="nsew")
        self.pages[name] = page
        return page

    def navigate(self, name: str) -> None:
        if not hasattr(self, "pages"):
            return
        if name not in self.pages:
            return
        self.pages[name].tkraise()
        self.sidebar.set_active(name)
        self.active_page = name
        self.page_title.configure(text=name)
        if name in self._page_dirty:
            self._refresh_page(name)

    def _refresh_page(self, name: str) -> None:
        if name == "Weekly Routine":
            self._refresh_weekly_routine()
        elif name == "Dashboard":
            self._refresh_dashboard()
        elif name == "Add/Edit Schedule":
            self._refresh_calendar()
            self._refresh_note_targets()
            self._refresh_notes()
        elif name == "All Tasks":
            self._refresh_classes()
        elif name == "AI Smart Planner":
            self._refresh_schedule()
        elif name == "Daily History":
            self._refresh_daily_history()
        self._page_dirty.discard(name)
        self.root.update_idletasks()

    def _mark_pages_dirty(self, *names: str) -> None:
        self._page_dirty.update(names or PAGE_NAMES)

    def _register_scrollable_frame(
        self, page_name: str, scrollable: ctk.CTkScrollableFrame
    ) -> None:
        scrollable._parent_canvas.configure(yscrollincrement=SCROLL_INCREMENT)
        self._scrollable_frames.append((page_name, scrollable))

    def _on_global_mousewheel(self, event: Any) -> str | None:
        if self._closing:
            return None
        if int(getattr(event, "state", 0)) & 0x0001:
            return None
        pointer_x = int(event.x_root)
        pointer_y = int(event.y_root)
        target = None
        for page_name, scrollable in self._scrollable_frames:
            if page_name != self.active_page:
                continue
            try:
                if not scrollable.winfo_viewable():
                    continue
                left = scrollable.winfo_rootx()
                top = scrollable.winfo_rooty()
                right = left + scrollable.winfo_width()
                bottom = top + scrollable.winfo_height()
            except TclError:
                continue
            if left <= pointer_x < right and top <= pointer_y < bottom:
                target = scrollable
                break
        units = int(-1 * (event.delta / 120)) * MOUSEWHEEL_UNITS_PER_NOTCH
        if target is not None and units:
            try:
                first, last = target._parent_canvas.yview()
            except TclError:
                first, last = 0.0, 1.0
            can_scroll_target = not (
                (units < 0 and first <= 0.001)
                or (units > 0 and last >= 0.999)
            )
        else:
            can_scroll_target = False
        if target is not None and units and can_scroll_target:
            if self._wheel_target is target:
                self._wheel_units += units
            else:
                self._wheel_target = target
                self._wheel_units = units
            if self._wheel_after_id is None:
                self._wheel_after_id = self.root.after_idle(
                    self._apply_pending_mousewheel
                )
            return "break"
        if units and self._weekly_canvas_contains_pointer(pointer_x, pointer_y):
            try:
                self.weekly_canvas.yview_scroll(units, "units")
            except TclError:
                LOGGER.debug("Weekly routine canvas closed before scrolling.")
            return "break"
        return None

    def _weekly_canvas_contains_pointer(
        self, pointer_x: int, pointer_y: int
    ) -> bool:
        if self.active_page != "Weekly Routine" or not hasattr(
            self, "weekly_canvas"
        ):
            return False
        try:
            left = self.weekly_canvas.winfo_rootx()
            top = self.weekly_canvas.winfo_rooty()
            right = left + self.weekly_canvas.winfo_width()
            bottom = top + self.weekly_canvas.winfo_height()
            return left <= pointer_x < right and top <= pointer_y < bottom
        except TclError:
            return False

    def _on_global_shift_mousewheel(self, event: Any) -> str | None:
        if self._closing:
            return None
        pointer_x = int(event.x_root)
        pointer_y = int(event.y_root)
        units = int(-1 * (event.delta / 120)) * MOUSEWHEEL_UNITS_PER_NOTCH
        if not units or not self._weekly_canvas_contains_pointer(
            pointer_x, pointer_y
        ):
            return None
        try:
            self.weekly_canvas.xview_scroll(units, "units")
        except TclError:
            LOGGER.debug("Weekly routine canvas closed before horizontal scrolling.")
        return "break"

    def _update_weekly_scrollregion(self, _event: Any = None) -> None:
        if not hasattr(self, "weekly_canvas"):
            return
        try:
            self.weekly_canvas.configure(
                scrollregion=self.weekly_canvas.bbox("all")
            )
        except TclError:
            LOGGER.debug("Weekly routine canvas closed before updating its scroll region.")

    def _apply_pending_mousewheel(self) -> None:
        target = self._wheel_target
        units = self._wheel_units
        self._wheel_target = None
        self._wheel_units = 0
        self._wheel_after_id = None
        if self._closing or target is None or not units:
            return
        if not any(
            page_name == self.active_page and scrollable is target
            for page_name, scrollable in self._scrollable_frames
        ):
            return
        try:
            if target.winfo_viewable():
                target._parent_canvas.yview_scroll(units, "units")
        except TclError:
            LOGGER.debug("Scrollable frame closed before wheel update.", exc_info=True)

    def _build_weekly_routine_page(self) -> None:
        page = self._new_page("Weekly Routine")
        page.grid_columnconfigure(0, weight=1)
        page.grid_columnconfigure(1, weight=0)
        page.grid_rowconfigure(1, weight=1)
        controls = create_card(page, height=48)
        controls.grid(row=0, column=0, sticky="ew", pady=(0, 7))
        controls.grid_propagate(False)
        ctk.CTkLabel(
            controls,
            text="Weekly routine",
            font=ctk.CTkFont(size=18, weight="bold"),
        ).pack(side="left", padx=(12, 16), pady=5)
        ctk.CTkLabel(controls, text="Week of").pack(side="left", padx=(0, 6), pady=5)
        self.routine_week_date = DateEntry(controls, date_pattern="yyyy-mm-dd", width=12)
        self.routine_week_date.set_date(date.today())
        self.routine_week_date.pack(side="left", padx=3, pady=4)
        self.routine_week_date.bind(
            "<<DateEntrySelected>>", lambda _event: self._refresh_weekly_routine()
        )
        ctk.CTkLabel(
            controls,
            text="✓ Completed   ✗ Incomplete",
            text_color=("gray45", "gray65"),
            font=ctk.CTkFont(size=10),
        ).pack(side="left", padx=12, pady=5)
        ctk.CTkButton(
            controls,
            text="+ Add schedule block",
            command=lambda: self._edit_class(None),
            height=30,
        ).pack(side="right", padx=10, pady=5)
        ctk.CTkLabel(
            controls,
            text="Saturday – Friday",
            text_color=("gray45", "gray65"),
            font=ctk.CTkFont(size=10),
        ).pack(side="right", padx=10, pady=5)
        self.weekly_canvas = tk.Canvas(
            page,
            background=self.root._apply_appearance_mode(self.page_background),
            borderwidth=0,
            highlightthickness=0,
            xscrollincrement=SCROLL_INCREMENT,
            yscrollincrement=SCROLL_INCREMENT,
        )
        self.weekly_vertical_scrollbar = ctk.CTkScrollbar(
            page,
            orientation="vertical",
            command=self.weekly_canvas.yview,
        )
        self.weekly_horizontal_scrollbar = ctk.CTkScrollbar(
            page,
            orientation="horizontal",
            command=self.weekly_canvas.xview,
        )
        self.weekly_canvas.configure(
            yscrollcommand=self.weekly_vertical_scrollbar.set,
            xscrollcommand=self.weekly_horizontal_scrollbar.set,
        )
        self.weekly_canvas.grid(row=1, column=0, sticky="nsew")
        self.weekly_vertical_scrollbar.grid(row=1, column=1, sticky="ns")
        self.weekly_horizontal_scrollbar.grid(row=2, column=0, sticky="ew")
        self.weekly_grid = ctk.CTkFrame(
            self.weekly_canvas,
            fg_color="transparent",
            corner_radius=0,
        )
        self._weekly_grid_window = self.weekly_canvas.create_window(
            (0, 0), window=self.weekly_grid, anchor="nw"
        )
        self.weekly_grid.bind("<Configure>", self._update_weekly_scrollregion)
        self.weekly_canvas.bind(
            "<Configure>", self._on_weekly_grid_configure
        )
        self._weekly_grid_width = 0
        self._weekly_resize_after: str | None = None

    def _on_weekly_grid_configure(self, event: Any) -> None:
        width = int(event.width)
        if self._closing or abs(width - self._weekly_grid_width) < 32:
            return
        self._weekly_grid_width = width
        if self.active_page != "Weekly Routine":
            self._page_dirty.add("Weekly Routine")
            return
        if self._weekly_resize_after is not None:
            self.root.after_cancel(self._weekly_resize_after)
        self._weekly_resize_after = self.root.after_idle(
            self._refresh_weekly_after_resize
        )

    def _refresh_weekly_after_resize(self) -> None:
        self._weekly_resize_after = None
        self._refresh_weekly_routine()

    def _build_dashboard(self) -> None:
        page = self._new_page("Dashboard")
        for column in range(3):
            page.grid_columnconfigure(column, weight=1, uniform="kpi")
        page.grid_rowconfigure(3, weight=1)
        create_page_header(
            page,
            "Good to see you",
            "Your routine and tasks, at a glance.",
        ).grid(row=0, column=0, columnspan=3, sticky="ew", pady=(1, 17))

        self.kpi_pending = self._create_kpi(page, "PENDING TASKS", "0", "Tasks to keep moving", 1, 0)
        self.kpi_upcoming = self._create_kpi(page, "UPCOMING DEADLINES", "0", "Due in the next 14 days", 1, 1)
        self.kpi_goal = create_card(page)
        self.kpi_goal.grid(row=1, column=2, sticky="nsew", padx=(6, 0), pady=(0, 13))
        ctk.CTkLabel(
            self.kpi_goal,
            text="TODAY'S STUDY GOAL",
            text_color=("gray48", "gray62"),
            font=ctk.CTkFont(size=10, weight="bold"),
        ).pack(anchor="w", padx=17, pady=(14, 2))
        self.goal_text = ctk.CTkLabel(
            self.kpi_goal, text="0 / 120 min", font=ctk.CTkFont(size=20, weight="bold")
        )
        self.goal_text.pack(anchor="w", padx=17, pady=(0, 7))
        self.goal_bar = ctk.CTkProgressBar(self.kpi_goal, height=7, progress_color="#5794df")
        self.goal_bar.pack(fill="x", padx=17, pady=(0, 15))

        self.focus_card = create_card(page)
        self.focus_card.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(0, 13))
        self.focus_card.configure(fg_color=("#f3f7ff", "#172638"), border_color=("#d7e5f7", "#2b4664"))
        ctk.CTkLabel(
            self.focus_card,
            text="✦   WHAT SHOULD I DO TODAY",
            text_color=("#3f70a8", "#91bdf0"),
            font=ctk.CTkFont(size=10, weight="bold"),
        ).pack(anchor="w", padx=19, pady=(15, 5))
        self.focus_title = ctk.CTkLabel(
            self.focus_card,
            text="Add a task to get your next best action.",
            font=ctk.CTkFont(size=19, weight="bold"),
            anchor="w",
        )
        self.focus_title.pack(anchor="w", padx=19, pady=(0, 3))
        self.focus_subtitle = ctk.CTkLabel(
            self.focus_card, text="", text_color=("gray45", "gray65"), anchor="w"
        )
        self.focus_subtitle.pack(anchor="w", padx=19, pady=(0, 14))

        timeline = create_card(page)
        timeline.grid(row=3, column=0, columnspan=3, sticky="nsew")
        timeline.grid_rowconfigure(1, weight=1)
        timeline.grid_columnconfigure(0, weight=1)
        header = ctk.CTkFrame(timeline, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=17, pady=(14, 5))
        ctk.CTkLabel(
            header, text="Today's timeline", font=ctk.CTkFont(size=16, weight="bold")
        ).pack(side="left")
        ctk.CTkButton(
            header,
            text="Open calendar",
            height=28,
            width=95,
            fg_color="transparent",
            border_width=1,
            text_color=("gray25", "gray80"),
            command=lambda: self.navigate("Weekly Routine"),
        ).pack(side="right")
        self.dashboard_timeline = ctk.CTkScrollableFrame(
            timeline, fg_color=CARD_SURFACE, height=250
        )
        self.dashboard_timeline.grid(row=1, column=0, sticky="nsew", padx=12, pady=(0, 10))
        self.dashboard_timeline.grid_columnconfigure(0, weight=1)
        self._register_scrollable_frame("Dashboard", self.dashboard_timeline)

    @staticmethod
    def _create_kpi(
        parent: ctk.CTkFrame, label: str, value: str, hint: str, row: int, column: int
    ) -> ctk.CTkLabel:
        card = create_card(parent)
        card.grid(row=row, column=column, sticky="nsew", padx=(0, 6), pady=(0, 13))
        ctk.CTkLabel(
            card, text=label, text_color=("gray48", "gray62"),
            font=ctk.CTkFont(size=10, weight="bold"),
        ).pack(anchor="w", padx=17, pady=(14, 1))
        count = ctk.CTkLabel(card, text=value, font=ctk.CTkFont(size=26, weight="bold"))
        count.pack(anchor="w", padx=17)
        ctk.CTkLabel(
            card, text=hint, text_color=("gray48", "gray62"),
            font=ctk.CTkFont(size=11),
        ).pack(anchor="w", padx=17, pady=(0, 13))
        return count

    def _build_calendar_page(self) -> None:
        page = self._new_page("Add/Edit Schedule")
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(0, weight=1)
        self.schedule_page_scroll = ctk.CTkScrollableFrame(
            page,
            fg_color=self.page_background,
            scrollbar_button_color=("#94a3b8", "#64748b"),
            scrollbar_button_hover_color=("#64748b", "#94a3b8"),
        )
        self.schedule_page_scroll.grid(row=0, column=0, sticky="nsew")
        self.schedule_page_scroll.grid_columnconfigure(0, weight=4)
        self.schedule_page_scroll.grid_columnconfigure(1, weight=5)
        self.schedule_page_scroll.grid_rowconfigure(1, weight=1)
        create_page_header(
            self.schedule_page_scroll,
            "Universal task & schedule manager",
            "Plan classes, study sessions, projects, deadlines, and personal tasks.",
        ).grid(row=0, column=0, columnspan=2, sticky="ew", pady=(1, 15))

        calendar_card = create_card(self.schedule_page_scroll)
        calendar_card.grid(row=1, column=0, sticky="nsew", padx=(0, 8))
        ctk.CTkLabel(
            calendar_card, text="Academic calendar", font=ctk.CTkFont(size=15, weight="bold")
        ).pack(anchor="w", padx=16, pady=(14, 5))
        self.calendar = Calendar(
            calendar_card,
            selectmode="day",
            date_pattern="yyyy-mm-dd",
            firstweekday="monday",
            showweeknumbers=False,
            background="#ffffff",
            foreground="#24364b",
            headersbackground="#eef3f8",
            headersforeground="#52657b",
            selectbackground="#3379c6",
            normalbackground="#ffffff",
            weekendbackground="#f7f9fc",
            bordercolor="#e2e8ef",
        )
        self.calendar.pack(fill="x", padx=11, pady=(0, 12))
        self._style_calendar()
        self.calendar.bind("<<CalendarSelected>>", self._calendar_selected)
        self.calendar.bind("<<CalendarMonthChanged>>", lambda _event: self._refresh_calendar())
        self.day_events_card = create_card(calendar_card)
        self.day_events_card.pack(fill="both", expand=True, padx=11, pady=(0, 30))
        self.day_events_header = ctk.CTkLabel(
            self.day_events_card, text="", font=ctk.CTkFont(size=14, weight="bold")
        )
        self.day_events_header.pack(anchor="w", padx=13, pady=(11, 3))
        self.day_events_list = ctk.CTkFrame(
            self.day_events_card, fg_color=CARD_SURFACE
        )
        self.day_events_list.pack(fill="both", expand=True, padx=5, pady=(0, 7))

        routine_column = ctk.CTkFrame(self.schedule_page_scroll, fg_color="transparent")
        routine_column.grid(row=1, column=1, sticky="nsew", padx=(8, 0))
        routine_column.grid_columnconfigure(0, weight=1)
        routine_column.grid_rowconfigure(2, weight=1)
        class_card = create_card(routine_column)
        class_card.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        self._build_class_form(class_card)
        notes_card = create_card(routine_column)
        notes_card.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        self._build_note_form(notes_card)
        self.notes_list_card = create_card(routine_column)
        self.notes_list_card.grid(row=2, column=0, sticky="nsew", pady=(0, 30))
        ctk.CTkLabel(
            self.notes_list_card,
            text="Notes & sub-tasks",
            font=ctk.CTkFont(size=14, weight="bold"),
        ).pack(anchor="w", padx=13, pady=(10, 2))
        self.notes_list = ctk.CTkFrame(
            self.notes_list_card, fg_color=("#F8FAFC", "#1E293B")
        )
        self.notes_list.pack(fill="both", expand=True, padx=5, pady=(0, 6))
        self._register_scrollable_frame(
            "Add/Edit Schedule", self.schedule_page_scroll
        )

    def _build_class_form(self, parent: ctk.CTkFrame) -> None:
        ctk.CTkLabel(
            parent,
            text="Add / edit scheduled item",
            font=ctk.CTkFont(size=14, weight="bold"),
        ).grid(row=0, column=0, columnspan=6, padx=12, pady=(9, 2), sticky="w")
        self.class_course = ctk.CTkEntry(
            parent,
            placeholder_text="e.g., Study session / Finish report / Client meeting",
        )
        self.class_course.grid(
            row=1, column=0, columnspan=6, padx=10, pady=4, sticky="ew"
        )
        for column, label in ((0, "CATEGORY"), (1, "PRIORITY"), (2, "RECURRENCE")):
            ctk.CTkLabel(
                parent,
                text=label,
                text_color=("gray48", "gray62"),
                font=ctk.CTkFont(size=9, weight="bold"),
            ).grid(row=2, column=column, padx=6, pady=(2, 0), sticky="w")
        self.class_category = ctk.CTkOptionMenu(
            parent,
            values=list(SCHEDULE_CATEGORIES),
            width=145,
            command=self._update_schedule_context,
        )
        self.class_category.set("Class / Academic")
        self.class_category.grid(row=3, column=0, padx=4, pady=3, sticky="w")
        self.class_priority = ctk.CTkOptionMenu(
            parent, values=list(database.PRIORITIES), width=106
        )
        self.class_priority.set("Medium")
        self.class_priority.grid(row=3, column=1, padx=4, pady=3, sticky="w")
        self.class_category_badge = ctk.CTkLabel(
            parent,
            text="CLASS",
            corner_radius=7,
            font=ctk.CTkFont(size=9, weight="bold"),
            padx=7,
            pady=3,
        )
        self.class_category_badge.grid(row=3, column=4, padx=4, pady=3, sticky="w")
        self.class_recurrence = ctk.CTkOptionMenu(
            parent,
            values=list(SCHEDULE_RECURRENCES),
            width=172,
            command=self._toggle_schedule_date,
        )
        self.class_recurrence.set("Every Week")
        self.class_recurrence.grid(
            row=3, column=2, columnspan=2, padx=4, pady=3, sticky="w"
        )
        self.class_context = ctk.CTkEntry(
            parent, placeholder_text="Instructor, room, or other details (optional)"
        )
        self.class_context.grid(
            row=4, column=0, columnspan=6, padx=10, pady=4, sticky="ew"
        )
        recurrence_controls = ctk.CTkFrame(parent, fg_color="transparent")
        recurrence_controls.grid(
            row=5, column=0, columnspan=6, padx=7, pady=3, sticky="ew"
        )
        self.class_day = ctk.CTkOptionMenu(
            recurrence_controls, values=list(SCHEDULE_DAY_NAMES), width=122
        )
        self.class_day.set(SCHEDULE_DAY_NAMES[date.today().weekday() - 5]
                           if date.today().weekday() >= 5
                           else SCHEDULE_DAY_NAMES[date.today().weekday() + 2])
        self.class_day.pack(side="left", padx=3)
        self.class_specific_date = DateEntry(
            recurrence_controls, date_pattern="yyyy-mm-dd", width=12, state="disabled"
        )
        self.class_specific_date.set_date(
            self.calendar.selection_get() or date.today()
        )
        self.class_specific_date.pack(side="left", padx=3)
        self.class_submission_label = ctk.CTkLabel(
            recurrence_controls,
            text="Submission Date",
            font=ctk.CTkFont(size=11, weight="bold"),
        )
        self.class_no_deadline = ctk.BooleanVar(value=False)
        self.class_no_deadline_checkbox = ctk.CTkCheckBox(
            recurrence_controls,
            text="No deadline",
            variable=self.class_no_deadline,
            command=self._toggle_task_deadline,
            width=100,
            checkbox_width=16,
            checkbox_height=16,
            font=ctk.CTkFont(size=10),
        )
        self.custom_days_frame = ctk.CTkFrame(
            recurrence_controls, fg_color="transparent"
        )
        self.class_custom_day_vars: dict[str, ctk.BooleanVar] = {}
        for day_name in SCHEDULE_DAY_NAMES:
            variable = ctk.BooleanVar(value=False)
            self.class_custom_day_vars[day_name] = variable
            ctk.CTkCheckBox(
                self.custom_days_frame,
                text=day_name[:3],
                variable=variable,
                width=43,
                checkbox_width=16,
                checkbox_height=16,
                font=ctk.CTkFont(size=10),
            ).pack(side="left", padx=1)

        self.class_time_row = ctk.CTkFrame(parent, fg_color="transparent")
        self.class_time_row.grid(
            row=6, column=0, columnspan=6, padx=7, pady=3, sticky="ew"
        )
        self.class_start = _TimeInput(
            self.class_time_row, "09:30", title="START TIME"
        )
        self.class_start.pack(side="left", padx=3)
        self.class_end = _TimeInput(
            self.class_time_row, "10:20", title="END TIME"
        )
        self.class_end.pack(side="left", padx=3)
        self.class_all_day = ctk.BooleanVar(value=False)
        self.class_all_day_checkbox = ctk.CTkCheckBox(
            self.class_time_row,
            text="All-day / Flexible time",
            variable=self.class_all_day,
            command=self._toggle_flexible_time,
            font=ctk.CTkFont(size=11),
        )
        self.class_all_day_checkbox.pack(side="left", padx=(8, 3))

        actions = ctk.CTkFrame(parent, fg_color="transparent")
        actions.grid(row=7, column=0, columnspan=6, padx=10, pady=(2, 8), sticky="ew")
        self.class_save_button = ctk.CTkButton(
            actions,
            text="+ Add Schedule",
            width=130,
            command=self._save_class,
        )
        self.class_save_button.pack(side="right", padx=(4, 0))
        self.class_cancel_button = ctk.CTkButton(
            actions,
            text="Cancel",
            width=72,
            fg_color=("gray70", "gray30"),
            hover_color=("gray60", "gray40"),
            command=self._cancel_class_edit,
        )
        self.class_cancel_button.pack(side="right", padx=4)
        self.class_cancel_button.pack_forget()
        self._update_schedule_context("Class / Academic")
        self._toggle_schedule_date("Every Week")
        for column in range(6):
            parent.grid_columnconfigure(column, weight=1 if column in (0, 5) else 0)

    def _toggle_schedule_date(self, recurrence: str) -> None:
        is_assignment = _is_assignment_category(self.class_category.get())
        is_one_time = recurrence == "One-time (Specific Date)"
        self.class_specific_date.configure(
            state="normal" if is_one_time else "disabled"
        )
        self.class_day.configure(
            state="normal" if recurrence == "Every Week" else "disabled"
        )
        self.class_day.pack_forget()
        self.class_specific_date.pack_forget()
        self.class_submission_label.pack_forget()
        self.custom_days_frame.pack_forget()
        if is_one_time:
            if is_assignment:
                self.class_submission_label.pack(side="left", padx=(4, 2))
            self.class_specific_date.pack(side="left", padx=3)
        elif not is_assignment and recurrence == "Every Week":
            self.class_day.pack(side="left", padx=3)
        elif not is_assignment and recurrence == "Custom Days":
            self.custom_days_frame.pack(side="left", padx=3)
        if (
            is_one_time
            and not is_assignment
            and _canonical_category(self.class_category.get()) != "Class / Academic"
        ):
            self.class_no_deadline_checkbox.pack(side="left", padx=4)
        else:
            self.class_no_deadline_checkbox.pack_forget()
            self.class_no_deadline.set(False)
        self._toggle_task_deadline()
        self._sync_class_time_state()

    def _update_schedule_context(self, category: str) -> None:
        light, dark, accent = CATEGORY_COLORS.get(
            category, ("#edf0f4", "#404a58", "#9aa5b1")
        )
        self.class_category_badge.configure(
            text=category.upper(),
            fg_color=(light, dark),
            text_color=(accent, "#ffffff"),
        )
        category = _canonical_category(category)
        if category == "Class / Academic":
            placeholder = "Instructor, room, or other details (optional)"
        elif category == "Assignment / Deadline":
            placeholder = (
                "Course / Submission Details · e.g., Course Report - "
                "Submit on Portal"
            )
        else:
            placeholder = {
                "Study / Reading": "Description / Goal · e.g., Read Chapter 4",
                "Work / Project": "Description / Goal · e.g., Prepare a project",
                "Gaming / Entertainment": "Description / Goal · e.g., Game with friends",
                "Outing / Hangout": "Description / Goal · e.g., Meet friends",
                "Fitness / Health": "Description / Goal · e.g., Evening workout",
                "Personal / Daily Habit": "Description / Goal · e.g., Pick up groceries",
            }.get(category, "Description / Goal")
        self.class_context.configure(placeholder_text=placeholder)
        if category == "Assignment / Deadline":
            self.class_recurrence.set("One-time (Specific Date)")
            self.class_recurrence.configure(state="disabled")
            self.class_no_deadline.set(False)
            self.class_all_day.set(False)
            self.class_time_row.grid_remove()
        else:
            self.class_recurrence.configure(state="normal")
            self.class_time_row.grid()
        if category == "Class / Academic" and self.class_no_deadline.get():
            self.class_no_deadline.set(False)
        self._toggle_schedule_date(self.class_recurrence.get())

    def _toggle_flexible_time(self) -> None:
        if not self.class_all_day.get() and self.class_no_deadline.get():
            self.class_no_deadline.set(False)
            self._toggle_task_deadline()
        self._sync_class_time_state()

    def _toggle_task_deadline(self) -> None:
        is_one_time = (
            self.class_recurrence.get() == "One-time (Specific Date)"
        )
        self.class_specific_date.configure(
            state="normal" if is_one_time and not self.class_no_deadline.get() else "disabled"
        )
        if self.class_no_deadline.get():
            self.class_all_day.set(True)
        self._sync_class_time_state()

    def _sync_class_time_state(self) -> None:
        state = "disabled" if self.class_all_day.get() else "normal"
        self.class_start.configure(state=state)
        self.class_end.configure(state=state)

    def _build_note_form(self, parent: ctk.CTkFrame) -> None:
        ctk.CTkLabel(
            parent,
            text="Quick Note / Sub-task",
            font=ctk.CTkFont(size=14, weight="bold"),
        ).pack(anchor="w", padx=12, pady=(9, 3))
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", padx=8, pady=(0, 9))
        self.note_class = ctk.CTkOptionMenu(row, values=["General"], width=180)
        self.note_class.pack(side="left", padx=4)
        self.note_entry = ctk.CTkEntry(
            row, placeholder_text="Add a reminder, note, or checklist item…"
        )
        self.note_entry.pack(side="left", fill="x", expand=True, padx=4)
        ctk.CTkButton(row, text="Save note", width=85, command=self._save_note).pack(
            side="left", padx=4
        )

    def _build_tasks_page(self) -> None:
        page = self._new_page("All Tasks")
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(2, weight=1)
        create_page_header(
            page,
            "All tasks",
            "Manage classes, work, study, health, entertainment, and daily habits.",
        ).grid(row=0, column=0, sticky="ew", pady=(1, 14))
        toolbar = ctk.CTkFrame(page, fg_color="transparent")
        toolbar.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        filter_bar = ctk.CTkFrame(toolbar, fg_color="transparent")
        filter_bar.pack(side="left")
        self.class_filter_buttons: dict[str, ctk.CTkButton] = {}
        for label, width in (
            ("All", 40),
            ("Class", 48),
            ("Assignment", 76),
            ("Study", 48),
            ("Project", 56),
            ("Gaming", 56),
            ("Outing", 50),
            ("Fitness", 52),
            ("Personal", 60),
        ):
            button = ctk.CTkButton(
                filter_bar,
                text=label,
                width=width,
                height=29,
                corner_radius=8,
                command=lambda selected=label: self._set_class_filter(selected),
            )
            button.pack(side="left", padx=2)
            self.class_filter_buttons[label] = button
        ctk.CTkButton(
            toolbar,
            text="+ Add schedule",
            width=125,
            command=lambda: self.navigate("Add/Edit Schedule"),
        ).pack(side="right", padx=(8, 0))
        self.all_tasks_search = ctk.CTkEntry(
            toolbar, placeholder_text="Search scheduled items…", width=230
        )
        self.all_tasks_search.pack(side="right", fill="x", padx=5)
        self.all_tasks_search.bind(
            "<KeyRelease>", lambda _event: self._refresh_classes()
        )
        self.class_list = ctk.CTkScrollableFrame(
            page, fg_color=self.page_background
        )
        self.class_list.grid(row=2, column=0, sticky="nsew")
        self.class_list.grid_columnconfigure(0, weight=1)
        self._register_scrollable_frame("All Tasks", self.class_list)

    def _build_schedule_page(self) -> None:
        page = self._new_page("AI Smart Planner")
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(2, weight=1)
        create_page_header(
            page, "AI Smart Planner", "Build a balanced plan around your weekly routine."
        ).grid(row=0, column=0, sticky="ew", pady=(1, 14))
        controls = create_card(page)
        controls.grid(row=1, column=0, sticky="ew", pady=(0, 13))
        ctk.CTkLabel(controls, text="Plan date", text_color=("gray40", "gray65")).pack(
            side="left", padx=(15, 7), pady=13
        )
        self.schedule_date = DateEntry(controls, date_pattern="yyyy-mm-dd", width=12)
        self.schedule_date.set_date(date.today())
        self.schedule_date.pack(side="left", padx=4)
        self.schedule_date.bind(
            "<<DateEntrySelected>>", lambda _event: self._refresh_schedule()
        )
        ctk.CTkLabel(controls, text="Study hours", text_color=("gray40", "gray65")).pack(
            side="left", padx=(15, 6)
        )
        self.study_start = ctk.CTkEntry(controls, width=78)
        self.study_start.insert(0, self.settings.get("study_start", "16:00"))
        self.study_start.pack(side="left", padx=4)
        ctk.CTkLabel(controls, text="to").pack(side="left", padx=2)
        self.study_end = ctk.CTkEntry(controls, width=78)
        self.study_end.insert(0, self.settings.get("study_end", "22:00"))
        self.study_end.pack(side="left", padx=4)
        self.generate_button = ctk.CTkButton(
            controls, text="✦  Generate AI Schedule", command=self.generate_schedule
        )
        self.generate_button.pack(side="left", padx=13)
        self.schedule_status = ctk.CTkLabel(
            controls, text="AI-assisted when configured · offline-ready", text_color=("gray45", "gray65")
        )
        self.schedule_status.pack(side="left", padx=5)
        self.schedule_list = ctk.CTkScrollableFrame(
            page, fg_color=self.page_background
        )
        self.schedule_list.grid(row=2, column=0, sticky="nsew")
        self.schedule_list.grid_columnconfigure(0, weight=1)
        self._register_scrollable_frame("AI Smart Planner", self.schedule_list)

    def _build_daily_history_page(self) -> None:
        page = self._new_page("Daily History")
        for column in range(4):
            page.grid_columnconfigure(column, weight=1, uniform="history")
        page.grid_rowconfigure(3, weight=1)
        create_page_header(
            page,
            "Daily History",
            "Review scheduled tasks, completion, and missed work by date.",
        ).grid(row=0, column=0, columnspan=4, sticky="ew", pady=(1, 12))

        controls = create_card(page)
        controls.grid(
            row=1, column=0, columnspan=4, sticky="ew", pady=(0, 10)
        )
        ctk.CTkButton(
            controls,
            text="< Previous Day",
            width=112,
            height=30,
            command=lambda: self._shift_history_date(-1),
        ).pack(side="left", padx=(10, 5), pady=8)
        ctk.CTkButton(
            controls,
            text="Today",
            width=70,
            height=30,
            command=lambda: self._set_history_date(date.today()),
        ).pack(side="left", padx=5, pady=8)
        ctk.CTkButton(
            controls,
            text="Next Day >",
            width=96,
            height=30,
            command=lambda: self._shift_history_date(1),
        ).pack(side="left", padx=5, pady=8)
        self.history_next_button = controls.winfo_children()[-1]
        self.history_date = DateEntry(
            controls,
            date_pattern="yyyy-mm-dd",
            width=12,
            maxdate=date.today(),
        )
        self.history_date.set_date(date.today())
        self.history_date.pack(side="right", padx=12, pady=8)
        self.history_date.bind(
            "<<DateEntrySelected>>", lambda _event: self._refresh_daily_history()
        )
        ctk.CTkLabel(
            controls,
            text="Select a date",
            text_color=("gray45", "gray65"),
        ).pack(side="right", padx=(8, 2), pady=8)

        metrics = ctk.CTkFrame(page, fg_color="transparent")
        metrics.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(0, 10))
        for column in range(4):
            metrics.grid_columnconfigure(column, weight=1, uniform="history-kpi")
        self.history_kpis: dict[str, ctk.CTkLabel] = {}
        for column, (key, label, hint) in enumerate(
            (
                ("total", "TOTAL SCHEDULED", "Tasks and classes"),
                ("completed", "COMPLETED ✓", "Finished"),
                ("incomplete", "INCOMPLETE / MISSED ✗", "Not completed"),
                ("rate", "COMPLETION RATE", "Completed / scheduled"),
            )
        ):
            self.history_kpis[key] = self._create_kpi(
                metrics, label, "0", hint, 0, column
            )
        self.history_list = ctk.CTkScrollableFrame(
            page,
            fg_color=self.page_background,
        )
        self.history_list.grid(
            row=3, column=0, columnspan=4, sticky="nsew"
        )
        self.history_list.grid_columnconfigure(0, weight=1)
        self._register_scrollable_frame("Daily History", self.history_list)

    def _set_history_date(self, selected_day: date) -> None:
        self.history_date.set_date(selected_day)
        self._refresh_daily_history()

    def _shift_history_date(self, offset: int) -> None:
        selected_day = self.history_date.get_date() + timedelta(days=offset)
        self._set_history_date(min(selected_day, date.today()))

    def _refresh_daily_history(self) -> None:
        if not hasattr(self, "history_list"):
            return
        selected_day = min(self.history_date.get_date(), date.today())
        if selected_day != self.history_date.get_date():
            self.history_date.set_date(selected_day)
        records = database.get_daily_history(selected_day)
        total = len(records)
        completed = sum(item["status"] == "completed" for item in records)
        incomplete = sum(item["status"] == "incomplete" for item in records)
        self.history_kpis["total"].configure(text=str(total))
        self.history_kpis["completed"].configure(text=str(completed))
        self.history_kpis["incomplete"].configure(text=str(incomplete))
        rate = round(completed * 100 / total) if total else 0
        self.history_kpis["rate"].configure(text=f"{rate}%")
        self.history_next_button.configure(
            state="disabled" if selected_day >= date.today() else "normal"
        )

        for child in self.history_list.winfo_children():
            child.destroy()
        if not records:
            ctk.CTkLabel(
                self.history_list,
                text="No tasks or classes are recorded for this date.",
                text_color=("gray45", "gray65"),
                fg_color=self.page_background,
            ).pack(anchor="w", padx=12, pady=18)
        for item in records:
            row = create_card(self.history_list)
            row.pack(fill="x", padx=4, pady=4)
            row.grid_columnconfigure(1, weight=1)
            category = str(item.get("category") or "Personal / Daily Habit")
            create_badge(row, category, category).grid(
                row=0, column=0, rowspan=2, padx=(10, 8), pady=8
            )
            title = ctk.CTkLabel(
                row,
                text=str(item["title"]),
                anchor="w",
                font=ctk.CTkFont(size=13, weight="bold"),
            )
            title.grid(row=0, column=1, sticky="ew", pady=(7, 0))
            if item.get("start_time") and item.get("end_time"):
                start = datetime.fromisoformat(
                    str(item["start_time"])
                ).strftime("%I:%M %p")
                end = datetime.fromisoformat(
                    str(item["end_time"])
                ).strftime("%I:%M %p")
                time_label = f"{start} – {end}"
            else:
                time_label = "Deadline / flexible time"
            ctk.CTkLabel(
                row,
                text=time_label,
                anchor="w",
                text_color=("gray45", "gray65"),
                font=ctk.CTkFont(size=10),
            ).grid(row=1, column=1, sticky="ew", pady=(0, 7))
            status = str(item.get("status") or "pending")
            status_text, status_color = {
                "completed": ("✓ Completed", "#16A34A"),
                "incomplete": ("✗ Incomplete", "#DC2626"),
                "pending": ("⏳ Pending", "#64748B"),
            }.get(status, ("⏳ Pending", "#64748B"))
            ctk.CTkLabel(
                row,
                text=status_text,
                text_color=status_color,
                font=ctk.CTkFont(size=11, weight="bold"),
            ).grid(row=0, column=2, rowspan=2, padx=8)
            next_status = "incomplete" if status == "completed" else "completed"
            ctk.CTkButton(
                row,
                text="Mark ✗" if next_status == "incomplete" else "Mark ✓",
                width=74,
                height=28,
                command=lambda selected=item, value=next_status: (
                    self._set_history_entry_status(selected, value)
                ),
            ).grid(row=0, column=3, rowspan=2, padx=(4, 10))
        self._page_dirty.discard("Daily History")

    def _set_history_entry_status(
        self, item: dict[str, Any], status: str
    ) -> None:
        try:
            database.set_task_history_status(int(item["id"]), status)
            self._mark_pages_dirty()
            self._refresh_daily_history()
            if self.active_page != "Daily History":
                self._page_dirty.add("Daily History")
            self._reload_reminder_jobs()
        except Exception:
            LOGGER.exception("Could not update daily history entry.")
            self._show_error("Could not update the history status.")

    def _build_settings_page(self) -> None:
        page = self._new_page("Settings")
        page.grid_rowconfigure(0, weight=1)
        page.grid_columnconfigure(0, weight=1)
        settings_content = ctk.CTkScrollableFrame(
            page, fg_color=self.page_background
        )
        settings_content.grid(row=0, column=0, sticky="nsew")
        settings_content.grid_columnconfigure(0, weight=1)
        self.settings_scroll = settings_content
        self._register_scrollable_frame("Settings", settings_content)
        page = settings_content
        settings_header = create_page_header(
            page, "Settings", "Tune reminders, your planning window, and appearance."
        )
        settings_header.grid(row=0, column=0, sticky="ew", pady=(1, 15))
        ctk.CTkLabel(
            settings_header,
            text=f"v{APP_VERSION}",
            text_color=("gray48", "gray62"),
            font=ctk.CTkFont(size=10),
        ).pack(anchor="w", pady=(5, 0))
        update_controls = ctk.CTkFrame(settings_header, fg_color="transparent")
        update_controls.place(relx=1.0, rely=0.0, anchor="ne")
        self.update_status_label = ctk.CTkLabel(
            update_controls,
            text=f"Current version: v{APP_VERSION}",
            text_color=("gray48", "gray62"),
            font=ctk.CTkFont(size=11),
        )
        self.update_status_label.pack(side="left", padx=(0, 10))
        self.check_updates_button = ctk.CTkButton(
            update_controls,
            text="Check for Updates",
            width=142,
            command=self._check_for_updates,
        )
        self.check_updates_button.pack(side="left")
        self.open_release_button = ctk.CTkButton(
            update_controls,
            text="View Release",
            width=105,
            command=self._open_release_page,
        )
        self._latest_release_url: str | None = None
        alerts = create_card(page)
        alerts.grid(row=1, column=0, sticky="ew", pady=(0, 12))
        ctk.CTkLabel(
            alerts,
            text="Alert & Alarm Lead-Time Settings",
            font=ctk.CTkFont(size=16, weight="bold"),
        ).grid(row=0, column=0, columnspan=4, sticky="w", padx=17, pady=(14, 8))
        for column, heading in enumerate(("Category", "Days", "Hours", "Minutes")):
            ctk.CTkLabel(
                alerts, text=heading, text_color=("gray48", "gray62"),
                font=ctk.CTkFont(size=10, weight="bold"),
            ).grid(row=1, column=column, sticky="w", padx=17 if column == 0 else 8, pady=4)
        self.lead_time_entries: dict[str, dict[str, ctk.CTkEntry]] = {}
        lead_categories = (
            ("Classes", "class"),
            ("Assignments", "assignment"),
            ("Exams", "exam"),
            ("Study sessions", "study"),
            ("Projects / work", "project"),
            ("Personal tasks", "personal"),
        )
        for index, (category, prefix) in enumerate(lead_categories, start=2):
            ctk.CTkLabel(alerts, text=category, anchor="w").grid(
                row=index, column=0, sticky="w", padx=17, pady=4
            )
            self.lead_time_entries[prefix] = {}
            for column, unit in enumerate(("days", "hours", "minutes"), start=1):
                entry = ctk.CTkEntry(alerts, width=78)
                entry.insert(0, self.settings.get(f"{prefix}_lead_{unit}", "0"))
                entry.grid(row=index, column=column, sticky="w", padx=8, pady=4)
                self.lead_time_entries[prefix][unit] = entry
        ctk.CTkLabel(
            alerts,
            text="Alerts use Asia/Dhaka. Date-only deadlines default to 9:00 AM.",
            text_color=("gray48", "gray62"),
        ).grid(row=8, column=0, columnspan=4, sticky="w", padx=17, pady=(7, 13))

        preferences = create_card(page)
        preferences.grid(row=2, column=0, sticky="ew", pady=(0, 12))
        ctk.CTkLabel(
            preferences, text="Planning preferences", font=ctk.CTkFont(size=16, weight="bold")
        ).grid(row=0, column=0, sticky="w", padx=17, pady=(14, 9))
        ctk.CTkLabel(preferences, text="Daily study goal (minutes)").grid(
            row=1, column=0, sticky="w", padx=17, pady=8
        )
        self.goal_entry = ctk.CTkEntry(preferences, width=100)
        self.goal_entry.insert(0, self.settings.get("study_goal_minutes", "120"))
        self.goal_entry.grid(row=1, column=1, sticky="w", padx=10, pady=8)
        ctk.CTkLabel(preferences, text="Reminder name").grid(
            row=2, column=0, sticky="w", padx=17, pady=8
        )
        self.display_name_entry = ctk.CTkEntry(preferences, width=180)
        self.display_name_entry.insert(0, self.settings.get("display_name", "Ashish"))
        self.display_name_entry.grid(row=2, column=1, sticky="w", padx=10, pady=8)
        ctk.CTkLabel(preferences, text="Alarm sound").grid(
            row=3, column=0, sticky="w", padx=17, pady=8
        )
        self.alarm_sound_path = self.settings.get("alarm_sound_path", "")
        self.alarm_sound_label = ctk.CTkLabel(
            preferences,
            text=Path(self.alarm_sound_path).name if self.alarm_sound_path else "Built-in alarm",
            text_color=("gray48", "gray62"),
            anchor="w",
        )
        self.alarm_sound_label.grid(row=3, column=1, sticky="w", padx=10, pady=8)
        ctk.CTkButton(
            preferences, text="Choose…", width=90, command=self._choose_alarm_sound
        ).grid(row=3, column=2, sticky="w", padx=8, pady=8)
        ctk.CTkButton(
            preferences, text="Built-in", width=80, command=self._use_builtin_alarm
        ).grid(row=3, column=3, sticky="w", padx=4, pady=8)
        ctk.CTkLabel(
            preferences,
            text="The system tray keeps reminders active when the window is hidden.",
            text_color=("gray48", "gray62"),
        ).grid(row=4, column=0, columnspan=3, sticky="w", padx=17, pady=(3, 14))
        startup_available = _windows_autostart_available()
        self.start_with_windows_var = tk.BooleanVar(
            master=self.root,
            value=(
                startup_available
                and self.settings.get("start_with_windows", "0") == "1"
            )
        )
        self.start_with_windows_checkbox = ctk.CTkCheckBox(
            preferences,
            text="Start StudyFlow minimized in tray when Windows starts",
            variable=self.start_with_windows_var,
            state="normal" if startup_available else "disabled",
        )
        self.start_with_windows_checkbox.grid(
            row=5,
            column=0,
            columnspan=4,
            sticky="w",
            padx=17,
            pady=(0, 13),
        )

        ai_settings = create_card(page)
        ai_settings.grid(row=3, column=0, sticky="ew", pady=(0, 10))
        ctk.CTkLabel(
            ai_settings,
            text="Ash Assistant · Google Gemini",
            font=ctk.CTkFont(size=16, weight="bold"),
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=17, pady=(12, 6))
        ctk.CTkLabel(ai_settings, text="Gemini API Key").grid(
            row=1, column=0, sticky="w", padx=17, pady=5
        )
        self.gemini_api_key_entry = ctk.CTkEntry(
            ai_settings, width=370, show="*", placeholder_text="AIzaSy..."
        )
        try:
            saved_api_key = ash_assistant.get_gemini_api_key()
            if saved_api_key:
                self.gemini_api_key_entry.insert(0, saved_api_key)
        except RuntimeError as exc:
            LOGGER.warning("Gemini credential storage is unavailable: %s", exc)
        self.gemini_api_key_entry.grid(row=1, column=1, sticky="w", padx=10, pady=5)
        ctk.CTkButton(
            ai_settings,
            text="Test API Key",
            width=112,
            command=self._test_gemini_api_key,
        ).grid(row=1, column=2, sticky="w", padx=8, pady=5)
        ctk.CTkLabel(ai_settings, text="Gemini Model").grid(
            row=2, column=0, sticky="w", padx=17, pady=5
        )
        self.gemini_model_menu = ctk.CTkComboBox(
            ai_settings,
            values=list(ash_assistant.GOOGLE_GEMINI_MODELS),
            width=370,
            state="readonly",
        )
        selected_model = self.settings.get(
            "gemini_model", ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL
        )
        if selected_model not in ash_assistant.GOOGLE_GEMINI_MODELS:
            selected_model = ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL
        self.gemini_model_menu.set(selected_model)
        self.gemini_model_menu.grid(row=2, column=1, sticky="w", padx=10, pady=5)
        ctk.CTkLabel(ai_settings, text="Female Voice").grid(
            row=3, column=0, sticky="w", padx=17, pady=5
        )
        selected_voice = self.settings.get(
            "assistant_voice",
            ash_assistant.DEFAULT_ASSISTANT_VOICE,
        )
        voice_label = ash_assistant.ASSISTANT_VOICE_LABELS.get(
            selected_voice,
            ash_assistant.ASSISTANT_VOICE_LABELS[
                ash_assistant.DEFAULT_ASSISTANT_VOICE
            ],
        )
        self.assistant_voice_menu = ctk.CTkComboBox(
            ai_settings,
            values=list(ash_assistant.ASSISTANT_VOICE_OPTIONS),
            width=370,
            state="readonly",
        )
        self.assistant_voice_menu.set(voice_label)
        self.assistant_voice_menu.grid(
            row=3, column=1, sticky="w", padx=10, pady=5
        )
        self.settings_hold_to_talk_hint = ctk.CTkLabel(
            ai_settings,
            text="Hold Right Ctrl to talk",
            height=24,
            corner_radius=12,
            fg_color=("#E2E8F0", "#334155"),
            text_color=("#475569", "#CBD5E1"),
            font=ctk.CTkFont(size=10),
        )
        self.settings_hold_to_talk_hint.grid(
            row=4, column=1, sticky="w", padx=10, pady=5
        )
        ctk.CTkLabel(ai_settings, text="Mic Sensitivity").grid(
            row=5, column=0, sticky="w", padx=17, pady=5
        )
        try:
            mic_sensitivity = float(self.settings.get("mic_sensitivity", "1.0"))
        except ValueError:
            mic_sensitivity = 1.0
        mic_sensitivity = min(max(mic_sensitivity, 0.5), 2.0)
        self.mic_sensitivity_slider = ctk.CTkSlider(
            ai_settings,
            from_=0.5,
            to=2.0,
            number_of_steps=15,
            width=300,
        )
        self.mic_sensitivity_slider.set(mic_sensitivity)
        self.mic_sensitivity_slider.grid(
            row=5, column=1, sticky="w", padx=(10, 4), pady=5
        )
        self.mic_sensitivity_label = ctk.CTkLabel(
            ai_settings, text=f"{mic_sensitivity:.1f}×"
        )
        self.mic_sensitivity_label.grid(row=5, column=2, sticky="w", padx=4)
        self.mic_sensitivity_slider.configure(
            command=lambda value: self.mic_sensitivity_label.configure(
                text=f"{value:.1f}×"
            )
        )
        self.gemini_api_key_status = ctk.CTkLabel(
            ai_settings,
            text="Gemini API key is saved in SQLite and the system credential manager.",
            text_color=("gray48", "gray62"),
        )
        self.gemini_api_key_status.grid(
            row=6, column=0, columnspan=3, sticky="w", padx=17, pady=(4, 12)
        )

        speech_settings = create_card(page)
        speech_settings.grid(row=4, column=0, sticky="ew", pady=(0, 10))
        ctk.CTkLabel(
            speech_settings,
            text="Optional Speech Services",
            font=ctk.CTkFont(size=16, weight="bold"),
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=17, pady=(12, 6))
        ctk.CTkLabel(speech_settings, text="Whisper STT Key (Groq)").grid(
            row=1, column=0, sticky="w", padx=17, pady=5
        )
        self.groq_stt_key_entry = ctk.CTkEntry(speech_settings, width=370, show="*")
        try:
            saved_groq_stt_key = ash_assistant.get_groq_stt_key()
            if saved_groq_stt_key:
                self.groq_stt_key_entry.insert(0, saved_groq_stt_key)
        except RuntimeError as exc:
            LOGGER.warning("Groq STT credential storage is unavailable: %s", exc)
        self.groq_stt_key_entry.grid(row=1, column=1, sticky="w", padx=10, pady=5)
        ctk.CTkLabel(speech_settings, text="ElevenLabs API Key").grid(
            row=2, column=0, sticky="w", padx=17, pady=5
        )
        self.elevenlabs_api_key_entry = ctk.CTkEntry(
            speech_settings, width=370, show="*"
        )
        try:
            saved_elevenlabs_key = ash_assistant.get_elevenlabs_api_key()
            if saved_elevenlabs_key:
                self.elevenlabs_api_key_entry.insert(0, saved_elevenlabs_key)
        except RuntimeError as exc:
            LOGGER.warning("ElevenLabs credential storage is unavailable: %s", exc)
        self.elevenlabs_api_key_entry.grid(
            row=2, column=1, sticky="w", padx=10, pady=5
        )
        ctk.CTkLabel(speech_settings, text="ElevenLabs Voice ID").grid(
            row=3, column=0, sticky="w", padx=17, pady=5
        )
        self.elevenlabs_voice_id_entry = ctk.CTkEntry(speech_settings, width=370)
        self.elevenlabs_voice_id_entry.insert(
            0,
            self.settings.get(
                "elevenlabs_voice_id",
                ash_assistant.DEFAULT_ELEVENLABS_VOICE_ID,
            ),
        )
        self.elevenlabs_voice_id_entry.grid(
            row=3, column=1, sticky="w", padx=10, pady=5
        )

        ctk.CTkButton(page, text="Save settings", command=self.save_settings).grid(
            row=5, column=0, sticky="w", pady=5
        )

    def _check_for_updates(self) -> None:
        self.check_updates_button.configure(state="disabled")
        self.open_release_button.pack_forget()
        self.update_status_label.configure(text="Checking GitHub Releases…")
        future = self.executor.submit(_fetch_latest_release)
        future.add_done_callback(self._complete_update_check)

    def _complete_update_check(self, future: Future[tuple[str, str]]) -> None:
        try:
            tag_name, release_url = future.result()
            latest = _version_tuple(tag_name)
            current = _version_tuple(APP_VERSION)
        except (requests.RequestException, ValueError) as exc:
            LOGGER.warning("Could not check for StudyFlow updates: %s", exc)
            self._run_on_ui_thread(
                lambda message=str(exc): self._show_update_result(error=message)
            )
            return

        self._run_on_ui_thread(
            lambda: self._show_update_result(
                tag_name=tag_name,
                release_url=release_url,
                is_newer=latest > current,
            )
        )

    def _show_update_result(
        self,
        *,
        tag_name: str | None = None,
        release_url: str | None = None,
        is_newer: bool = False,
        error: str | None = None,
    ) -> None:
        self.check_updates_button.configure(state="normal")
        if error is not None:
            self.update_status_label.configure(text=f"Update check failed: {error}")
            return
        if tag_name is None:
            raise ValueError("A release tag is required for an update result.")
        if is_newer:
            self._latest_release_url = release_url
            self.update_status_label.configure(text=f"New version available: {tag_name}")
            self.open_release_button.pack(side="left")
        else:
            self._latest_release_url = None
            self.update_status_label.configure(
                text=f"You’re up to date (v{APP_VERSION})."
            )

    def _open_release_page(self) -> None:
        if self._latest_release_url is None:
            raise RuntimeError("No verified StudyFlow release URL is available.")
        if not webbrowser.open(self._latest_release_url):
            self.update_status_label.configure(
                text="Could not open the release page in your browser."
            )

    def _choose_alarm_sound(self) -> None:
        selected = filedialog.askopenfilename(
            title="Choose alarm sound",
            filetypes=(("Alarm audio", "*.mp3 *.wav"), ("All files", "*.*")),
        )
        if not selected:
            return
        self.alarm_sound_path = selected
        self.alarm_sound_label.configure(text=Path(selected).name)

    def _use_builtin_alarm(self) -> None:
        self.alarm_sound_path = ""
        self.alarm_sound_label.configure(text="Built-in alarm")

    def open_task_modal(
        self,
        category: str = "Assignment",
        deadline: date | None = None,
        from_note: int | None = None,
        task: dict[str, Any] | None = None,
    ) -> None:
        self._editing_task_id = int(task["id"]) if task else None
        dialog = ctk.CTkToplevel(self.root)
        dialog.title("Edit academic task" if task else "Create academic task")
        dialog.geometry("660x690")
        dialog.minsize(600, 650)
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.grid_columnconfigure(0, weight=1)
        dialog.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(
            dialog,
            text="Edit task" if task else "New academic task",
            font=ctk.CTkFont(size=22, weight="bold"),
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=25, pady=(23, 3))
        ctk.CTkLabel(
            dialog,
            text="Keep course work, exams, and study goals organized.",
            text_color=("gray45", "gray65"),
        ).grid(row=1, column=0, columnspan=2, sticky="w", padx=25, pady=(0, 15))

        def label(text: str, row: int, column: int = 0) -> None:
            ctk.CTkLabel(
                dialog, text=text, font=ctk.CTkFont(size=12, weight="bold")
            ).grid(row=row, column=column, sticky="w", padx=25, pady=(8, 4))

        label("TITLE", 2)
        title_input = ctk.CTkEntry(dialog, placeholder_text="e.g. Data structures project")
        title_input.grid(row=3, column=0, columnspan=2, sticky="ew", padx=25)
        label("DESCRIPTION / NOTES", 4)
        description_input = ctk.CTkTextbox(dialog, height=75, corner_radius=9)
        description_input.grid(row=5, column=0, columnspan=2, sticky="ew", padx=25)

        label("CATEGORY", 6, 0)
        label("COURSE / SUBJECT", 6, 1)
        category_menu = ctk.CTkOptionMenu(dialog, values=list(database.CATEGORIES), width=230)
        category_menu.set(category if category in database.CATEGORIES else "Assignment")
        category_menu.grid(row=7, column=0, sticky="w", padx=25)
        course_input = ctk.CTkEntry(dialog, placeholder_text="e.g. Data Structures")
        course_input.grid(row=7, column=1, sticky="ew", padx=(10, 25))

        label("TEACHER", 8, 0)
        label("DEADLINE", 8, 1)
        teacher_input = ctk.CTkEntry(dialog, placeholder_text="e.g. Prof. Rahman")
        teacher_input.grid(row=9, column=0, sticky="ew", padx=25)
        deadline_input = DateEntry(dialog, date_pattern="yyyy-mm-dd", width=16)
        deadline_frame = ctk.CTkFrame(dialog, fg_color="transparent")
        deadline_frame.grid(row=9, column=1, sticky="w", padx=(10, 25))
        has_deadline = ctk.BooleanVar(value=bool(task and task.get("deadline")) or deadline is not None or not task)
        deadline_checkbox = ctk.CTkCheckBox(
            deadline_frame,
            text="Due",
            variable=has_deadline,
            width=60,
            command=lambda: deadline_input.configure(
                state="normal" if has_deadline.get() else "disabled"
            ),
        )
        deadline_checkbox.pack(side="left", padx=(0, 7))
        deadline_input.grid(row=9, column=1, sticky="w", padx=(95, 25))
        if deadline:
            deadline_input.set_date(deadline)

        label("PRIORITY", 10, 0)
        label("ESTIMATED DURATION (MINUTES)", 10, 1)
        priority_menu = ctk.CTkOptionMenu(dialog, values=list(database.PRIORITIES), width=155)
        priority_menu.set("Medium")
        priority_menu.grid(row=11, column=0, sticky="w", padx=25)
        duration_input = ctk.CTkEntry(dialog, width=120)
        duration_input.insert(0, "30")
        duration_input.grid(row=11, column=1, sticky="w", padx=(10, 25))

        label("ADVANCE ALERT (DAYS BEFORE DEADLINE)", 12, 0)
        alert_input = ctk.CTkEntry(dialog, placeholder_text="Category default", width=170)
        alert_input.grid(row=13, column=0, sticky="w", padx=25)
        ctk.CTkLabel(
            dialog, text="Blank uses Settings; 0 disables this task's alert.",
            text_color=("gray48", "gray62"),
        ).grid(row=13, column=1, sticky="w", padx=10)

        if task:
            title_input.insert(0, task["title"])
            description_input.insert("1.0", task.get("description", ""))
            category_menu.set(task["category"])
            course_input.insert(0, task.get("course", ""))
            teacher_input.insert(0, task.get("teacher", ""))
            priority_menu.set(task["priority"])
            duration_input.delete(0, "end")
            duration_input.insert(0, str(task["estimated_minutes"]))
            if task.get("deadline"):
                deadline_input.set_date(date.fromisoformat(task["deadline"]))
            else:
                has_deadline.set(False)
                deadline_input.configure(state="disabled")
            if task.get("alert_days") is not None:
                alert_input.insert(0, str(task["alert_days"]))

        footer = ctk.CTkFrame(dialog, fg_color="transparent")
        footer.grid(row=14, column=0, columnspan=2, sticky="ew", padx=25, pady=(20, 20))

        def save() -> None:
            try:
                due_date = deadline_input.get_date().isoformat() if has_deadline.get() else None
                duration = int(duration_input.get().strip())
                alert_days = int(alert_input.get().strip()) if alert_input.get().strip() else None
                values = {
                    "title": title_input.get(),
                    "deadline": due_date,
                    "priority": priority_menu.get(),
                    "estimated_minutes": duration,
                    "description": description_input.get("1.0", "end").strip(),
                    "category": category_menu.get(),
                    "course": course_input.get(),
                    "teacher": teacher_input.get(),
                    "alert_days": alert_days,
                }
                if task:
                    database.update_task(
                        int(task["id"]), status=task["status"], **values
                    )
                else:
                    database.create_task(**values)
                if from_note is not None:
                    database.set_settings({"last_converted_note": from_note})
                dialog.destroy()
                self.refresh_all()
                self._auto_recalculate()
            except (ValueError, TypeError) as exc:
                self._show_error(str(exc))
            except Exception:
                LOGGER.exception("Could not save academic task.")
                self._show_error("Task could not be saved. Check the application log.")

        ctk.CTkButton(footer, text="Cancel", fg_color="transparent", border_width=1,
                      text_color=("gray25", "gray80"), command=dialog.destroy).pack(side="right", padx=(8, 0))
        ctk.CTkButton(footer, text="Save task", command=save).pack(side="right")

    def _toggle_task(self, task: dict[str, Any]) -> None:
        try:
            database.set_task_status(
                int(task["id"]), "Pending" if task["status"] == "Done" else "Done"
            )
            self.refresh_all()
            self._auto_recalculate()
        except Exception:
            LOGGER.exception("Could not update task state.")
            self._show_error("Could not update task state.")

    def _delete_task(self, task_id: int) -> None:
        if not self._confirm("Delete this task?"):
            return
        try:
            database.delete_task(int(task_id))
            self.refresh_all()
            self._auto_recalculate()
        except Exception:
            LOGGER.exception("Could not delete task.")
            self._show_error("Could not delete task.")

    def _save_class(self) -> None:
        try:
            recurrence = self.class_recurrence.get()
            category = self.class_category.get()
            category = _canonical_category(category)
            if category == "Assignment / Deadline":
                recurrence = "One-time (Specific Date)"
                self.class_no_deadline.set(False)
            specific_date = (
                self.class_specific_date.get_date()
                if recurrence == "One-time (Specific Date)"
                and not self.class_no_deadline.get()
                else None
            )
            if recurrence == "Daily":
                weekdays = list(range(7))
            elif recurrence == "Custom Days":
                weekdays = [
                    database.DAY_NAMES.index(day_name)
                    for day_name, variable in self.class_custom_day_vars.items()
                    if variable.get()
                ]
            elif specific_date:
                weekdays = [specific_date.weekday()]
            else:
                weekdays = [database.DAY_NAMES.index(self.class_day.get())]
            context = self.class_context.get().strip()
            teacher, location, description = "", "", context
            if category == "Class / Academic":
                teacher, separator, location = context.partition("·")
                teacher = teacher.strip()
                location = location.strip() if separator else ""
                description = ""
            if self._schedule_edit_id is not None:
                self._save_manager_schedule_edit(
                    specific_date,
                    self.class_start.get().strip(),
                    self.class_end.get().strip(),
                    self.class_course.get(),
                    category,
                    self.class_priority.get(),
                    description,
                    schedule_day=self._schedule_edit_day,
                )
                return
            is_ai_task = self._task_edit_id is not None or (
                category != "Class / Academic"
                and (
                    category == "Assignment / Deadline"
                    or (
                        recurrence == "One-time (Specific Date)"
                        and self.class_all_day.get()
                    )
                )
            )
            if is_ai_task:
                deadline = specific_date.isoformat() if specific_date else None
                if category == "Assignment / Deadline" and deadline is None:
                    raise ValueError("Choose a submission date for this assignment.")
                if self._task_edit_id is not None:
                    existing = database.get_task(self._task_edit_id)
                    if existing is None:
                        raise ValueError("Task not found.")
                    database.update_task(
                        self._task_edit_id,
                        title=self.class_course.get(),
                        deadline=deadline,
                        priority=self.class_priority.get(),
                        estimated_minutes=int(existing["estimated_minutes"]),
                        status=existing["status"],
                        description=description,
                        category=category,
                        course=existing.get("course", ""),
                        teacher=existing.get("teacher", ""),
                        alert_days=existing.get("alert_days"),
                    )
                else:
                    database.create_task(
                        title=self.class_course.get(),
                        deadline=deadline,
                        priority=self.class_priority.get(),
                        estimated_minutes=30,
                        description=description,
                        category=category,
                    )
                if category == "Assignment / Deadline" and self._class_edit_id is not None:
                    database.delete_weekly_class(self._class_edit_id)
                self._cancel_class_edit()
                self.refresh_all()
                self._auto_recalculate()
                return
            database.add_weekly_class(
                self.class_course.get(),
                teacher,
                location,
                weekdays[0] if weekdays else 0,
                self.class_start.get().strip() or "09:30",
                self.class_end.get().strip() or "10:20",
                self._class_edit_id,
                specific_date=specific_date,
                event_type=SCHEDULE_CATEGORIES[category],
                priority=self.class_priority.get(),
                description=description,
                recurrence=recurrence,
                weekdays=weekdays,
                all_day=self.class_all_day.get(),
            )
            self._cancel_class_edit()
            self.refresh_all()
            self._auto_recalculate()
        except ValueError as exc:
            self._show_error(str(exc))
        except Exception:
            LOGGER.exception("Could not save scheduled item.")
            self._show_error("Could not save scheduled item.")

    def _cancel_class_edit(self) -> None:
        return_page = self._edit_return_page
        self._edit_return_page = None
        self._class_edit_id = None
        self._task_edit_id = None
        self._schedule_edit_id = None
        self._schedule_edit_task_id = None
        self._schedule_edit_day = None
        self.class_course.delete(0, "end")
        self.class_context.delete(0, "end")
        self.class_category.set("Class / Academic")
        self._update_schedule_context("Class / Academic")
        self.class_priority.set("Medium")
        self.class_recurrence.set("Every Week")
        self._toggle_schedule_date("Every Week")
        self.class_start.configure(state="normal")
        self.class_end.configure(state="normal")
        self.class_start.set_time("09:30")
        self.class_end.set_time("10:20")
        self.class_all_day.set(False)
        self.class_no_deadline.set(False)
        self._sync_class_time_state()
        for variable in self.class_custom_day_vars.values():
            variable.set(False)
        self.class_save_button.configure(text="+ Add Schedule")
        self.class_cancel_button.pack_forget()
        if return_page is not None:
            self.navigate(return_page)

    def _save_manager_schedule_edit(
        self,
        scheduled_day: date | None,
        start_text: str,
        end_text: str,
        title: str,
        category: str,
        priority: str,
        description: str,
        schedule_day: date | None = None,
    ) -> None:
        try:
            if scheduled_day is None:
                raise ValueError("Choose a date for this scheduled item.")
            block_day = (
                schedule_day
                if category == "Assignment / Deadline" and schedule_day is not None
                else scheduled_day
            )
            start_time = datetime.strptime(start_text, "%H:%M").time()
            end_time = datetime.strptime(end_text, "%H:%M").time()
            start = datetime.combine(block_day, start_time)
            end = datetime.combine(block_day, end_time)
            if end <= start:
                raise ValueError("End time must be after its start time.")
            task_id = self._schedule_edit_task_id
            task_category = (
                category
                if category in database.CATEGORIES
                else "Study / Reading"
            )
            if task_id is None:
                task_id = database.create_task(
                    title=title,
                    deadline=scheduled_day.isoformat(),
                    priority=priority,
                    estimated_minutes=max(1, int((end - start).total_seconds() // 60)),
                    description=description,
                    category=task_category,
                )
                database.link_task_to_schedule(self._schedule_edit_id, task_id)
            else:
                existing = database.get_task(task_id)
                if existing is None:
                    raise ValueError("Scheduled task no longer exists.")
                database.update_task(
                    task_id,
                    title=title,
                    deadline=(
                        scheduled_day.isoformat()
                        if category == "Assignment / Deadline"
                        else existing.get("deadline") or scheduled_day.isoformat()
                    ),
                    priority=priority,
                    estimated_minutes=int(existing["estimated_minutes"]),
                    status=existing["status"],
                    description=description,
                    category=task_category,
                    course=existing.get("course", ""),
                    teacher=existing.get("teacher", ""),
                    alert_days=existing.get("alert_days"),
                )
            database.update_schedule(
                self._schedule_edit_id,
                start.isoformat(timespec="minutes"),
                end.isoformat(timespec="minutes"),
            )
            self._cancel_class_edit()
            self.refresh_all()
            self._auto_recalculate()
        except ValueError as exc:
            self._show_error(str(exc))
        except Exception:
            LOGGER.exception("Could not update scheduled task.")
            self._show_error("Could not update scheduled task.")

    def _edit_class(
        self,
        item: dict[str, Any] | None,
        day: date | None = None,
        start_time: str = "09:30",
        end_time: str = "10:20",
    ) -> None:
        self._edit_return_page = (
            self.active_page
            if self.active_page in {"All Tasks", "Weekly Routine"}
            else None
        )
        self.navigate("Add/Edit Schedule")
        if item is None:
            self._edit_return_page = None
            self._cancel_class_edit()
            selected_day = day or self.calendar.selection_get() or date.today()
            self.class_day.set(SCHEDULE_DAY_NAMES[(selected_day.weekday() + 2) % 7])
            self.class_specific_date.set_date(selected_day)
            self.class_no_deadline.set(False)
            self.class_start.set_time(start_time)
            self.class_end.set_time(end_time)
            return
        if item.get("record_type") == "schedule":
            self._class_edit_id = None
            self._task_edit_id = None
            self._schedule_edit_id = int(item["id"])
            self._schedule_edit_day = date.fromisoformat(item["start_time"][:10])
            self._schedule_edit_task_id = (
                int(item["task_id"]) if item.get("task_id") is not None else None
            )
            task = (
                database.get_task(self._schedule_edit_task_id)
                if self._schedule_edit_task_id is not None
                else None
            )
            self.class_course.delete(0, "end")
            self.class_course.insert(0, item.get("title") or "Study block")
            category = _canonical_category(
                item.get("category") or "Study / Reading"
            )
            if category not in SCHEDULE_CATEGORIES:
                category = "Study / Reading"
            self.class_category.set(category)
            self._update_schedule_context(category)
            self.class_context.delete(0, "end")
            self.class_context.insert(
                0, task.get("description", "") if task else ""
            )
            self.class_priority.set(item.get("priority", "Medium"))
            self.class_recurrence.set("One-time (Specific Date)")
            self._toggle_schedule_date("One-time (Specific Date)")
            self.class_specific_date.set_date(
                date.fromisoformat(item["deadline"])
                if category == "Assignment / Deadline" and item.get("deadline")
                else self._schedule_edit_day
            )
            self.class_no_deadline.set(False)
            self.class_start.configure(state="normal")
            self.class_end.configure(state="normal")
            self.class_start.set_time(
                datetime.fromisoformat(item["start_time"]).strftime("%H:%M")
            )
            self.class_end.set_time(
                datetime.fromisoformat(item["end_time"]).strftime("%H:%M")
            )
            self.class_all_day.set(False)
            self._sync_class_time_state()
            self.class_save_button.configure(text="Update")
            self.class_cancel_button.pack(side="right", padx=4)
            return
        if item.get("record_type") == "task":
            self._class_edit_id = None
            self._task_edit_id = int(item["id"])
            self._schedule_edit_id = None
            self._schedule_edit_task_id = None
            self.class_course.delete(0, "end")
            self.class_course.insert(0, item["title"])
            category = _canonical_category(
                item.get("category", "Personal / Daily Habit")
            )
            if category not in SCHEDULE_CATEGORIES:
                category = "Personal / Daily Habit"
            self.class_category.set(category)
            self._update_schedule_context(category)
            self.class_context.delete(0, "end")
            self.class_context.insert(0, item.get("description", ""))
            self.class_priority.set(item.get("priority", "Medium"))
            self.class_recurrence.set("One-time (Specific Date)")
            self._toggle_schedule_date("One-time (Specific Date)")
            blocks = item.get("schedule_blocks", [])
            first_block = blocks[0] if blocks else None
            self._schedule_edit_day = (
                date.fromisoformat(first_block["start_time"][:10])
                if first_block
                else None
            )
            self.class_specific_date.set_date(
                date.fromisoformat(item["deadline"])
                if item.get("deadline")
                and (
                    category == "Assignment / Deadline"
                    or self._schedule_edit_day is None
                )
                else self._schedule_edit_day or date.today()
            )
            self.class_no_deadline.set(
                not bool(item.get("deadline")) and first_block is None
            )
            self._toggle_task_deadline()
            if first_block:
                self._schedule_edit_id = int(first_block["id"])
                self._schedule_edit_task_id = int(item["id"])
                self._task_edit_id = None
                self.class_start.set_time(
                    datetime.fromisoformat(first_block["start_time"]).strftime("%H:%M")
                )
                self.class_end.set_time(
                    datetime.fromisoformat(first_block["end_time"]).strftime("%H:%M")
                )
                self.class_all_day.set(False)
            else:
                self._schedule_edit_id = None
                self._schedule_edit_task_id = None
                self.class_all_day.set(category != "Assignment / Deadline")
            self._sync_class_time_state()
            self.class_save_button.configure(text="Update Task")
            self.class_cancel_button.pack(side="right", padx=4)
            return
        self._class_edit_id = int(item["id"])
        self._schedule_edit_day = None
        self.class_course.delete(0, "end")
        self.class_course.insert(0, item.get("course", ""))
        self.class_start.configure(state="normal")
        self.class_end.configure(state="normal")
        category = next(
            (
                label
                for label, event_type in SCHEDULE_CATEGORIES.items()
                if event_type == item.get("event_type", "class")
            ),
            "Class / Academic",
        )
        self.class_category.set(category)
        self._update_schedule_context(category)
        if category == "Class / Academic":
            context = " · ".join(
                value for value in (item.get("teacher", ""), item.get("location", ""))
                if value
            )
        else:
            context = item.get("description", "")
        self.class_context.delete(0, "end")
        self.class_context.insert(0, context)
        self.class_priority.set(item.get("priority", "Medium"))
        self.class_day.set(SCHEDULE_DAY_NAMES[(item["weekday"] + 2) % 7])
        self.class_start.set_time(item["start_time"])
        self.class_end.set_time(item["end_time"])
        event_date = item.get("event_date")
        recurrence = item.get(
            "recurrence",
            "One-time (Specific Date)" if event_date else "Every Week",
        )
        recurrence = database.recurrence_label(recurrence)
        self.class_recurrence.set(recurrence)
        self._toggle_schedule_date(recurrence)
        if event_date:
            self.class_specific_date.set_date(date.fromisoformat(event_date))
        selected_weekdays = {
            int(value)
            for value in (item.get("weekdays") or str(item["weekday"])).split(",")
            if value
        }
        for day_name, variable in self.class_custom_day_vars.items():
            variable.set(database.DAY_NAMES.index(day_name) in selected_weekdays)
        self.class_all_day.set(bool(item.get("all_day")))
        if item.get("all_day"):
            self.class_start.set_time("09:30")
            self.class_end.set_time("10:20")
        self._sync_class_time_state()
        self.class_save_button.configure(text="Update")
        self.class_cancel_button.pack(side="right", padx=4)

    def _delete_class(self, class_id: int) -> None:
        if not self._confirm("Delete this scheduled item?"):
            return
        try:
            database.delete_weekly_class(class_id)
            self.refresh_all()
            self._auto_recalculate()
        except ValueError as exc:
            self._show_error(str(exc))
        except Exception:
            LOGGER.exception("Could not delete scheduled item.")
            self._show_error("Could not delete scheduled item.")

    def _delete_manager_schedule(self, schedule_id: int) -> None:
        if not self._confirm("Remove this scheduled block?"):
            return
        try:
            database.delete_schedule(schedule_id)
            self.refresh_all()
        except Exception:
            LOGGER.exception("Could not remove scheduled block.")
            self._show_error("Could not remove scheduled block.")

    def _save_note(self) -> None:
        try:
            selected = self.note_class.get()
            target_type, target_id = self._note_targets.get(selected, ("class", None))
            database.add_class_note(
                self.note_entry.get(),
                class_id=target_id if target_type == "class" else None,
                task_id=target_id if target_type == "task" else None,
            )
            self.note_entry.delete(0, "end")
            self._mark_pages_dirty("Add/Edit Schedule")
            self._refresh_notes()
            self._page_dirty.discard("Add/Edit Schedule")
        except ValueError as exc:
            self._show_error(str(exc))
        except Exception:
            LOGGER.exception("Could not save class note.")
            self._show_error("Could not save class note.")

    def _toggle_note_done(self, note: dict[str, Any]) -> None:
        try:
            database.set_class_note_done(
                int(note["id"]), not bool(note.get("is_done"))
            )
            self._mark_pages_dirty("Add/Edit Schedule")
            self._refresh_notes()
            self._page_dirty.discard("Add/Edit Schedule")
        except Exception:
            LOGGER.exception("Could not update note status.")
            self._show_error("Could not update note status.")

    def _delete_note(self, note_id: int) -> None:
        if not self._confirm("Delete this note?"):
            return
        try:
            database.delete_class_note(note_id)
            self._mark_pages_dirty("Add/Edit Schedule")
            self._refresh_notes()
            self._page_dirty.discard("Add/Edit Schedule")
        except Exception:
            LOGGER.exception("Could not delete note.")
            self._show_error("Could not delete note.")

    def _quick_convert_note(self, note: dict[str, Any], category: str) -> None:
        if note.get("converted_task_id"):
            return
        try:
            database.convert_note_to_task(int(note["id"]), category)
            self.refresh_all()
            self._auto_recalculate()
        except Exception as exc:
            LOGGER.exception("Could not convert class note.")
            self._show_error(str(exc))

    def _calendar_selected(self, _event: object = None) -> None:
        try:
            self.selected_day = self.calendar.selection_get()
        except (ValueError, AttributeError):
            self.selected_day = date.today()
        if (
            hasattr(self, "class_recurrence")
            and self.class_recurrence.get() == "One-time (Specific Date)"
        ):
            self.class_no_deadline.set(False)
            self.class_specific_date.set_date(self.selected_day)
            self._toggle_task_deadline()
        self._refresh_day_events()

    def _refresh_calendar(self) -> None:
        if not hasattr(self, "calendar"):
            return
        self.selected_day = self.calendar.selection_get() or date.today()
        self.calendar.calevent_remove("all")
        for task in database.get_tasks():
            if task.get("deadline"):
                due = date.fromisoformat(task["deadline"])
                self.calendar.calevent_create(due, task["category"], task["category"])
        month, year = self.calendar.get_displayed_month()
        month_start = date(year, month, 1)
        days_in_month = month_calendar.monthrange(year, month)[1]
        for item in database.get_weekly_classes(enabled_only=False):
            if item.get("event_date"):
                event_day = date.fromisoformat(item["event_date"])
                if month_start <= event_day < month_start + timedelta(days=days_in_month):
                    category = next(
                        (
                            name
                            for name, event_type in SCHEDULE_CATEGORIES.items()
                            if event_type == item.get("event_type", "class")
                        ),
                        "Class",
                    )
                    self.calendar.calevent_create(event_day, item["course"], category)
            else:
                for offset in range(days_in_month):
                    class_day = month_start + timedelta(days=offset)
                    weekdays = {
                        int(value)
                        for value in (item.get("weekdays") or str(item["weekday"])).split(",")
                        if value
                    }
                    if class_day.weekday() in weekdays:
                        category = next(
                            (
                                name
                                for name, event_type in SCHEDULE_CATEGORIES.items()
                                if event_type == item.get("event_type", "class")
                            ),
                            "Class",
                        )
                        self.calendar.calevent_create(class_day, item["course"], category)
        for category, (background, _foreground, color) in CATEGORY_COLORS.items():
            try:
                self.calendar.tag_config(
                    category, background=background, foreground=color
                )
            except Exception:
                LOGGER.debug("Calendar category styling unavailable for %s.", category)
        self._refresh_day_events()

    def _refresh_weekly_routine(self) -> None:
        if not hasattr(self, "weekly_grid"):
            return
        if getattr(self, "_weekly_refresh_in_progress", False):
            return
        self._weekly_refresh_in_progress = True
        try:
            self._render_weekly_routine()
        finally:
            self._weekly_refresh_in_progress = False

    def _render_weekly_routine(self) -> None:
        selected = self.routine_week_date.get_date()
        week_start = selected - timedelta(days=(selected.weekday() - 5) % 7)
        days = [week_start + timedelta(days=offset) for offset in range(7)]
        events_by_day: list[list[dict[str, Any]]] = []
        self._scrollable_frames = [
            (page_name, frame)
            for page_name, frame in self._scrollable_frames
            if page_name != "Weekly Routine"
        ]

        for day in days:
            events: list[dict[str, Any]] = []
            history_by_class_id = database.get_class_history_statuses(day)
            for item in database.get_classes_for_day(day):
                events.append(
                    {
                        **item,
                        "record_type": "class",
                        "history_status": history_by_class_id.get(int(item["id"])),
                        "title": item["course"],
                        "start": item["start_time"],
                        "end": item["end_time"],
                    }
                )
            for item in database.get_schedules(day, include_done=True):
                start = datetime.fromisoformat(item["start_time"]).strftime("%H:%M")
                end = datetime.fromisoformat(item["end_time"]).strftime("%H:%M")
                events.append(
                    {
                        **item,
                        "record_type": "schedule",
                        "title": (
                            item.get("title")
                            or item.get("class_course")
                            or "Study block"
                        ),
                        "teacher": item.get("teacher") or item.get("task_teacher"),
                        "course": item.get("task_course"),
                        "description": item.get("task_description") or "",
                        "start": start,
                        "end": end,
                    }
                )
            events.sort(key=lambda event: (event["start"], event["end"]))
            events_by_day.append(events)

        columns = [
            {"start": start, "end": end, "label": label}
            for start, end, label in LIFE_TIME_BLOCKS
        ]
        slot_columns = list(range(len(LIFE_TIME_BLOCKS)))

        for child in self.weekly_grid.winfo_children():
            child.destroy()

        canvas_width = self.weekly_canvas.winfo_width()
        if canvas_width <= 1:
            canvas_width = max(320, self.root.winfo_width() - 252)
        available_width = max(320, canvas_width)
        column_width = max(
            1,
            (available_width - 95 - (len(columns) + 1) * 4) / len(columns),
        )
        grid_width = int(available_width)
        self.weekly_canvas.itemconfigure(
            self._weekly_grid_window,
            width=grid_width,
        )
        self.weekly_grid.grid_columnconfigure(0, weight=0, minsize=95)
        ctk.CTkLabel(
            self.weekly_grid,
            text="DAY",
            font=ctk.CTkFont(size=10, weight="bold"),
            text_color=("gray45", "gray65"),
        ).grid(row=0, column=0, sticky="nsew", padx=2, pady=2)
        for index, column in enumerate(columns, start=1):
            self.weekly_grid.grid_columnconfigure(
                index,
                weight=1,
                uniform="slot",
                minsize=0,
            )
            ctk.CTkLabel(
                self.weekly_grid,
                text=column["label"],
                font=ctk.CTkFont(size=9, weight="bold"),
                text_color=("gray45", "gray65"),
                height=36,
                wraplength=95,
                justify="center",
            ).grid(row=0, column=index, sticky="nsew", padx=2, pady=2)

        for day_index, (day, events) in enumerate(zip(days, events_by_day), start=1):
            day_name = day.strftime("%A")
            accent = WEEKDAY_COLORS[day_name]
            ctk.CTkLabel(
                self.weekly_grid,
                text=f"▣ {day_name.upper()}\n{day.strftime('%b %d')}",
                width=95,
                height=42,
                corner_radius=8,
                fg_color=accent,
                text_color="#FFFFFF",
                font=ctk.CTkFont(size=10, weight="bold"),
                justify="left",
                anchor="w",
                padx=0,
            ).grid(
                row=day_index,
                column=0,
                sticky="nsew",
                padx=2,
                pady=2,
            )

            positioned: list[dict[str, Any]] = []
            for event in events:
                start_column, span, show_time = self._routine_event_position(
                    event, slot_columns, None, None, None
                )
                positioned.append(
                    {
                        "event": event,
                        "start": start_column,
                        "end": start_column + span,
                        "show_time": show_time,
                    }
                )
            positioned.sort(key=lambda item: (item["start"], item["event"]["start"]))

            groups: list[dict[str, Any]] = []
            for item in positioned:
                if groups and item["start"] < groups[-1]["end"]:
                    groups[-1]["end"] = max(groups[-1]["end"], item["end"])
                    groups[-1]["items"].append(item)
                else:
                    groups.append(
                        {
                            "start": item["start"],
                            "end": item["end"],
                            "items": [item],
                        }
                    )

            self.weekly_grid.grid_rowconfigure(
                day_index, weight=0, minsize=68
            )
            occupied: set[int] = set()
            for group in groups:
                start_column = group["start"]
                span = group["end"] - start_column
                occupied.update(range(start_column, group["end"]))
                container = ctk.CTkFrame(
                    self.weekly_grid,
                    fg_color="transparent",
                    corner_radius=0,
                )
                container.grid(
                    row=day_index,
                    column=start_column + 1,
                    columnspan=span,
                    sticky="nsew",
                    padx=2,
                    pady=1,
                )
                container.grid_columnconfigure(0, weight=1)
                for event_index, positioned_event in enumerate(group["items"]):
                    event = positioned_event["event"]
                    category = event.get("category") or EVENT_TYPE_CATEGORIES.get(
                        str(event.get("event_type", "class")),
                        "Class / Academic",
                    )
                    category_background, category_dark_background, category_accent = (
                        CATEGORY_COLORS.get(category, CATEGORY_COLORS["Class"])
                    )
                    tile_background = (
                        category_background,
                        category_dark_background,
                    )
                    display_width = max(1, column_width * span - 16)
                    subtitle_parts = [
                        str(value)
                        for value in (event.get("teacher"), event.get("location"))
                        if value
                    ]
                    if not subtitle_parts and event.get("all_day"):
                        subtitle_parts.append("All day / Flexible")
                    subtitle_detail = " · ".join(subtitle_parts)
                    time_text = (
                        f"{database.format_time_12h(event['start'])}–"
                        f"{database.format_time_12h(event['end'])}"
                    )
                    subtitle = (
                        f"{time_text} · {subtitle_detail}"
                        if subtitle_detail
                        else time_text
                    )
                    tile = ctk.CTkFrame(
                        container,
                        corner_radius=6,
                        fg_color=tile_background,
                        border_width=1,
                        border_color=category_accent,
                    )
                    tile.grid(
                        row=event_index,
                        column=0,
                        sticky="nsew",
                        padx=1,
                        pady=1,
                    )
                    container.grid_rowconfigure(event_index, weight=0)
                    tile.grid_columnconfigure(0, weight=1)
                    open_event = lambda _event, selected=event, selected_day=day: (
                        self._open_routine_event(selected, selected_day)
                    )
                    header = ctk.CTkFrame(tile, fg_color="transparent")
                    header.grid(
                        row=0,
                        column=0,
                        sticky="ew",
                        padx=5,
                        pady=(1, 0),
                    )
                    header.grid_columnconfigure(0, weight=1)
                    title_label = ctk.CTkLabel(
                        header,
                        text=self._truncate_routine_subtitle(
                            str(event["title"]),
                            max(6, int(max(36, display_width - 52) / 5.2)),
                        ),
                        anchor="w",
                        height=16,
                        wraplength=0,
                        text_color=(category_accent, category_accent),
                        font=ctk.CTkFont(size=9, weight="bold"),
                    )
                    title_label.grid(row=0, column=0, sticky="ew")
                    recurrence_badge = _schedule_recurrence_badge(event)
                    if recurrence_badge:
                        ctk.CTkLabel(
                            header,
                            text=recurrence_badge,
                            text_color=(category_accent, category_accent),
                            font=ctk.CTkFont(size=7, weight="bold"),
                        ).grid(row=0, column=1, padx=(2, 0))
                    completion_marker = self._routine_completion_marker(event)
                    if completion_marker is not None:
                        marker_text, marker_color = completion_marker
                        ctk.CTkLabel(
                            header,
                            text=marker_text,
                            text_color=marker_color,
                            font=ctk.CTkFont(size=10, weight="bold"),
                        ).grid(
                            row=0,
                            column=2 if recurrence_badge else 1,
                            padx=(3, 3),
                        )
                    delete_button = ctk.CTkButton(
                        header,
                        text="×",
                        width=16,
                        height=16,
                        corner_radius=6,
                        fg_color="#a83c46",
                        hover_color="#812c34",
                        cursor="hand2",
                        command=lambda selected=event: self._delete_routine_event(
                            selected
                        ),
                    )
                    delete_button.grid(
                        row=0,
                        column=3 if recurrence_badge else 2,
                        padx=(2, 0),
                    )
                    subtitle_label = ctk.CTkLabel(
                        tile,
                        text=subtitle,
                        anchor="w",
                        justify="left",
                        height=28,
                        wraplength=max(70, int(display_width - 10)),
                        text_color=("gray45", "gray65"),
                        font=ctk.CTkFont(size=8),
                    )
                    subtitle_label.grid(
                        row=1,
                        column=0,
                        sticky="ew",
                        padx=(5, 5),
                        pady=(3, 4),
                    )

                    def set_tile_hover(
                        active: bool,
                        selected_tile: Any = tile,
                        selected_accent: str = category_accent,
                        selected_background: tuple[str, str] = tile_background,
                    ) -> None:
                        selected_tile.configure(
                            fg_color=("#EEF5FF", "#27384F")
                            if active
                            else selected_background,
                            border_color=("#7DADE3", "#7DADE3")
                            if active
                            else selected_accent,
                        )

                    def bind_routine_click(widget: Any) -> None:
                        if isinstance(widget, ctk.CTkButton):
                            return
                        widget.configure(cursor="hand2")
                        widget.bind("<Button-1>", open_event)
                        widget.bind(
                            "<Enter>",
                            lambda _event, hover=set_tile_hover: hover(True),
                        )
                        widget.bind(
                            "<Leave>",
                            lambda _event, hover=set_tile_hover: hover(False),
                        )
                        for child in widget.winfo_children():
                            bind_routine_click(child)

                    bind_routine_click(tile)

            for column_index, column in enumerate(columns):
                if column_index in occupied:
                    continue
                start_time, end_time = self._routine_empty_slot(
                    column, column_index, slot_columns
                )
                ctk.CTkButton(
                    self.weekly_grid,
                    text="+",
                    height=28,
                    corner_radius=8,
                    fg_color=CARD_SURFACE,
                    hover_color=("#e8f1ff", "#29394f"),
                    border_width=1,
                    border_color=("#e3e8ef", "#334155"),
                    text_color=("gray45", "gray65"),
                    command=lambda selected_day=day, start=start_time, end=end_time: (
                        self._edit_class(None, selected_day, start, end)
                    ),
                ).grid(
                    row=day_index,
                    column=column_index + 1,
                    sticky="nsew",
                    padx=2,
                    pady=3,
                )

        self._page_dirty.discard("Weekly Routine")
        self.root.update_idletasks()
        self._update_weekly_scrollregion()
        if self._weekly_resize_after is not None:
            self.root.after_cancel(self._weekly_resize_after)
            self._weekly_resize_after = None
        self._weekly_grid_width = self.weekly_canvas.winfo_width()

    @staticmethod
    def _routine_completion_marker(
        event: dict[str, Any],
        now: datetime | None = None,
    ) -> tuple[str, str] | None:
        if event.get("record_type") == "class":
            status = str(event.get("history_status") or "").casefold()
            if status in {"done", "completed"}:
                return "✓", "#16A34A"
            if status == "incomplete":
                return "✗", "#DC2626"
            return None
        if event.get("record_type") != "schedule" or event.get("task_id") is None:
            return None
        if str(event.get("task_status") or "").casefold() in {"done", "completed"}:
            return "✓", "#16A34A"
        if str(event.get("checkin_status") or "").casefold() == "incomplete":
            return "✗", "#DC2626"
        try:
            end_time = datetime.fromisoformat(str(event["end_time"]))
        except (KeyError, TypeError, ValueError):
            return None
        if now is None:
            now = datetime.now(end_time.tzinfo) if end_time.tzinfo else datetime.now()
        elif end_time.tzinfo is not None and now.tzinfo is None:
            now = now.replace(tzinfo=end_time.tzinfo)
        elif end_time.tzinfo is None and now.tzinfo is not None:
            now = now.replace(tzinfo=None)
        if end_time <= now:
            return "✗", "#DC2626"
        return None

    @staticmethod
    def _routine_event_position(
        event: dict[str, Any],
        slot_columns: list[int],
        flexible_index: int | None,
        morning_index: int | None,
        evening_index: int | None,
    ) -> tuple[int, int, bool]:
        del flexible_index, morning_index, evening_index
        start = event["start"]
        start_minute = StudyPlannerApp._minute_of_day(start)
        block_index = next(
            (
                index
                for index, (block_start, block_end, _label) in enumerate(
                    LIFE_TIME_BLOCKS
                )
                if StudyPlannerApp._minute_of_day(block_start)
                <= start_minute
                < StudyPlannerApp._minute_of_day(block_end)
            ),
            0 if start_minute < 360 else len(LIFE_TIME_BLOCKS) - 1,
        )
        return slot_columns[block_index], 1, True

    @staticmethod
    def _routine_empty_slot(
        column: dict[str, str],
        column_index: int,
        slot_columns: list[int],
    ) -> tuple[str, str]:
        del column, slot_columns
        start, end, _label = LIFE_TIME_BLOCKS[column_index]
        start_minute = StudyPlannerApp._minute_of_day(start)
        end_minute = min(start_minute + 30, StudyPlannerApp._minute_of_day(end))
        end_text = (
            "23:59"
            if end_minute == 24 * 60
            else f"{end_minute // 60:02d}:{end_minute % 60:02d}"
        )
        return start, end_text

    @staticmethod
    def _truncate_routine_subtitle(text: str, max_characters: int) -> str:
        if len(text) <= max_characters:
            return text
        return text[: max_characters - 1].rstrip() + "…"

    @staticmethod
    def _minute_of_day(value: str) -> int:
        if value == "24:00":
            return 24 * 60
        clock = datetime.strptime(value, "%H:%M").time()
        return clock.hour * 60 + clock.minute

    def _open_routine_event(self, event: dict[str, Any], day: date) -> None:
        self._edit_class(event, day)

    def _delete_routine_event(self, event: dict[str, Any]) -> None:
        title = str(event.get("title") or event.get("course") or "scheduled item")
        if not self._confirm(f"Delete {title} from routine?"):
            return
        try:
            if event["record_type"] == "class":
                database.delete_weekly_class(int(event["id"]))
            elif event.get("task_id") is not None:
                database.delete_task(int(event["task_id"]))
            else:
                database.delete_schedule(int(event["id"]))
            self.refresh_all()
        except ValueError as exc:
            self._show_error(str(exc))
        except Exception:
            LOGGER.exception("Could not delete routine item.")
            self._show_error("Could not delete routine item.")

    def _refresh_day_events(self) -> None:
        if not hasattr(self, "day_events_list"):
            return
        self.day_events_header.configure(
            text=self.selected_day.strftime("%A, %B %d")
        )
        for child in self.day_events_list.winfo_children():
            child.destroy()
        events = database.get_day_events(self.selected_day)
        if not events:
            ctk.CTkLabel(
                self.day_events_list, text="Nothing scheduled for this date.",
                text_color=("gray45", "gray65"),
                fg_color=CARD_SURFACE,
            ).pack(anchor="w", padx=7, pady=8)
        for event in events:
            row = ctk.CTkFrame(
                self.day_events_list,
                fg_color=CARD_SURFACE,
            )
            row.pack(fill="x", padx=4, pady=3)
            category = event.get("category", "Study")
            create_badge(row, category, category).pack(side="left", padx=(0, 8))
            if event.get("due_date"):
                due_date = date.fromisoformat(event["due_date"]).strftime("%b %d, %Y")
                create_badge(row, f"Due: {due_date}", "Assignment").pack(
                    side="left", padx=(0, 8)
                )
            details = ctk.CTkFrame(
                row,
                fg_color=("#F8FAFC", "#1E293B"),
            )
            details.pack(side="left", fill="x", expand=True)
            ctk.CTkLabel(
                details, text=event["title"], anchor="w",
                font=ctk.CTkFont(size=12, weight="bold"),
                fg_color=CARD_SURFACE,
            ).pack(anchor="w")
            summary = " · ".join(value for value in (event["time"], event["detail"]) if value)
            if summary:
                ctk.CTkLabel(
                    details, text=summary, anchor="w",
                    text_color=("gray45", "gray65"), font=ctk.CTkFont(size=10),
                    fg_color=CARD_SURFACE,
                ).pack(anchor="w")
    def _refresh_note_targets(
        self,
        all_classes: list[dict[str, Any]] | None = None,
        tasks: list[dict[str, Any]] | None = None,
    ) -> None:
        if not hasattr(self, "note_class"):
            return
        if all_classes is None:
            all_classes = database.get_weekly_classes(enabled_only=False)
        if tasks is None:
            tasks = database.get_tasks(include_done=True)
        target_labels: list[str] = []
        self._note_targets = {}
        for item in all_classes:
            recurrence = database.normalize_recurrence(item.get("recurrence"))
            if item.get("event_date"):
                period = item["event_date"]
            elif recurrence == "daily":
                period = "Daily"
            elif recurrence == "custom_days":
                period = ", ".join(
                    database.DAY_NAMES[int(value)][:3]
                    for value in (item.get("weekdays") or "").split(",")
                    if value
                )
            else:
                period = database.DAY_NAMES[item["weekday"]][:3]
            label = f"{item['course']} · {period}"
            if label in self._note_targets:
                label = f"{label} · {item['id']}"
            target_labels.append(label)
            self._note_targets[label] = ("class", int(item["id"]))
        for task in tasks:
            period = task.get("deadline") or "Flexible"
            label = f"{task['title']} · {period}"
            if label in self._note_targets:
                label = f"{label} · {task['id']}"
            target_labels.append(label)
            self._note_targets[label] = ("task", int(task["id"]))
        values = ["General"] + target_labels
        self.note_class.configure(values=values)
        if self.note_class.get() not in values:
            self.note_class.set("General")

    def _refresh_classes(self) -> None:
        if not hasattr(self, "class_list"):
            return
        for child in self.class_list.winfo_children():
            child.destroy()
        all_classes = database.get_weekly_classes(enabled_only=False)
        tasks = database.get_tasks(include_done=True)
        schedules = database.get_schedules()
        self._refresh_note_targets(all_classes, tasks)

        class_items = [
            {**item, "record_type": "class", "title": item["course"]}
            for item in all_classes
        ]
        schedules_by_task: dict[int, list[dict[str, Any]]] = {}
        schedule_items = []
        for schedule in schedules:
            if schedule.get("task_id") is not None:
                schedules_by_task.setdefault(int(schedule["task_id"]), []).append(schedule)
            elif schedule.get("class_id") is None:
                schedule_items.append(
                    {**schedule, "record_type": "schedule", "all_day": False}
                )
        task_items = [
            {
                **task,
                "record_type": "task",
                "all_day": True,
                "schedule_blocks": schedules_by_task.get(int(task["id"]), []),
            }
            for task in tasks
        ]

        def category_for(item: dict[str, Any]) -> str:
            if item["record_type"] == "class":
                return next(
                    (
                        name
                        for name, event_type in SCHEDULE_CATEGORIES.items()
                        if event_type == item.get("event_type", "class")
                    ),
                    "Class / Academic",
                )
            return _canonical_category(
                str(item.get("category") or "Study / Reading")
            )

        def filter_group(item: dict[str, Any]) -> str:
            category = category_for(item)
            return {
                "Class / Academic": "Class",
                "Assignment / Deadline": "Assignment",
                "Study / Reading": "Study",
                "Work / Project": "Project",
                "Gaming / Entertainment": "Gaming",
                "Outing / Hangout": "Outing",
                "Fitness / Health": "Fitness",
                "Personal / Daily Habit": "Personal",
            }.get(category, category)

        visible_items = class_items + task_items + schedule_items
        if self._class_filter != "All":
            visible_items = [
                item for item in visible_items
                if filter_group(item) == self._class_filter
            ]
        search_text = (
            self.all_tasks_search.get().strip().casefold()
            if hasattr(self, "all_tasks_search")
            else ""
        )
        if search_text:
            visible_items = [
                item for item in visible_items
                if search_text in " ".join(
                    str(item.get(key) or "")
                    for key in ("title", "course", "teacher", "location", "description", "category")
                ).casefold()
            ]
        if hasattr(self, "class_filter_buttons"):
            for label, button in self.class_filter_buttons.items():
                active = label == self._class_filter
                button.configure(
                    fg_color=("#e8f1ff", "#1a3654") if active else ("gray84", "gray22"),
                    text_color=("#215b9a", "#9ac9ff") if active else ("gray25", "gray80"),
                )
        if not visible_items:
            ctk.CTkLabel(
                self.class_list,
                text="No saved items match this filter.",
                text_color=("gray45", "gray65"),
                fg_color=self.page_background,
            ).pack(anchor="w", padx=12, pady=16)

        for item in visible_items:
            row = create_card(self.class_list)
            row.pack(fill="x", padx=3, pady=4)
            row.grid_columnconfigure(0, weight=1)
            main = ctk.CTkFrame(row, fg_color=CARD_SURFACE)
            main.grid(row=0, column=0, sticky="ew", padx=(11, 5), pady=8)
            main.grid_columnconfigure(0, weight=1)
            category = category_for(item)
            title_text = str(item.get("title") or "Scheduled item")
            if item["record_type"] == "task":
                blocks = item.get("schedule_blocks", [])
                if item.get("deadline"):
                    due = date.fromisoformat(item["deadline"]).strftime("%b %d, %Y")
                    date_text = f"Due: {due}"
                    if blocks:
                        first = blocks[0]
                        date_text += (
                            f"  ·  Planned {datetime.fromisoformat(first['start_time']).strftime('%a, %b %d')} "
                            f"{_schedule_display_time(first['start_time'])} – "
                            f"{_schedule_display_time(first['end_time'])}"
                        )
                elif blocks:
                    first = blocks[0]
                    date_text = (
                        f"{datetime.fromisoformat(first['start_time']).strftime('%a, %b %d, %Y')}  ·  "
                        f"{_schedule_display_time(first['start_time'])} – "
                        f"{_schedule_display_time(first['end_time'])}"
                    )
                    if len(blocks) > 1:
                        date_text += f"  ·  +{len(blocks) - 1} more block(s)"
                else:
                    date_text = "Flexible time · No date set"
            elif item["record_type"] == "schedule":
                start = datetime.fromisoformat(item["start_time"])
                date_text = (
                    f"{start.strftime('%a, %b %d, %Y')}  ·  "
                    f"{_schedule_display_time(item['start_time'])} – "
                    f"{_schedule_display_time(item['end_time'])}"
                )
            else:
                if item.get("event_date"):
                    date_text = date.fromisoformat(item["event_date"]).strftime("%a, %b %d, %Y")
                else:
                    recurrence = database.normalize_recurrence(
                        item.get("recurrence")
                    )
                    if recurrence == "daily":
                        date_text = "Daily"
                    elif recurrence == "custom_days":
                        date_text = " / ".join(
                            database.DAY_NAMES[int(value)][:3]
                            for value in (item.get("weekdays") or "").split(",")
                            if value
                        )
                    else:
                        date_text = database.DAY_NAMES[int(item["weekday"])][:3]
                if item.get("all_day"):
                    date_text += "  ·  All-day / Flexible"
                else:
                    date_text += (
                        f"  ·  {_schedule_display_time(item['start_time'])} – "
                        f"{_schedule_display_time(item['end_time'])}"
                    )

            title_row = ctk.CTkFrame(main, fg_color=CARD_SURFACE)
            title_row.grid(row=0, column=0, sticky="ew")
            title_row.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(
                title_row,
                text=title_text,
                anchor="w",
                font=ctk.CTkFont(size=13, weight="bold", overstrike=item.get("status") == "Done"),
                fg_color=CARD_SURFACE,
            ).grid(row=0, column=0, sticky="w")
            create_badge(title_row, category, category).grid(row=0, column=1, padx=4)
            recurrence_badge = _schedule_recurrence_badge(item)
            if recurrence_badge:
                create_badge(
                    title_row,
                    recurrence_badge,
                    category,
                ).grid(row=0, column=2, padx=4)
            if item.get("is_fixed_class"):
                status_badge = ctk.CTkLabel(
                    title_row,
                    text="FIXED",
                    corner_radius=7,
                    fg_color=("#dcecff", "#183c62"),
                    text_color=("#315e91", "#a9cefa"),
                    font=ctk.CTkFont(size=9, weight="bold"),
                    padx=7,
                    pady=3,
                )
            elif item.get("status") == "Done":
                status_badge = ctk.CTkLabel(
                    title_row,
                    text="DONE",
                    corner_radius=7,
                    fg_color=("#e6f4ed", "#214d37"),
                    text_color=("#39936b", "#ffffff"),
                    font=ctk.CTkFont(size=9, weight="bold"),
                    padx=7,
                    pady=3,
                )
            elif str(item.get("status") or "").casefold() == "incomplete":
                status_badge = ctk.CTkLabel(
                    title_row,
                    text="INCOMPLETE",
                    corner_radius=7,
                    fg_color=("#fee2e2", "#572b30"),
                    text_color=("#DC2626", "#fecaca"),
                    font=ctk.CTkFont(size=9, weight="bold"),
                    padx=7,
                    pady=3,
                )
            else:
                status_badge = create_priority_badge(
                    title_row, item.get("priority", "Medium")
                )
            status_badge.grid(
                row=0,
                column=3 if recurrence_badge else 2,
                padx=4,
            )
            date_row = ctk.CTkFrame(main, fg_color=CARD_SURFACE)
            date_row.grid(row=1, column=0, sticky="w", pady=(3, 0))
            if (
                item["record_type"] == "task"
                and category == "Assignment / Deadline"
                and item.get("deadline")
            ):
                due_date = date.fromisoformat(item["deadline"]).strftime("%b %d, %Y")
                create_badge(date_row, f"Due: {due_date}", "Assignment").pack(
                    side="left", padx=(0, 6)
                )
                if item.get("schedule_blocks"):
                    ctk.CTkLabel(
                        date_row,
                        text=date_text.partition("·")[2].strip(),
                        anchor="w",
                        text_color=("gray45", "gray65"),
                        font=ctk.CTkFont(size=11),
                        fg_color=CARD_SURFACE,
                    ).pack(side="left")
            else:
                ctk.CTkLabel(
                    date_row,
                    text=date_text,
                    anchor="w",
                    text_color=("gray45", "gray65"),
                    font=ctk.CTkFont(size=11),
                    fg_color=CARD_SURFACE,
                ).pack(side="left")
            detail_values = [
                str(item.get("teacher") or ""),
                str(item.get("location") or ""),
                str(item.get("course") or ""),
                str(item.get("description") or ""),
            ]
            if item["record_type"] == "class":
                detail_values = [
                    str(item.get("teacher") or ""),
                    str(item.get("location") or ""),
                    str(item.get("description") or ""),
                ]
            detail = " · ".join(value for value in detail_values if value)
            if detail:
                ctk.CTkLabel(
                    main,
                    text=detail,
                    anchor="w",
                    text_color=("gray48", "gray62"),
                    font=ctk.CTkFont(size=10),
                    fg_color=CARD_SURFACE,
                ).grid(row=2, column=0, sticky="w", pady=(2, 0))

            if item["record_type"] == "task":
                edit_command = lambda selected=item: self._edit_class(selected)
                delete_command = lambda identifier=item["id"]: self._delete_task(identifier)
            elif item["record_type"] == "schedule":
                edit_command = lambda selected=item: self._edit_class(selected)
                delete_command = lambda identifier=item["id"]: self._delete_manager_schedule(identifier)
            else:
                edit_command = lambda selected=item: self._edit_class(selected)
                delete_command = lambda identifier=item["id"]: self._delete_class(identifier)
            actions = ctk.CTkFrame(row, fg_color=CARD_SURFACE)
            actions.grid(row=0, column=1, rowspan=3, sticky="e", padx=10, pady=7)
            if item["record_type"] == "task":
                ctk.CTkButton(
                    actions,
                    text="Reopen" if item.get("status") == "Done" else "Complete",
                    width=78,
                    height=29,
                    command=lambda selected=item: self._toggle_task(selected),
                ).pack(side="left", padx=3)
            ctk.CTkButton(
                actions,
                text="✎ Edit",
                width=78,
                height=29,
                fg_color="transparent",
                border_width=1,
                text_color=("gray25", "gray80"),
                command=edit_command,
                state="disabled" if item.get("is_fixed_class") else "normal",
            ).pack(side="left", padx=3)
            if not item.get("is_fixed_class"):
                edit_binding = lambda _event, selected=item: self._edit_class(selected)

                def bind_item(widget: Any) -> None:
                    if isinstance(widget, ctk.CTkButton):
                        return
                    widget.bind("<Button-1>", edit_binding)
                    for child in widget.winfo_children():
                        bind_item(child)

                bind_item(row)
            ctk.CTkButton(
                actions,
                text="🗑 Delete",
                width=88,
                height=29,
                fg_color="#a83c46",
                hover_color="#812c34",
                command=delete_command,
                state="disabled" if item.get("is_fixed_class") else "normal",
            ).pack(side="left", padx=3)
        self._page_dirty.discard("All Tasks")

    def _set_class_filter(self, value: str) -> None:
        if value not in (
            "All",
            "Class",
            "Assignment",
            "Study",
            "Project",
            "Gaming",
            "Outing",
            "Fitness",
            "Personal",
        ):
            raise ValueError(f"Unknown task filter: {value}")
        self._class_filter = value
        self._refresh_classes()

    def _refresh_notes(self) -> None:
        if not hasattr(self, "notes_list"):
            return
        for child in self.notes_list.winfo_children():
            child.destroy()
        notes = database.get_class_notes()
        if not notes:
            ctk.CTkLabel(
                self.notes_list,
                text="Notes and checklist items can attach to any scheduled item.",
                text_color=("gray45", "gray65"),
                fg_color=CARD_SURFACE,
            ).pack(anchor="w", padx=7, pady=7)
        for note in notes:
            row = ctk.CTkFrame(
                self.notes_list,
                fg_color=CARD_SURFACE,
            )
            row.pack(fill="x", padx=4, pady=3)
            description = f"{note.get('course') or 'General'} · {note['note']}"
            ctk.CTkLabel(
                row,
                text=description,
                anchor="w",
                wraplength=300,
                text_color=("gray55", "gray65") if note.get("is_done") else None,
                fg_color=CARD_SURFACE,
            ).pack(
                side="left", fill="x", expand=True, padx=5
            )
            ctk.CTkButton(
                row,
                text="✓" if note.get("is_done") else "○",
                width=27,
                height=25,
                fg_color="transparent",
                text_color=("#378259", "#78c49a") if note.get("is_done") else ("gray45", "gray65"),
                command=lambda selected=note: self._toggle_note_done(selected),
            ).pack(side="right", padx=1)
            ctk.CTkButton(
                row,
                text="🗑",
                width=27,
                height=25,
                fg_color="transparent",
                text_color=("#a83c46", "#e6858d"),
                command=lambda identifier=int(note["id"]): self._delete_note(identifier),
            ).pack(side="right", padx=1)
            if not note.get("converted_task_id"):
                ctk.CTkButton(
                    row, text="Assignment", width=82, height=27,
                    command=lambda selected=note: self._quick_convert_note(
                        selected, "Assignment"
                    ),
                ).pack(side="right", padx=3)
                ctk.CTkButton(
                    row, text="CT", width=43, height=27,
                    command=lambda selected=note: self._quick_convert_note(
                        selected, "Class Test (CT)"
                    ),
                ).pack(side="right", padx=3)
            else:
                ctk.CTkLabel(
                    row,
                    text="Added",
                    text_color=("#378259", "#78c49a"),
                    fg_color=CARD_SURFACE,
                ).pack(side="right", padx=8)
    def generate_schedule(self, automatic: bool = False) -> None:
        try:
            plan_day = self.schedule_date.get_date()
            start_text = self.study_start.get().strip()
            end_text = self.study_end.get().strip()
        except Exception as exc:
            self._show_error(str(exc))
            return
        self._schedule_revision += 1
        revision = self._schedule_revision
        self.generate_button.configure(state="disabled")
        self.schedule_status.configure(text="Finding free study windows…")
        manual_items = [
            item for item in database.get_schedules(plan_day) if item.get("is_manual")
        ]
        scheduled_task_ids = {
            int(item["task_id"]) for item in manual_items if item.get("task_id") is not None
        }
        tasks = [
            task for task in database.get_tasks(include_done=False)
            if int(task["id"]) not in scheduled_task_ids
        ]
        blocks = database.get_class_blocks(plan_day)
        blocks.extend(
            {
                "title": item.get("title") or "Manual study block",
                "start_time": item["start_time"],
                "end_time": item["end_time"],
            }
            for item in manual_items
        )
        future = self.executor.submit(
            self._make_and_store_schedule,
            start_text,
            end_text,
            tasks,
            plan_day,
            blocks,
            revision,
        )
        future.add_done_callback(
            lambda result: self._schedule_complete(result, revision, automatic)
        )

    def _make_and_store_schedule(
        self,
        start: str,
        end: str,
        tasks: list[dict[str, Any]],
        day: date,
        blocks: list[dict[str, Any]],
        revision: int,
    ) -> list[dict[str, Any]]:
        plan = ai_planner.generate_schedule(
            start, end, tasks, day=day, class_blocks=blocks, use_ai=True
        )
        with self._schedule_lock:
            if revision == self._schedule_revision and not self._closing:
                database.replace_schedule_for_day(day, plan)
        return plan

    def _schedule_complete(
        self, future: Future[list[dict[str, Any]]], revision: int, automatic: bool
    ) -> None:
        def finish() -> None:
            if revision != self._schedule_revision:
                return
            self.generate_button.configure(state="normal")
            try:
                plan = future.result()
                description = f"{len(plan)} focused block(s) planned."
                self.schedule_status.configure(text=description)
                self.refresh_all()
            except Exception as exc:
                LOGGER.exception("Schedule generation failed.")
                self.schedule_status.configure(text="Could not create schedule.")
                if not automatic:
                    self._show_error(str(exc))

        self._run_on_ui_thread(finish)

    def _refresh_schedule(self) -> None:
        if not hasattr(self, "schedule_list"):
            return
        for child in self.schedule_list.winfo_children():
            child.destroy()
        day = self.schedule_date.get_date()
        items = database.get_schedules(day)
        if not items:
            ctk.CTkLabel(
                self.schedule_list,
                text="No planned blocks yet. Generate a plan around your routine.",
                text_color=("gray45", "gray65"),
                fg_color=self.page_background,
            ).pack(anchor="w", padx=10, pady=20)
        for index, item in enumerate(items):
            card = create_card(self.schedule_list)
            card.pack(fill="x", padx=2, pady=5)
            card.grid_columnconfigure(0, weight=1)
            title = item["title"] or "Study block"
            ctk.CTkLabel(
                card, text=title, font=ctk.CTkFont(size=14, weight="bold"), anchor="w"
            ).grid(row=0, column=0, padx=13, pady=(10, 2), sticky="w")
            if item.get("category"):
                create_badge(card, item["category"], item["category"]).grid(
                    row=0, column=1, padx=5, pady=8
                )
            start = _TimeInput(
                card,
                datetime.fromisoformat(item["start_time"]).strftime("%H:%M"),
                title="START TIME",
            )
            start.grid(row=0, column=2, padx=4, pady=8)
            ctk.CTkLabel(card, text="to").grid(row=0, column=3, padx=2)
            end = _TimeInput(
                card,
                datetime.fromisoformat(item["end_time"]).strftime("%H:%M"),
                title="END TIME",
            )
            end.grid(row=0, column=4, padx=4)
            ctk.CTkButton(
                card, text="Save time", width=82, height=29,
                command=lambda selected=item, start_entry=start, end_entry=end: self._save_schedule_time(
                    selected, start_entry.get(), end_entry.get()
                ),
            ).grid(row=0, column=5, padx=5)
            ctk.CTkButton(
                card, text="↑", width=34, height=29,
                command=lambda selected=index: self._move_schedule(selected, -1),
            ).grid(row=0, column=6, padx=(5, 2))
            ctk.CTkButton(
                card, text="↓", width=34, height=29,
                command=lambda selected=index: self._move_schedule(selected, 1),
            ).grid(row=0, column=7, padx=(2, 10))
            duration = int(item["estimated_minutes"] or 30)
            ctk.CTkLabel(
                card, text=f"{duration} min · conflict-aware plan",
                text_color=("gray45", "gray65"), anchor="w",
            ).grid(row=1, column=0, columnspan=8, padx=13, pady=(0, 8), sticky="w")
        self._page_dirty.discard("AI Smart Planner")

    def _save_schedule_time(self, item: dict[str, Any], start_text: str, end_text: str) -> None:
        try:
            day = date.fromisoformat(item["start_time"][:10])
            start = datetime.combine(day, datetime.strptime(start_text.strip(), "%H:%M").time())
            end = datetime.combine(day, datetime.strptime(end_text.strip(), "%H:%M").time())
            if end <= start:
                raise ValueError("End time must be after start time.")
            if day == self.schedule_date.get_date():
                window_start = datetime.combine(
                    day, datetime.strptime(self.study_start.get().strip(), "%H:%M").time()
                )
                window_end = datetime.combine(
                    day, datetime.strptime(self.study_end.get().strip(), "%H:%M").time()
                )
                if start < window_start or end > window_end:
                    raise ValueError("Keep the block inside your available study hours.")
            database.update_schedule(int(item["id"]), start.isoformat(), end.isoformat())
            self.refresh_all()
        except ValueError as exc:
            self._show_error(str(exc))
        except Exception:
            LOGGER.exception("Could not adjust schedule block.")
            self._show_error("Could not adjust this schedule block.")

    def _move_schedule(self, index: int, offset: int) -> None:
        items = database.get_schedules(self.schedule_date.get_date())
        target = index + offset
        if not 0 <= target < len(items):
            return
        items[index], items[target] = items[target], items[index]
        try:
            day = self.schedule_date.get_date()
            busy = [
                (datetime.fromisoformat(block["start_time"]), datetime.fromisoformat(block["end_time"]))
                for block in database.get_class_blocks(day)
            ]
            cursor = datetime.fromisoformat(items[0]["start_time"])
            window_end = datetime.combine(
                day, datetime.strptime(self.study_end.get().strip(), "%H:%M").time()
            )
            rebuilt = []
            for item in items:
                duration = max(int(item["estimated_minutes"] or 30), 1)
                while True:
                    end = cursor + timedelta(minutes=duration)
                    conflict = next(
                        ((busy_start, busy_end) for busy_start, busy_end in busy
                         if cursor < busy_end and end > busy_start),
                        None,
                    )
                    if conflict is None:
                        break
                    cursor = conflict[1]
                if end > window_end:
                    raise ValueError("These tasks do not fit in the available study hours.")
                rebuilt.append(
                    {
                        "task_id": item["task_id"],
                        "start_time": cursor.isoformat(timespec="minutes"),
                        "end_time": end.isoformat(timespec="minutes"),
                        "is_manual": bool(item.get("is_manual")),
                    }
                )
                cursor = end
            database.replace_schedule_for_day(day, rebuilt, preserve_manual=False)
            self.refresh_all()
        except Exception:
            LOGGER.exception("Could not reorder schedule blocks.")
            self._show_error("Could not reorder schedule blocks.")

    def save_settings(self) -> None:
        try:
            values: dict[str, str | int] = {}
            limits = {"days": 365, "hours": 23, "minutes": 59}
            for prefix, entries in self.lead_time_entries.items():
                for unit, entry in entries.items():
                    try:
                        value = int(entry.get().strip())
                    except ValueError as exc:
                        raise ValueError(
                            f"{prefix.title()} alert {unit} must be a whole number."
                        ) from exc
                    if not 0 <= value <= limits[unit]:
                        raise ValueError(
                            f"{prefix.title()} alert {unit} must be between 0 and {limits[unit]}."
                        )
                    values[f"{prefix}_lead_{unit}"] = value
            if hasattr(self, "study_start"):
                values["study_start"] = self.study_start.get().strip()
                values["study_end"] = self.study_end.get().strip()
            goal = int(self.goal_entry.get().strip())
            if goal < 1:
                raise ValueError("Study goal must be at least one minute.")
            values["study_goal_minutes"] = goal
            values["display_name"] = self.display_name_entry.get().strip()
            values["appearance"] = self.theme_menu.get()
            values["alarm_sound_path"] = self.alarm_sound_path
            model = self.gemini_model_menu.get().strip()
            if model not in ash_assistant.GOOGLE_GEMINI_MODELS:
                raise ValueError("Choose one of the listed Gemini models.")
            values["gemini_model"] = model
            voice_label = self.assistant_voice_menu.get()
            if voice_label not in ash_assistant.ASSISTANT_VOICE_OPTIONS:
                raise ValueError("Choose one of the listed assistant voices.")
            values["assistant_voice"] = ash_assistant.ASSISTANT_VOICE_OPTIONS[
                voice_label
            ]
            values["elevenlabs_voice_id"] = (
                self.elevenlabs_voice_id_entry.get().strip()
                or ash_assistant.DEFAULT_ELEVENLABS_VOICE_ID
            )
            mic_sensitivity = float(self.mic_sensitivity_slider.get())
            if not 0.5 <= mic_sensitivity <= 2.0:
                raise ValueError("Mic sensitivity must be between 0.5 and 2.0.")
            values["mic_sensitivity"] = f"{mic_sensitivity:.1f}"
            startup_available = _windows_autostart_available()
            start_with_windows = (
                startup_available and bool(self.start_with_windows_var.get())
            )
            previous_start_with_windows = (
                startup_available
                and self.settings.get("start_with_windows", "0") == "1"
            )
            values["start_with_windows"] = int(start_with_windows)
            ash_assistant.save_gemini_api_key(self.gemini_api_key_entry.get())
            ash_assistant.save_groq_stt_key(self.groq_stt_key_entry.get())
            ash_assistant.save_elevenlabs_api_key(
                self.elevenlabs_api_key_entry.get()
            )
            _configure_windows_autostart(start_with_windows)
            try:
                database.set_settings(values)
            except Exception:
                try:
                    _configure_windows_autostart(
                        previous_start_with_windows
                    )
                except Exception:
                    LOGGER.exception(
                        "Could not roll back Windows startup registration."
                    )
                raise
            ash_assistant.configure_microphone_sensitivity(mic_sensitivity)
            self.settings = database.get_settings()
            self._update_hold_to_talk_hint()
            if not self._reload_reminder_jobs():
                return
            self._show_info("Settings saved.")
        except ValueError as exc:
            self._show_error(str(exc))
        except Exception:
            LOGGER.exception("Could not save settings.")
            self._show_error("Settings could not be saved.")

    def _update_hold_to_talk_hint(self) -> None:
        for attribute in ("hold_to_talk_hint", "settings_hold_to_talk_hint"):
            widget = getattr(self, attribute, None)
            if widget is not None:
                widget.configure(text="Hold Right Ctrl to talk")

    def _test_gemini_api_key(self) -> None:
        api_key = self.gemini_api_key_entry.get().strip()
        model = self.gemini_model_menu.get().strip()
        self.gemini_api_key_status.configure(
            text="Testing Gemini API key…",
            text_color=("#64748B", "#94A3B8"),
        )
        future = self.executor.submit(
            ash_assistant.test_google_gemini_api_key,
            api_key,
            model,
        )

        def finish_test(completed: Any) -> None:
            try:
                connected, detail = completed.result()
            except Exception as exc:
                LOGGER.exception("Gemini API key test failed unexpectedly.")
                connected = False
                detail = f"Gemini key test failed ({type(exc).__name__}): {exc}"
            self._run_on_ui_thread(
                lambda: self.gemini_api_key_status.configure(
                    text=detail,
                    text_color=(
                        ("#047857", "#34D399")
                        if connected
                        else ("#B91C1C", "#F87171")
                    ),
                )
            )

        future.add_done_callback(finish_test)

    def _toggle_ash_voice(self) -> None:
        enabled = not self.ash_voice_enabled
        try:
            database.set_settings({"ash_voice_enabled": int(enabled)})
        except Exception:
            LOGGER.exception("Could not save the Ash voice state.")
            self._show_error("Ash voice state could not be saved.")
            return
        self.ash_voice_enabled = enabled
        if enabled:
            self.ash_enabled_flag.set()
        else:
            self.ash_enabled_flag.clear()
        self._update_ash_voice_button()
        if enabled:
            self._set_voice_standby()
        else:
            self._stop_voice_listener()
            self._set_assistant_status("Ash: Off")

    def _start_hold_to_talk_key_listener(self) -> None:
        if sys.platform != "win32" or self._closing:
            return
        current_thread = self._hotkey_thread
        if current_thread is not None and current_thread.is_alive():
            return
        self._hotkey_stop.clear()
        self._hotkey_thread = threading.Thread(
            target=self._hold_to_talk_key_worker,
            name="ash-hold-to-talk-key",
            daemon=True,
        )
        try:
            self._hotkey_thread.start()
        except Exception:
            LOGGER.exception("Could not start the Hold-to-Talk key listener.")

    @staticmethod
    def _windows_key_is_down(key_code: int) -> bool:
        return bool(ctypes.windll.user32.GetAsyncKeyState(key_code) & 0x8000)

    def _configured_hold_key_is_down(self) -> bool:
        return self._windows_key_is_down(VK_RCONTROL)

    def _hold_to_talk_key_worker(self) -> None:
        previous_state = False
        while not self._hotkey_stop.is_set():
            try:
                is_down = self._configured_hold_key_is_down()
                if is_down and not previous_state:
                    self._on_hold_to_talk_pressed()
                elif previous_state and not is_down:
                    self._on_hold_to_talk_released()
                previous_state = is_down
            except Exception:
                LOGGER.exception("Hold-to-Talk key polling failed.")
                previous_state = False
                if self._hotkey_stop.wait(0.5):
                    break
            if self._hotkey_stop.wait(0.02):
                break

    def _on_hold_to_talk_pressed(self) -> None:
        if (
            not self.ash_voice_enabled
            or self._closing
            or self._voice_exit_pending
        ):
            return
        with self._hold_to_talk_lock:
            self._hold_to_talk_started_at = time.monotonic()
            self._hold_to_talk_elapsed = 0.0
            self._hold_to_talk_capture_failed = False
        self._hold_to_talk_down.set()
        request_token = self._next_voice_request_token()
        interrupted_request = self._voice_stop
        interrupted_request.set()
        try:
            ash_assistant.interrupt_speech(interrupted_request)
        except Exception:
            LOGGER.exception("Could not stop Ash for Hold-to-Talk.")
        finally:
            self._voice_stop = threading.Event()
        self._assistant_busy.clear()
        self._assistant_busy.set()

        def show_listening() -> None:
            self._set_assistant_status("Ash: Listening...")
            self._show_assistant_orb("listening")

        self._run_on_ui_thread(show_listening)
        worker = threading.Thread(
            target=self._capture_push_to_talk_command,
            args=(request_token,),
            name="ash-push-to-talk",
            daemon=True,
        )
        self._push_to_talk_thread = worker
        try:
            worker.start()
        except Exception:
            LOGGER.exception("Could not start Ash's Push-to-Talk capture.")
            self._hold_to_talk_capture_failed = True
            self._assistant_busy.clear()
            self._run_on_ui_thread(
                lambda: self._set_assistant_status("Ash: Error")
            )

    def _on_hold_to_talk_released(self) -> None:
        with self._hold_to_talk_lock:
            self._hold_to_talk_elapsed = max(
                0.0,
                time.monotonic() - self._hold_to_talk_started_at,
            )
            elapsed = self._hold_to_talk_elapsed
        self._hold_to_talk_down.clear()
        if elapsed < 0.25 or self._hold_to_talk_capture_failed:
            self._voice_stop.clear()
            self._assistant_busy.clear()

            def hide_short_tap() -> None:
                self._set_assistant_status(
                    "Ash: Standby" if self.ash_voice_enabled else "Ash: Off"
                )
                self._hide_assistant_orb()

            self._run_on_ui_thread(hide_short_tap)
            return
        self._voice_stop.clear()
        self._run_on_ui_thread(
            lambda: (
                self._set_assistant_status("Ash: Thinking..."),
                self._show_assistant_orb("thinking"),
            )
        )

    def _capture_push_to_talk_command(self, request_token: int) -> None:
        request_stop = self._voice_stop
        try:
            if not self._voice_request_is_current(request_token):
                return
            transcript = ash_assistant.record_push_to_talk(
                self._hold_to_talk_down,
                self._hold_to_talk_duration,
            )
            if not self._voice_request_is_current(request_token):
                return
            if self._closing or not self.ash_voice_enabled:
                return
            if ash_assistant.is_app_exit_command(transcript):
                self._start_voice_exit(request_stop)
                return
            if ash_assistant.is_open_app_command(transcript):
                self._run_on_ui_thread(self.show_app)
                self._speak_push_to_talk_notice(
                    "অবশ্যই, স্টাডিফ্লো ইন্টারফেস ওপেন করে দিয়েছি।",
                    request_stop,
                )
                return
            if not transcript:
                if self._hold_to_talk_duration() >= 0.25:
                    self._speak_push_to_talk_notice(
                        "দুঃখিত, আমি ঠিক শুনতে পাইনি। আবার বলো।",
                        request_stop,
                    )
                return
            if ash_assistant.is_voice_dismissal_command(transcript):
                self._dismiss_assistant_voice(
                    request_stop,
                    self._assistant_busy,
                )
                return
            self._answer_voice_question(
                transcript,
                generation=self.listener_generation,
                listener_stop=self._wake_stop,
                voice_stop=request_stop,
                busy_event=self._assistant_busy,
                request_token=request_token,
            )
        except Exception as exc:
            traceback.print_exc()
            LOGGER.error(
                "Push-to-Talk processing failed (%s): %s",
                type(exc).__name__,
                exc,
            )
            if self._voice_request_is_current(request_token):
                self._hold_to_talk_capture_failed = True
            if (
                self._voice_request_is_current(request_token)
                and not self._closing
                and not request_stop.is_set()
            ):
                try:
                    self._speak_push_to_talk_notice(
                        "দুঃখিত, একটি সমস্যা হয়েছে। আবার চেষ্টা করো।",
                        request_stop,
                    )
                except Exception:
                    LOGGER.exception("Could not speak the Push-to-Talk error notice.")
        finally:
            if (
                self._voice_request_is_current(request_token)
                and not self._closing
            ):
                self._assistant_busy.clear()
                request_stop.clear()
                self._run_on_ui_thread(
                    lambda: (
                        self._set_assistant_status(
                            "Ash: Standby" if self.ash_voice_enabled else "Ash: Off"
                        ),
                        self._hide_assistant_orb(),
                    )
                )

    def _speak_push_to_talk_notice(
        self,
        message: str,
        stop_event: threading.Event,
    ) -> None:
        self._run_on_ui_thread(
            lambda: self._set_assistant_status("Ash: Speaking...")
        )
        ash_assistant.speak_reply(message, stop_event)

    def _start_voice_exit(self, stop_event: threading.Event) -> None:
        if self._voice_exit_pending or self._closing:
            return
        self._voice_exit_pending = True
        self._next_voice_request_token()

        def prepare_exit() -> None:
            if self._closing:
                return
            self._set_assistant_status("Ash: Speaking...")
            try:
                self._exit_after_id = self.root.after(
                    1800,
                    self._finish_voice_exit,
                )
            except Exception:
                LOGGER.exception("Could not schedule the voice-exit timeout.")
                self._finish_voice_exit()

        self._run_on_ui_thread(prepare_exit)

        def speak_goodbye() -> None:
            try:
                ash_assistant.speak_reply(
                    "ঠিক আছে, স্টাডিফ্লো বন্ধ করছি। ভালো থেকো!",
                    stop_event,
                )
            except Exception:
                LOGGER.exception("Could not play the StudyFlow goodbye.")
            finally:
                self._run_on_ui_thread(self._finish_voice_exit)

        try:
            threading.Thread(
                target=speak_goodbye,
                name="studyflow-voice-exit",
                daemon=True,
            ).start()
        except Exception:
            LOGGER.exception("Could not start the StudyFlow goodbye worker.")
            self._run_on_ui_thread(self._finish_voice_exit)

    def _finish_voice_exit(self) -> None:
        self.quit(force_process_exit=True)

    def _hold_to_talk_duration(self) -> float:
        with self._hold_to_talk_lock:
            if self._hold_to_talk_down.is_set():
                return max(
                    0.0,
                    time.monotonic() - self._hold_to_talk_started_at,
                )
            return self._hold_to_talk_elapsed

    def _update_ash_voice_button(self) -> None:
        if self.ash_voice_enabled:
            self.ash_voice_button.configure(
                text="Ash: Enabled",
                fg_color=("#059669", "#047857"),
                hover_color=("#047857", "#065f46"),
            )
        else:
            self.ash_voice_button.configure(
                text="Ash: Disabled",
                fg_color=("#475569", "#475569"),
                hover_color=("#334155", "#334155"),
            )

    def _stop_voice_listener(self) -> None:
        self.ash_enabled_flag.clear()
        self._next_voice_request_token()
        self._wake_stop.set()
        interrupted_request = self._voice_stop
        interrupted_request.set()
        self._hold_to_talk_down.clear()
        self._assistant_busy.clear()
        try:
            ash_assistant.interrupt_speech(interrupted_request)
        except Exception:
            LOGGER.exception("Could not stop Ash speech playback.")
            self._show_assistant_card(
                "Ash was disabled, but voice playback did not stop cleanly.",
                error=True,
            )
        finally:
            self._voice_stop = threading.Event()

    def _set_voice_standby(self) -> None:
        if not self.ash_voice_enabled or self._closing:
            return
        self.ash_enabled_flag.set()
        self._wake_stop.clear()
        self._voice_stop.clear()
        self._set_assistant_status("Ash: Standby")
        self._hide_assistant_orb()

    def _listener_generation_is_current(self, generation: int) -> bool:
        return (
            generation == self.listener_generation
            and self.ash_voice_enabled
            and not self._closing
        )

    def _listener_is_active(
        self, generation: int, stop_event: threading.Event
    ) -> bool:
        return (
            self._listener_generation_is_current(generation)
            and not stop_event.is_set()
        )

    def _run_for_listener(
        self,
        generation: int,
        callback: Any,
        stop_event: threading.Event | None = None,
        allow_stopped: bool = False,
    ) -> None:
        def guarded_callback() -> None:
            if not self._listener_generation_is_current(generation):
                return
            if stop_event is not None and stop_event.is_set() and not allow_stopped:
                return
            callback()

        self._run_on_ui_thread(guarded_callback)

    def _next_voice_request_token(self) -> int:
        with self._request_token_lock:
            self._request_token += 1
            return self._request_token

    def _voice_request_is_current(self, request_token: int) -> bool:
        with self._request_token_lock:
            return request_token == self._request_token

    def _dismiss_assistant_voice(
        self,
        voice_stop: threading.Event | None = None,
        busy_event: threading.Event | None = None,
    ) -> None:
        stop_event = voice_stop or self._voice_stop
        self._next_voice_request_token()
        ash_assistant.interrupt_speech(stop_event)
        if busy_event is not None:
            busy_event.clear()

        def dismiss_ui() -> None:
            self._set_assistant_status(
                "Ash: Standby" if self.ash_voice_enabled else "Ash: Off"
            )
            self._hide_assistant_orb()

        self._run_on_ui_thread(dismiss_ui)

    @staticmethod
    def _resolve_voice_schedule_date(value: object, question: str) -> date:
        if isinstance(value, str) and value.strip():
            try:
                return date.fromisoformat(value.strip())
            except ValueError as exc:
                raise ValueError("The voice command returned an invalid date.") from exc
        resolved = ash_assistant.extract_target_date(question)
        if resolved is None:
            raise ValueError("Please say which date the schedule is for.")
        return resolved

    @staticmethod
    def _voice_schedule_candidates(target_day: date) -> list[dict[str, Any]]:
        candidates: list[dict[str, Any]] = []
        for item in database.get_classes_for_day(target_day):
            candidates.append(
                {
                    "record_type": "class",
                    "id": int(item["id"]),
                    "title": str(item["course"]),
                    "date": target_day,
                    "start_time": item["start_time"],
                    "end_time": item["end_time"],
                    "is_fixed_class": bool(item.get("is_fixed_class")),
                    "record": item,
                }
            )
        for item in database.get_schedules(target_day):
            if item.get("class_id") is not None:
                continue
            candidates.append(
                {
                    "record_type": "schedule",
                    "id": int(item["id"]),
                    "task_id": item.get("task_id"),
                    "title": str(item.get("title") or "Scheduled task"),
                    "date": target_day,
                    "start_time": item["start_time"],
                    "end_time": item["end_time"],
                    "is_fixed_class": bool(item.get("class_is_fixed")),
                    "record": item,
                }
            )
        return candidates

    @staticmethod
    def _match_voice_schedule_target(
        candidates: list[dict[str, Any]],
        target_title: object,
    ) -> dict[str, Any]:
        if not isinstance(target_title, str) or not target_title.strip():
            raise ValueError("The voice command did not identify a schedule title.")
        target = " ".join(target_title.casefold().split())
        exact = [
            item
            for item in candidates
            if " ".join(str(item["title"]).casefold().split()) == target
        ]
        matches = exact or [
            item
            for item in candidates
            if target in " ".join(str(item["title"]).casefold().split())
            or " ".join(str(item["title"]).casefold().split()) in target
        ]
        if not matches:
            raise ValueError("I couldn’t find that schedule on the requested date.")
        if len(matches) != 1:
            raise ValueError("More than one schedule matches; please say its exact title.")
        return matches[0]

    @staticmethod
    def _voice_time(value: object, field_name: str) -> str | None:
        if value is None or value == "":
            return None
        if not isinstance(value, str):
            raise ValueError(f"The voice command returned an invalid {field_name}.")
        try:
            return datetime.strptime(value.strip(), "%H:%M").strftime("%H:%M")
        except ValueError as exc:
            raise ValueError(f"The voice command returned an invalid {field_name}.") from exc

    @staticmethod
    def _explicit_fixed_class_confirmation(question: str) -> bool:
        normalized = question.casefold()
        return "নিশ্চিত" in normalized or "confirm" in normalized

    def _execute_voice_schedule_action(
        self,
        intent: dict[str, Any],
        question: str,
    ) -> str:
        action = intent["action"]
        if action == "MARK_COMPLETE":
            match_status = intent.get("match_status")
            if match_status == "ambiguous":
                return "একাধিক কাজ মিলে যাচ্ছে। কাজের নাম বা সময়টা আরেকটু স্পষ্ট করে বলো।"
            if match_status == "not_found":
                return "কোন কাজটি কমপ্লিট হয়েছে বুঝতে পারিনি। কাজের নাম বা সময়টা বলো।"
            target_day = self._resolve_voice_schedule_date(
                intent.get("target_date"),
                question,
            )
            if intent.get("target_type") == "class":
                class_id = intent.get("class_id")
                if isinstance(class_id, bool) or not isinstance(class_id, int):
                    raise ValueError("The voice command did not identify a class.")
                history = next(
                    (
                        item
                        for item in database.get_daily_history(target_day)
                        if item.get("class_id") is not None
                        and int(item["class_id"]) == class_id
                    ),
                    None,
                )
                if history is None:
                    return "ক্লাসটির আজকের ইতিহাস খুঁজে পেলাম না।"
                database.set_task_history_status(int(history["id"]), "completed")
                self._run_on_ui_thread(self.refresh_all)
                title = str(intent.get("display_title") or intent.get("target_title") or "ক্লাস")
                target_phrase = (
                    "আজকের"
                    if target_day == datetime.now(ash_assistant.TIMEZONE).date()
                    else "নির্ধারিত"
                )
                return (
                    f"দারুণ! {target_phrase} {title} ক্লাসটি "
                    "সম্পন্ন হিসেবে রেখেছি।"
                )
            task_id = intent.get("task_id")
            if isinstance(task_id, bool) or not isinstance(task_id, int):
                raise ValueError("The voice command did not identify a scheduled task.")
            matching_schedule = next(
                (
                    item
                    for item in database.get_schedules(target_day)
                    if item.get("task_id") is not None
                    and int(item["task_id"]) == task_id
                    and not item.get("class_is_fixed")
                    and str(item.get("task_status") or "").casefold()
                    not in {"done", "completed"}
                ),
                None,
            )
            if matching_schedule is None:
                return "কাজটির নির্ধারিত সময় খুঁজে পেলাম না। কাজের নাম বা সময়টা বলো।"
            task = database.get_task(task_id)
            if task is None:
                return "কাজটি আর তালিকায় নেই।"
            database.set_task_status(task_id, "Done")
            self._run_on_ui_thread(self.refresh_all)
            target_phrase = (
                "আজকের"
                if target_day == datetime.now(ash_assistant.TIMEZONE).date()
                else "নির্ধারিত"
            )
            title = str(intent.get("display_title") or task["title"])
            return (
                f"দারুণ! আমি {target_phrase} {title} কাজটি "
                "কমপ্লিট হিসেবে মার্ক করে দিয়েছি।"
            )

        if action == "ADD_SCHEDULE":
            title = intent.get("title")
            if not isinstance(title, str) or not title.strip():
                raise ValueError("Please say the schedule title.")
            day = self._resolve_voice_schedule_date(intent.get("date"), question)
            categories = {
                "study": "Study / Reading",
                "study / reading": "Study / Reading",
                "assignment": "Assignment / Deadline",
                "assignment / deadline": "Assignment / Deadline",
                "project": "Work / Project",
                "work / project": "Work / Project",
                "personal": "Personal / Daily Habit",
                "personal / daily habit": "Personal / Daily Habit",
                "exam": "Assignment / Deadline",
                "class": "Class / Academic",
                "class / academic": "Class / Academic",
                "gaming": "Gaming / Entertainment",
                "gaming / entertainment": "Gaming / Entertainment",
                "outing": "Outing / Hangout",
                "outing / hangout": "Outing / Hangout",
                "fitness": "Fitness / Health",
                "fitness / health": "Fitness / Health",
            }
            requested_category = str(intent.get("category") or "").casefold()
            category = categories.get(requested_category)
            if category is None:
                raise ValueError("The voice command returned an unsupported category.")
            start_text = self._voice_time(intent.get("start_time"), "start time")
            if start_text is None:
                raise ValueError("Please say a start time for the schedule.")
            start = datetime.combine(
                day,
                datetime.strptime(start_text, "%H:%M").time(),
                tzinfo=ash_assistant.TIMEZONE,
            )
            end_text = self._voice_time(intent.get("end_time"), "end time")
            end = (
                datetime.combine(
                    day,
                    datetime.strptime(end_text, "%H:%M").time(),
                    tzinfo=ash_assistant.TIMEZONE,
                )
                if end_text
                else start + timedelta(hours=1)
            )
            if end <= start:
                raise ValueError("The end time must be after the start time.")
            priority = str(intent.get("priority") or "Medium").title()
            if priority not in database.PRIORITIES:
                raise ValueError("The voice command returned an invalid priority.")
            recurrence = database.normalize_recurrence(
                str(intent.get("recurrence") or "once")
            )
            if recurrence in {"weekly", "daily"}:
                weekdays = (
                    list(range(7))
                    if recurrence == "daily"
                    else [day.weekday()]
                )
                database.add_weekly_class(
                    title,
                    "",
                    "",
                    day.weekday(),
                    start_text,
                    end.strftime("%H:%M"),
                    event_type=SCHEDULE_CATEGORIES[category],
                    priority=priority,
                    recurrence=recurrence,
                    weekdays=weekdays,
                )
            else:
                database.create_task_with_schedule(
                    title,
                    start.isoformat(timespec="minutes"),
                    end.isoformat(timespec="minutes"),
                    category,
                    priority,
                    deadline=(
                        day.isoformat()
                        if category == "Assignment / Deadline"
                        else None
                    ),
                )
            self._run_on_ui_thread(self.refresh_all)
            spoken_range = ash_assistant._spoken_bangla_time_range(
                start_text, end.strftime("%H:%M")
            )
            schedule_period = (
                "প্রতিদিন"
                if recurrence == "daily"
                else f"প্রতি {ash_assistant._BANGLA_WEEKDAY_NAMES[day.weekday()]}"
                if recurrence == "weekly"
                else f"আজ {ash_assistant._bangla_date_label(day)}"
            )
            return (
                f"হয়ে গেছে! {schedule_period} {spoken_range} পর্যন্ত "
                f"{title} শিডিউলে যোগ করে দিয়েছি।"
            )

        if action == "CANCEL_SCHEDULE":
            match_status = intent.get("match_status", "matched")
            if match_status == "ambiguous":
                return "একাধিক রেকর্ড মিলে যাচ্ছে। নামের সঙ্গে তারিখ বা সময়টাও বলো।"
            if match_status == "not_found":
                return "ওই নামে কোনো শিডিউল খুঁজে পেলাম না। নাম, তারিখ বা সময় বলো।"
            if intent.get("target_type") and intent.get("target_id") is not None:
                selected = {
                    "record_type": intent["target_type"],
                    "id": int(intent["target_id"]),
                    "task_id": intent.get("task_id"),
                    "title": str(intent.get("target_title") or "কাজ"),
                }
            else:
                target_day = self._resolve_voice_schedule_date(
                    intent.get("target_date"),
                    question,
                )
                candidates = self._voice_schedule_candidates(target_day)
                selected = self._match_voice_schedule_target(
                    candidates,
                    intent.get("target_title"),
                )
            if selected["record_type"] == "class":
                database.delete_weekly_class(int(selected["id"]))
            elif selected["record_type"] == "task":
                database.delete_task(int(selected["id"]))
            elif selected.get("task_id") is not None:
                database.delete_task(int(selected["task_id"]))
            else:
                database.delete_schedule(int(selected["id"]))
            self._run_on_ui_thread(self.refresh_all_views)
            return (
                f"হয়ে গেছে! আমি তোমার {selected['title']} শিডিউলটি "
                "ডাটাবেস থেকে বাতিল করে দিয়েছি।"
            )

        target_day = self._resolve_voice_schedule_date(
            intent.get("target_date"),
            question,
        )
        candidates = self._voice_schedule_candidates(target_day)
        selected = self._match_voice_schedule_target(
            candidates,
            intent.get("target_title"),
        )
        is_confirmed = (
            intent.get("confirmed_fixed") is True
            and self._explicit_fixed_class_confirmation(question)
        )
        if selected["is_fixed_class"] and not is_confirmed:
            return (
                "এটি বিশ্ববিদ্যালয়ের নির্দিষ্ট ক্লাস। পরিবর্তন করতে "
                "কমান্ডে নিশ্চিত বলুন।"
            )

        if action != "EDIT_SCHEDULE":
            raise ValueError("The voice command returned an unsupported action.")
        if not any(
            intent.get(key)
            for key in ("new_title", "new_date", "new_start_time", "new_end_time")
        ):
            raise ValueError("Please say what should change in the schedule.")

        new_title = intent.get("new_title")
        if new_title is not None and (
            not isinstance(new_title, str) or not new_title.strip()
        ):
            raise ValueError("The voice command returned an invalid new title.")
        new_day = (
            self._resolve_voice_schedule_date(intent.get("new_date"), question)
            if intent.get("new_date")
            else target_day
        )
        new_start_text = self._voice_time(intent.get("new_start_time"), "new start time")
        new_end_text = self._voice_time(intent.get("new_end_time"), "new end time")
        if selected["record_type"] == "class":
            item = selected["record"]
            start_text = new_start_text or str(item["start_time"])
            end_text = new_end_text or str(item["end_time"])
            recurrence = str(item.get("recurrence") or "Every Week")
            specific_date: date | str | None = item.get("event_date")
            weekdays = [
                int(value)
                for value in (item.get("weekdays") or str(item["weekday"])).split(",")
                if value
            ]
            if intent.get("new_date"):
                recurrence = "One-time (Specific Date)"
                specific_date = new_day
                weekdays = [new_day.weekday()]
            database.add_weekly_class(
                str(new_title or item["course"]),
                str(item.get("teacher") or ""),
                str(item.get("location") or ""),
                new_day.weekday(),
                start_text,
                end_text,
                class_id=int(item["id"]),
                specific_date=specific_date,
                event_type=str(item.get("event_type") or "class"),
                priority=str(item.get("priority") or "Medium"),
                description=str(item.get("description") or ""),
                recurrence=recurrence,
                weekdays=weekdays,
                all_day=bool(item.get("all_day")),
            )
        else:
            item = selected["record"]
            if item.get("task_id") is None:
                raise ValueError("That schedule has no editable task details.")
            task = database.get_task(int(item["task_id"]))
            if task is None:
                raise ValueError("The scheduled task no longer exists.")
            old_start = datetime.fromisoformat(str(item["start_time"]))
            old_end = datetime.fromisoformat(str(item["end_time"]))
            duration = old_end - old_start
            start = datetime.combine(
                new_day,
                datetime.strptime(new_start_text, "%H:%M").time()
                if new_start_text
                else old_start.time(),
                tzinfo=old_start.tzinfo,
            )
            if new_end_text:
                end = datetime.combine(
                    new_day,
                    datetime.strptime(new_end_text, "%H:%M").time(),
                    tzinfo=old_end.tzinfo or old_start.tzinfo,
                )
            elif new_start_text or intent.get("new_date"):
                end = start + duration
            else:
                end = old_end
            if end <= start:
                raise ValueError("The end time must be after the start time.")
            if new_title:
                database.update_task(
                    int(task["id"]),
                    title=new_title.strip(),
                    deadline=task.get("deadline"),
                    priority=task["priority"],
                    estimated_minutes=int(task["estimated_minutes"]),
                    status=task["status"],
                    description=task.get("description", ""),
                    category=task["category"],
                    course=task.get("course", ""),
                    teacher=task.get("teacher", ""),
                    alert_days=task.get("alert_days"),
                )
            database.update_schedule(
                int(selected["id"]),
                start.isoformat(timespec="minutes"),
                end.isoformat(timespec="minutes"),
            )
        self._run_on_ui_thread(self.refresh_all)
        return f"বুঝেছি! {new_title or selected['title']} সময়সূচি আপডেট করেছি।"

    def _answer_voice_question(
        self,
        question: str,
        *,
        generation: int | None = None,
        listener_stop: threading.Event | None = None,
        voice_stop: threading.Event | None = None,
        busy_event: threading.Event | None = None,
        request_token: int | None = None,
    ) -> None:
        if generation is None:
            generation = getattr(self, "listener_generation", 0)
        listener_stop = listener_stop or self._wake_stop
        voice_stop = voice_stop or self._voice_stop
        busy_event = busy_event or self._assistant_busy
        if request_token is None:
            request_token = self._next_voice_request_token()

        def is_active() -> bool:
            return (
                self._listener_is_active(generation, listener_stop)
                and self._voice_request_is_current(request_token)
                and not voice_stop.is_set()
            )

        try:
            if not is_active():
                return
            if not question.strip():
                raise RuntimeError("I didn't hear a question. Please try again.")
            self._run_for_listener(
                generation,
                lambda: self._set_assistant_status("Ash: Thinking..."),
                stop_event=voice_stop,
            )
            try:
                api_key = (
                    ""
                    if (
                        ash_assistant.is_task_completion_request(question)
                        or ash_assistant.is_schedule_cancel_request(question)
                    )
                    else ash_assistant.get_gemini_api_key()
                )
            except RuntimeError:
                if not is_active():
                    return
                if (
                    ash_assistant.is_voice_mutation_request(question)
                    and not ash_assistant.is_schedule_cancel_request(question)
                ):
                    raise
                if not ash_assistant.is_local_information_query(question):
                    raise
                LOGGER.info(
                    "Gemini credentials unavailable; answering from local records "
                    "locally."
                )
                response = ash_assistant.build_local_voice_answer(
                    question
                )
            else:
                if not is_active():
                    return
                try:
                    intent = ash_assistant.classify_voice_command(
                        question,
                        api_key,
                        self.settings.get(
                            "gemini_model",
                            ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL,
                        ),
                    )
                except ash_assistant.GeminiUnavailableError:
                    if (
                        ash_assistant.is_voice_mutation_request(question)
                        and not ash_assistant.is_schedule_cancel_request(question)
                    ):
                        raise
                    if not ash_assistant.is_local_information_query(question):
                        raise
                    LOGGER.info(
                        "Gemini unavailable; answering from local records."
                    )
                    response = ash_assistant.build_local_voice_answer(
                        question
                    )
                else:
                    if not is_active():
                        return
                    if intent["action"] == "QUERY_SCHEDULE":
                        response = ash_assistant.clean_bangla_response(
                            str(intent.get("response") or "").strip()
                        )
                        if not response:
                            response = ash_assistant.build_local_schedule_response(
                                question,
                                target_date=ash_assistant.extract_target_date(question),
                            )
                    else:
                        response = self._execute_voice_schedule_action(
                            intent,
                            question,
                        )
            if not is_active():
                return
            self._run_for_listener(
                generation,
                lambda: self._show_assistant_card(
                    response,
                    heard_text=question,
                ),
                stop_event=voice_stop,
            )
            self._run_for_listener(
                generation,
                lambda: self._set_assistant_status("Ash: Speaking..."),
                stop_event=voice_stop,
            )
            try:
                ash_assistant.speak_reply(response, voice_stop)
            except Exception as exc:
                LOGGER.exception("Ash replied, but speech playback failed.")
                self._run_for_listener(
                    generation,
                    lambda error=str(exc): self._show_assistant_card(
                        f"Ash replied, but voice playback failed: {error}",
                        error=True,
                        heard_text=question,
                    ),
                    stop_event=voice_stop,
                )
        except Exception as exc:
            if is_active():
                LOGGER.exception("Ash could not answer the voice question.")
                self._assistant_failed(
                    str(exc),
                    speak_fallback=True,
                    generation=generation,
                    listener_stop=listener_stop,
                    voice_stop=voice_stop,
                    busy_event=busy_event,
                    request_token=request_token,
                )
        finally:
            if self._voice_request_is_current(request_token):
                busy_event.clear()
            if (
                self._voice_request_is_current(request_token)
                and self._listener_is_active(generation, listener_stop)
            ):
                voice_stop.clear()
                self._run_for_listener(
                    generation,
                    self._restore_assistant_status,
                    stop_event=listener_stop,
                )

    def _assistant_failed(
        self,
        message: str,
        speak_fallback: bool = False,
        *,
        generation: int | None = None,
        listener_stop: threading.Event | None = None,
        voice_stop: threading.Event | None = None,
        busy_event: threading.Event | None = None,
        request_token: int | None = None,
    ) -> None:
        if generation is None:
            generation = getattr(self, "listener_generation", 0)
        listener_stop = listener_stop or self._wake_stop
        voice_stop = voice_stop or self._voice_stop
        busy_event = busy_event or self._assistant_busy
        if request_token is None:
            request_token = self._next_voice_request_token()
        self._run_for_listener(
            generation,
            lambda error=message: self._show_assistant_card(error, error=True),
            stop_event=voice_stop,
        )
        if speak_fallback and self._listener_is_active(
            generation, listener_stop
        ) and not voice_stop.is_set() and self._voice_request_is_current(
            request_token
        ):
            self._run_for_listener(
                generation,
                lambda: self._set_assistant_status("Ash: Speaking..."),
                stop_event=voice_stop,
            )
            try:
                ash_assistant.speak_reply(
                    "Ash could not reach Google Gemini. Please check your "
                    "Gemini API key or internet connection.",
                    voice_stop,
                )
            except Exception:
                LOGGER.exception("Error announcement could not be played.")
        if self._voice_request_is_current(request_token):
            busy_event.clear()
        if (
            self._voice_request_is_current(request_token)
            and self._listener_is_active(generation, listener_stop)
            and not voice_stop.is_set()
        ):
            self._run_for_listener(
                generation,
                self._restore_assistant_status,
                stop_event=voice_stop,
            )

    def _set_assistant_status(self, message: str) -> None:
        if not self._closing and hasattr(self, "assistant_status"):
            if message.startswith("Ash: Listening"):
                self.assistant_status.configure(
                    text=message,
                    text_color="#ffffff",
                    fg_color=("#16a34a", "#15803d"),
                )
            elif message.startswith(("Ash: Thinking", "Ash: Speaking")):
                self.assistant_status.configure(
                    text=message,
                    text_color="#ffffff",
                    fg_color=("#2563eb", "#1d4ed8"),
                )
            elif message == "Ash: Error":
                self.assistant_status.configure(
                    text=message,
                    text_color="#ffffff",
                    fg_color=("#dc2626", "#b91c1c"),
                )
            elif message.startswith("Ash: Ask now"):
                self.assistant_status.configure(
                    text=message,
                    text_color="#ffffff",
                    fg_color=("#0f766e", "#0f766e"),
                )
            elif message in {"Ash: Off", "Ash: Standby"}:
                self.assistant_status.configure(
                    text=message,
                    text_color=("#CBD5E1", "#CBD5E1"),
                    fg_color=("#334155", "#334155"),
                )
            else:
                self.assistant_status.configure(
                    text=message,
                    text_color=("#CBD5E1", "#CBD5E1"),
                    fg_color=("#334155", "#334155"),
                )
            if hasattr(self, "root"):
                if message.startswith("Ash: Thinking"):
                    self._show_assistant_orb("thinking")
                elif message.startswith("Ash: Speaking"):
                    self._show_assistant_orb("speaking")
                elif message in {
                    "Ash: Error",
                    "Ash: Off",
                    "Ash: Standby",
                    "Ash: Idle",
                    "Voice stopped",
                }:
                    self._hide_assistant_orb()

    def _restore_assistant_status(self) -> None:
        status = "Ash: Standby" if self.ash_voice_enabled else "Ash: Off"
        self._set_assistant_status(status)
        self._schedule_assistant_orb_hide()

    def _show_assistant_orb(self, state: str) -> None:
        if self._closing or not hasattr(self, "root"):
            return
        orb = self._assistant_orb
        if orb is not None and not orb.destroyed:
            orb.set_state(state)
            return
        self._assistant_orb = AssistantOrb(
            self.root,
            self._stop_assistant_voice,
        )
        self.orb_window = self._assistant_orb.window
        self._assistant_orb.set_state(state)

    def _hide_assistant_orb(self) -> None:
        orb = self._assistant_orb
        if orb is not None and not orb.destroyed:
            orb.hide()

    def _schedule_assistant_orb_hide(self) -> None:
        orb = self._assistant_orb
        if orb is not None and not orb.destroyed:
            orb.schedule_hide(400)

    def _show_assistant_card(
        self,
        message: str,
        error: bool = False,
        heard_text: str | None = None,
    ) -> None:
        if self._closing:
            return
        del message, heard_text
        if error:
            self._hide_assistant_orb()
        else:
            self._show_assistant_orb("thinking")

    def _stop_assistant_voice(self) -> None:
        self._next_voice_request_token()
        self._hold_to_talk_down.clear()
        if self._assistant_busy.is_set():
            ash_assistant.interrupt_speech(self._voice_stop)
        else:
            self._voice_stop.clear()
            ash_assistant.stop_speech()
        self._assistant_busy.clear()
        self._set_assistant_status(
            "Ash: Standby" if self.ash_voice_enabled else "Ash: Off"
        )
        self._hide_assistant_orb()

    def _set_theme(self, mode: str) -> None:
        ctk.set_appearance_mode(mode)
        database.set_settings({"appearance": mode})
        if hasattr(self, "weekly_canvas"):
            self.weekly_canvas.configure(
                background=self.root._apply_appearance_mode(
                    self.page_background
                )
            )
        if hasattr(self, "calendar"):
            self._style_calendar()

    def _style_calendar(self) -> None:
        dark = ctk.get_appearance_mode() == "Dark"
        colors = (
            {
                "background": "#171f2b",
                "foreground": "#e7edf5",
                "headersbackground": "#222d3b",
                "headersforeground": "#aab9ca",
                "selectbackground": "#3379c6",
                "selectforeground": "#ffffff",
                "normalbackground": "#171f2b",
                "normalforeground": "#e7edf5",
                "weekendbackground": "#1d2735",
                "weekendforeground": "#c0cad6",
                "bordercolor": "#293445",
                "othermonthbackground": "#141b25",
                "othermonthforeground": "#667383",
            }
            if dark
            else {
                "background": "#ffffff",
                "foreground": "#24364b",
                "headersbackground": "#eef3f8",
                "headersforeground": "#52657b",
                "selectbackground": "#3379c6",
                "selectforeground": "#ffffff",
                "normalbackground": "#ffffff",
                "normalforeground": "#24364b",
                "weekendbackground": "#f7f9fc",
                "weekendforeground": "#52657b",
                "bordercolor": "#e2e8ef",
                "othermonthbackground": "#f5f7fa",
                "othermonthforeground": "#9aa6b2",
            }
        )
        self.calendar.configure(**colors)

    def refresh_all(self) -> None:
        if self._closing:
            return
        self._mark_pages_dirty()
        self._refresh_dashboard(refresh_timeline=self.active_page == "Dashboard")
        if self.active_page != "Dashboard":
            self._refresh_page(self.active_page)
        if hasattr(self, "notifier"):
            self._reload_reminder_jobs()
        self.root.update_idletasks()

    def refresh_all_views(self) -> None:
        if self._closing:
            return
        self._mark_pages_dirty()
        self._refresh_weekly_routine()
        self._refresh_classes()
        self._refresh_dashboard(
            refresh_timeline=self.active_page == "Dashboard"
        )
        for name in ("Weekly Routine", "All Tasks", "Dashboard"):
            self._page_dirty.discard(name)
        if self.active_page not in {"Weekly Routine", "All Tasks", "Dashboard"}:
            self._refresh_page(self.active_page)
        if hasattr(self, "notifier"):
            self._reload_reminder_jobs()
        self.root.update_idletasks()

    def _reload_reminder_jobs(self) -> bool:
        if self.notifier.reload_jobs():
            return True
        LOGGER.error("Saved planner changes, but reminder jobs could not be refreshed.")
        self._show_error(
            "Changes were saved, but reminder jobs could not be refreshed. "
            "Please check the application log."
        )
        return False

    def _refresh_dashboard(self, refresh_timeline: bool = True) -> None:
        if not hasattr(self, "kpi_pending"):
            return
        tasks = database.get_tasks()
        progress = database.get_progress()
        self.kpi_pending.configure(text=str(progress["pending"]))
        self.kpi_upcoming.configure(text=str(progress["upcoming"]))
        goal = int(self.settings.get("study_goal_minutes", "120"))
        completed = progress["minutes_today"]
        self.goal_text.configure(text=f"{completed} / {goal} min")
        self.goal_bar.set(min(completed / goal, 1.0))
        recommended = ai_planner.get_recommended_task(tasks)
        self.sidebar.update_summary(
            progress["pending"],
            progress["upcoming"],
            recommended["title"] if recommended else "",
        )
        if recommended:
            self.focus_title.configure(text=recommended["title"])
            details = [
                recommended["category"],
                recommended["priority"] + " priority",
                f"{recommended['estimated_minutes']} min",
            ]
            if recommended.get("course"):
                details.append(recommended["course"])
            if recommended.get("deadline"):
                details.append("Due " + recommended["deadline"])
            self.focus_subtitle.configure(text="  ·  ".join(details))
        else:
            self.focus_title.configure(text="You're all caught up.")
            self.focus_subtitle.configure(text="Add an assignment or study goal whenever you're ready.")
        if refresh_timeline:
            for child in self.dashboard_timeline.winfo_children():
                child.destroy()
            events = database.get_day_events(date.today())
            if not events:
                ctk.CTkLabel(
                    self.dashboard_timeline,
                    text="Your classes and study blocks will show up here.",
                    text_color=("gray45", "gray65"),
                    fg_color=CARD_SURFACE,
                ).pack(anchor="w", padx=8, pady=12)
            for event in events:
                row = ctk.CTkFrame(
                    self.dashboard_timeline,
                    fg_color=("#F8FAFC", "#1E293B"),
                )
                row.pack(fill="x", padx=5, pady=4)
                ctk.CTkLabel(
                    row, text=event["time"], width=100, anchor="w",
                    text_color=("gray45", "gray65"), font=ctk.CTkFont(size=11),
                    fg_color=CARD_SURFACE,
                ).pack(side="left", padx=5)
                accent = ctk.CTkFrame(
                    row,
                    width=3,
                    height=34,
                    fg_color=CATEGORY_COLORS.get(
                        str(event.get("category") or "Study"),
                        CATEGORY_COLORS["Study"],
                    )[2],
                )
                accent.pack(side="left", fill="y", padx=(0, 9))
                text = ctk.CTkFrame(
                    row,
                    fg_color=("#F8FAFC", "#1E293B"),
                )
                text.pack(side="left", fill="x", expand=True)
                ctk.CTkLabel(
                    text, text=event["title"], anchor="w",
                    font=ctk.CTkFont(size=12, weight="bold"),
                    fg_color=CARD_SURFACE,
                ).pack(anchor="w")
                ctk.CTkLabel(
                    text,
                    text=event["detail"] or event["event_type"].replace("_", " ").title(),
                    anchor="w",
                    text_color=("gray45", "gray65"),
                    font=ctk.CTkFont(size=10),
                    fg_color=CARD_SURFACE,
                ).pack(anchor="w")
            self._page_dirty.discard("Dashboard")

    def _refresh_clock(self) -> None:
        if self._closing:
            return
        self.clock_label.configure(text=datetime.now().strftime("%A, %B %d · %I:%M %p"))
        self.root.after(60_000, self._refresh_clock)

    def _on_reminder(self, event: dict[str, object]) -> None:
        title = str(event.get("title", "Planner reminder"))
        self._run_on_ui_thread(
            lambda: self.clock_label.configure(text=f"Reminder · {title}")
        )

    def _on_task_checkin(self, schedule_id: int, task_id: int) -> None:
        self._run_on_ui_thread(
            lambda: self._queue_task_checkin(schedule_id, task_id)
        )

    def _queue_task_checkin(self, schedule_id: int, task_id: int) -> None:
        self._task_checkin_queue.append((schedule_id, task_id))
        self._start_next_task_checkin()

    def _start_next_task_checkin(self) -> None:
        if self._closing or self._task_checkin_active or not self._task_checkin_queue:
            return
        schedule_id, task_id = self._task_checkin_queue.pop(0)
        schedule = database.get_schedule(schedule_id)
        if (
            schedule is None
            or int(schedule.get("task_id") or 0) != task_id
            or schedule.get("class_is_fixed")
        ):
            self._start_next_task_checkin()
            return

        self._task_checkin_active = True
        self._task_checkin_schedule_id = schedule_id
        self._task_checkin_task_id = task_id
        self._task_checkin_cancel_requested = False
        self._task_checkin_stop.clear()
        self.show_app()
        title = str(schedule.get("title") or "তোমার কাজ")
        self._open_task_checkin_card(title)
        if not self.ash_voice_enabled:
            self._set_task_checkin_status(
                "Ash-এর voice listening বন্ধ আছে। নিচের বাটন দিয়ে উত্তর দাও।"
            )
            self._show_task_checkin_actions()
            self._task_checkin_waiting_for_action = True
            return

        self._set_task_checkin_status("Ash is asking if the task is complete…")
        self._task_checkin_thread = threading.Thread(
            target=self._run_task_checkin_flow,
            args=(schedule_id, title),
            name=f"task-checkin-{schedule_id}",
            daemon=True,
        )
        self._task_checkin_thread.start()

    def _open_task_checkin_card(self, title: str) -> None:
        if self._task_checkin_popup is not None:
            try:
                self._task_checkin_popup.destroy()
            except Exception:
                LOGGER.debug("Could not close the previous task check-in card.")
        popup = ctk.CTkToplevel(self.root)
        self._task_checkin_popup = popup
        popup.title("Task Check-In")
        popup.geometry("420x230")
        popup.resizable(False, False)
        popup.transient(self.root)
        popup.attributes("-topmost", True)
        ctk.CTkLabel(
            popup,
            text="TASK CHECK-IN",
            text_color=("#2563A6", "#93C5FD"),
            font=ctk.CTkFont(size=11, weight="bold"),
        ).pack(anchor="w", padx=22, pady=(20, 6))
        ctk.CTkLabel(
            popup,
            text=title,
            font=ctk.CTkFont(size=19, weight="bold"),
            wraplength=370,
            anchor="w",
            justify="left",
        ).pack(fill="x", padx=22, pady=(0, 8))
        self._task_checkin_status = ctk.CTkLabel(
            popup,
            text="",
            text_color=("gray35", "gray72"),
            wraplength=370,
            anchor="w",
            justify="left",
        )
        self._task_checkin_status.pack(fill="x", padx=22, pady=(0, 14))
        self._task_checkin_actions = ctk.CTkFrame(
            popup,
            fg_color="transparent",
        )
        ctk.CTkButton(
            self._task_checkin_actions,
            text="✓ Completed",
            width=96,
            height=32,
            command=lambda: self._resolve_task_checkin("done"),
        ).pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            self._task_checkin_actions,
            text="✗ Incomplete",
            width=136,
            height=32,
            fg_color="#B91C1C",
            hover_color="#991B1B",
            command=lambda: self._resolve_task_checkin("incomplete"),
        ).pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            self._task_checkin_actions,
            text="+30 Min",
            width=96,
            height=32,
            command=lambda: self._resolve_task_checkin("extend"),
        ).pack(side="left")
        popup.protocol("WM_DELETE_WINDOW", self._cancel_task_checkin)

    def _set_task_checkin_status(self, message: str) -> None:
        if self._task_checkin_status is not None:
            self._task_checkin_status.configure(text=message)

    def _show_task_checkin_actions(self) -> None:
        if self._task_checkin_actions is not None:
            self._task_checkin_actions.pack(
                anchor="e",
                padx=22,
                pady=(0, 18),
            )

    def _run_task_checkin_flow(
        self,
        schedule_id: int,
        title: str,
    ) -> None:
        result = "timeout"
        message = "Choose an action below to update the task."
        try:
            ash_assistant.speak_reply(
                f"আশীষ, তোমার {title} কাজের সময় শেষ হয়েছে। "
                "কাজটির অবস্থা জানাতে নিচের একটি বাটন চাপো।",
                self._task_checkin_stop,
            )
            if self._task_checkin_stop.is_set():
                result = "cancelled"
        except Exception:
            LOGGER.exception("Task check-in failed for schedule %s.", schedule_id)
            result = "error"
            message = (
                "The task reminder could not be spoken. Your task status was "
                "not changed; choose an action below."
            )
        self._run_on_ui_thread(
            lambda: self._finish_task_checkin_flow(result, message)
        )

    def _finish_task_checkin_flow(self, result: str, message: str) -> None:
        if self._task_checkin_cancel_requested or result == "cancelled":
            self._finish_task_checkin()
            return
        if result in {"done", "extended", "incomplete"}:
            self._set_task_checkin_status(message)
            self.refresh_all()
            self._finish_task_checkin()
            return
        self._set_task_checkin_status(message)
        self._show_task_checkin_actions()
        self._task_checkin_waiting_for_action = True
        if self.ash_voice_enabled:
            self._set_voice_standby()

    def _resolve_task_checkin(self, action: str) -> None:
        schedule_id = self._task_checkin_schedule_id
        task_id = self._task_checkin_task_id
        if schedule_id is None or task_id is None:
            return
        try:
            if action == "done":
                database.set_task_status(task_id, "Done")
            elif action == "incomplete":
                database.set_schedule_checkin_status(schedule_id, "incomplete")
            elif action == "extend":
                database.extend_task_schedule(schedule_id, 30)
            else:
                raise ValueError("Unsupported task check-in action.")
            self.refresh_all()
        except Exception:
            LOGGER.exception("Could not apply task check-in action.")
            self._set_task_checkin_status(
                "The change could not be saved. Check the log or choose another action."
            )
            return
        self._finish_task_checkin()

    def _cancel_task_checkin(self) -> None:
        self._task_checkin_cancel_requested = True
        self._task_checkin_stop.set()
        thread = self._task_checkin_thread
        if thread is None or not thread.is_alive():
            self._finish_task_checkin()

    def _finish_task_checkin(self) -> None:
        popup = self._task_checkin_popup
        self._task_checkin_popup = None
        self._task_checkin_status = None
        self._task_checkin_actions = None
        self._task_checkin_schedule_id = None
        self._task_checkin_task_id = None
        self._task_checkin_thread = None
        self._task_checkin_stop.set()
        self._task_checkin_active = False
        self._task_checkin_waiting_for_action = False
        self._task_checkin_cancel_requested = False
        if popup is not None:
            try:
                popup.destroy()
            except Exception:
                LOGGER.debug("Could not close the completed task check-in card.")
        if self._task_checkin_queue:
            self._start_next_task_checkin()
        elif self.ash_voice_enabled and not self._closing:
            self._set_voice_standby()

    def _show_alarm_popup(
        self, event: dict[str, object], message: str
    ) -> None:
        self._run_on_ui_thread(
            lambda: self._open_alarm_popup(event, message)
        )

    def _open_alarm_popup(
        self, event: dict[str, object], message: str
    ) -> None:
        if self._alarm_popup is not None:
            try:
                if self._alarm_popup.winfo_exists():
                    when = datetime.fromisoformat(str(event["start_time"])).strftime(
                        "%b %d, %Y · %I:%M %p"
                    )
                    self._alarm_title_label.configure(
                        text=str(event.get("title", "Planner reminder"))
                    )
                    self._alarm_detail_label.configure(
                        text=f"{event.get('category', 'Task')} · {when}\n{message}"
                    )
                    self._alarm_popup.lift()
                    return
            except Exception:
                LOGGER.debug("Could not update the existing alarm window.")
        popup = ctk.CTkToplevel(self.root)
        popup.title("Planner alarm")
        popup.geometry("480x250")
        popup.resizable(False, False)
        popup.attributes("-topmost", True)
        popup.transient(self.root)
        self._alarm_popup = popup
        when = datetime.fromisoformat(str(event["start_time"])).strftime(
            "%b %d, %Y · %I:%M %p"
        )
        ctk.CTkLabel(
            popup,
            text="ALARM ALERT",
            text_color="#e11d48",
            font=ctk.CTkFont(size=11, weight="bold"),
        ).pack(anchor="w", padx=25, pady=(22, 6))
        self._alarm_title_label = ctk.CTkLabel(
            popup,
            text=str(event.get("title", "Planner reminder")),
            font=ctk.CTkFont(size=21, weight="bold"),
            wraplength=420,
            anchor="w",
            justify="left",
        )
        self._alarm_title_label.pack(fill="x", padx=25, pady=(0, 7))
        self._alarm_detail_label = ctk.CTkLabel(
            popup,
            text=f"{event.get('category', 'Task')} · {when}\n{message}",
            text_color=("gray35", "gray72"),
            wraplength=420,
            anchor="w",
            justify="left",
        )
        self._alarm_detail_label.pack(fill="x", padx=25, pady=(0, 17))
        buttons = ctk.CTkFrame(popup, fg_color="transparent")
        buttons.pack(fill="x", padx=25, pady=(0, 20))

        def close_popup() -> None:
            current = self._alarm_popup
            self._alarm_popup = None
            self._alarm_title_label = None
            self._alarm_detail_label = None
            if current is not None:
                current.destroy()

        def stop_alarm() -> None:
            try:
                self.notifier.stop_alarm()
            except Exception:
                LOGGER.exception("Could not save alarm acknowledgement.")
                self._show_error(
                    "The alarm stopped, but its acknowledgement could not be saved."
                )
            finally:
                close_popup()

        def snooze_alarm() -> None:
            try:
                self.notifier.snooze_alarm(5)
            except Exception:
                LOGGER.exception("Could not save or schedule the snoozed alarm.")
                self._show_error(
                    "The alarm stopped, but it could not be snoozed. Please check "
                    "your saved schedule."
                )
            finally:
                close_popup()

        ctk.CTkButton(
            buttons,
            text="STOP ALARM",
            height=42,
            fg_color="#d62839",
            hover_color="#a61e2d",
            command=stop_alarm,
        ).pack(side="right", padx=(8, 0))
        ctk.CTkButton(
            buttons,
            text="SNOOZE (5 MIN)",
            height=42,
            fg_color=("gray75", "gray30"),
            hover_color=("gray65", "gray38"),
            command=snooze_alarm,
        ).pack(side="right")
        popup.protocol("WM_DELETE_WINDOW", stop_alarm)

    def _run_on_ui_thread(self, callback: Any) -> None:
        if self._closing:
            return
        try:
            self.root.after(0, callback)
        except Exception:
            LOGGER.debug("Skipped UI callback during shutdown.")

    def _auto_recalculate(self) -> None:
        if (
            hasattr(self, "schedule_date")
            and not self._closing
            and self.schedule_date.get_date() == date.today()
            and self.active_page != "Settings"
        ):
            self.generate_schedule(automatic=True)

    def _show_error(self, message: str) -> None:
        if self._closing:
            return
        dialog = ctk.CTkToplevel(self.root)
        dialog.title("StudyFlow")
        dialog.geometry("420x160")
        dialog.transient(self.root)
        dialog.grab_set()
        ctk.CTkLabel(dialog, text=message, wraplength=370, justify="left").pack(
            padx=22, pady=(25, 16), fill="x"
        )
        ctk.CTkButton(dialog, text="OK", command=dialog.destroy).pack(
            anchor="e", padx=22, pady=(0, 18)
        )

    def _show_info(self, message: str) -> None:
        self._show_error(message)

    def _confirm(self, message: str) -> bool:
        dialog = ctk.CTkInputDialog(text=f"{message}\nType DELETE to confirm:", title="Confirm")
        return dialog.get_input() == "DELETE"

    @staticmethod
    def _create_tray_image() -> Image.Image:
        image = Image.new("RGB", (64, 64), "#2563a6")
        draw = ImageDraw.Draw(image)
        draw.rounded_rectangle((7, 7, 57, 57), radius=13, fill="#2563a6")
        draw.line((18, 33, 27, 42, 46, 21), fill="white", width=5)
        return image

    def hide_to_tray(self) -> None:
        self.root.withdraw()
        if self._tray_icon is not None:
            return
        menu = pystray.Menu(
            pystray.MenuItem(
                "Show StudyFlow",
                lambda _icon, _item: self._run_on_ui_thread(self.show_app),
            ),
            pystray.MenuItem(
                "Quit",
                lambda _icon, _item: self._run_on_ui_thread(self.quit),
            ),
        )
        self._tray_icon = pystray.Icon(
            "studyflow", self._create_tray_image(), APP_TITLE, menu
        )
        self._tray_thread = threading.Thread(
            target=self._tray_icon.run, name="studyflow-tray", daemon=True
        )
        self._tray_thread.start()

    def _on_minimize(self, _event: object) -> None:
        if not self._closing:
            try:
                if self.root.state() == "iconic":
                    self.hide_to_tray()
            except Exception:
                LOGGER.debug("Could not inspect minimized window state.")

    def show_app(self) -> None:
        self.root.deiconify()
        self.root.state("normal")
        self.root.lift()
        self.root.attributes("-topmost", True)
        self.root.after(
            150,
            lambda: self.root.attributes("-topmost", False),
        )
        self.root.focus_force()
        if self._tray_icon is not None:
            self._tray_icon.stop()
            self._tray_icon = None

    def quit(self, *, force_process_exit: bool = False) -> None:
        if self._closing:
            return
        self._closing = True
        exit_after_id = getattr(self, "_exit_after_id", None)
        if exit_after_id is not None:
            try:
                self.root.after_cancel(exit_after_id)
            except Exception:
                LOGGER.debug("Could not cancel the voice-exit timeout.")
            self._exit_after_id = None
        self._next_voice_request_token()
        self._hotkey_stop.set()
        self._hold_to_talk_down.clear()
        self._hide_assistant_orb()
        self._wake_stop.set()
        try:
            ash_assistant.interrupt_speech(self._voice_stop)
        except Exception:
            LOGGER.exception("Could not stop assistant audio during shutdown.")
        self._task_checkin_stop.set()
        try:
            self.notifier.stop()
        except Exception:
            LOGGER.exception("Could not stop the reminder scheduler cleanly.")
        if self._tray_icon is not None:
            try:
                self._tray_icon.stop()
            except Exception:
                LOGGER.exception("Could not stop the StudyFlow tray icon.")
            self._tray_icon = None
        try:
            self.executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            LOGGER.exception("Could not stop background application workers.")
        _release_single_instance_mutex()
        try:
            self.root.destroy()
        except Exception:
            LOGGER.exception("Could not destroy the StudyFlow main window.")
        if force_process_exit:
            os._exit(0)

    def run(self) -> None:
        self.root.mainloop()


def main() -> None:
    if not _acquire_single_instance():
        sys.exit(0)
    log_path = database.DB_PATH.parent / "study_planner.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(log_path, encoding="utf-8"),
        ],
    )
    try:
        app = StudyPlannerApp()
        if "--start-minimized" in sys.argv[1:]:
            app.root.after_idle(app.hide_to_tray)
        app.run()
    except Exception:
        LOGGER.exception("Application startup failed.")
        raise
    finally:
        _release_single_instance_mutex()


if __name__ == "__main__":
    main()
