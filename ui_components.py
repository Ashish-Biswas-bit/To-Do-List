"""Reusable visual components and design tokens for the planner interface."""

from __future__ import annotations

from collections.abc import Callable

import customtkinter as ctk

from version import APP_VERSION


NAV_ITEMS = (
    ("▦", "Weekly Routine"),
    ("⌂", "Dashboard"),
    ("✎", "Add/Edit Schedule"),
    ("✓", "All Tasks"),
    ("✦", "AI Smart Planner"),
    ("◷", "Daily History"),
    ("⚙", "Settings"),
)
WEEKDAY_COLORS = {
    "Saturday": "#4169E1",
    "Sunday": "#0F9D9A",
    "Monday": "#4F46E5",
    "Tuesday": "#F97316",
    "Wednesday": "#059669",
    "Thursday": "#9333EA",
    "Friday": "#E11D48",
}

CATEGORY_COLORS = {
    "Class / Academic": ("#e5f0ff", "#223f61", "#4d83c5"),
    "Study / Reading": ("#e6f4ed", "#214d37", "#39936b"),
    "Work / Project": ("#e8e7ff", "#302d5e", "#6c63c7"),
    "Assignment / Deadline": ("#fff7e6", "#4d3816", "#F59E0B"),
    "Gaming / Entertainment": ("#f3e8ff", "#42245e", "#9333EA"),
    "Outing / Hangout": ("#ffedd5", "#5a3718", "#EA580C"),
    "Fitness / Health": ("#dcfce7", "#20452d", "#16A34A"),
    "Personal / Daily Habit": ("#fce7f3", "#5b2946", "#c1558f"),
    "Assignment": ("#fff7e6", "#4d3816", "#F59E0B"),
    "Class Test (CT)": ("#ffe7e7", "#512b30", "#d34c56"),
    "Exam": ("#ffe7e7", "#512b30", "#d34c56"),
    "Homework": ("#e5f0ff", "#223f61", "#4d83c5"),
    "Self-Study": ("#e6f4ed", "#214d37", "#39936b"),
    "Class": ("#e5f0ff", "#223f61", "#4d83c5"),
    "Study": ("#e6f4ed", "#214d37", "#39936b"),
    "Project / Work": ("#e8e7ff", "#302d5e", "#6c63c7"),
    "Exam / Deadline": ("#ffe7e7", "#512b30", "#d34c56"),
    "Personal": ("#fce7f3", "#5b2946", "#c1558f"),
}
PRIORITY_COLORS = {
    "High": ("#ffebeb", "#552c2c", "#d34c56"),
    "Medium": ("#fff3df", "#503d1d", "#c1882e"),
    "Low": ("#e8f1fb", "#263e58", "#5a83b1"),
}


class Sidebar(ctk.CTkFrame):
    def __init__(
        self,
        master: ctk.CTkBaseClass,
        on_navigate: Callable[[str], None],
    ) -> None:
        super().__init__(master, width=190, corner_radius=0, border_width=0)
        self.on_navigate = on_navigate
        self.buttons: dict[str, ctk.CTkButton] = {}
        self.grid_propagate(False)

        brand = ctk.CTkFrame(self, fg_color="transparent")
        brand.pack(fill="x", padx=12, pady=(14, 17))
        ctk.CTkLabel(
            brand,
            text="✦",
            width=34,
            height=34,
            corner_radius=11,
            fg_color=("#dcecff", "#183c62"),
            text_color=("#2563a6", "#a9d2ff"),
            font=ctk.CTkFont(size=22, weight="bold"),
        ).pack(side="left")
        brand_text = ctk.CTkFrame(brand, fg_color="transparent")
        brand_text.pack(side="left", padx=8)
        ctk.CTkLabel(
            brand_text,
            text="STUDYFLOW",
            font=ctk.CTkFont(size=13, weight="bold"),
            anchor="w",
        ).pack(anchor="w")
        ctk.CTkLabel(
            brand_text,
            text="Life & Routine Planner",
            text_color=("gray45", "gray65"),
            font=ctk.CTkFont(size=10),
            anchor="w",
        ).pack(anchor="w")

        ctk.CTkLabel(
            self,
            text="WORKSPACE",
            text_color=("gray48", "gray62"),
            font=ctk.CTkFont(size=10, weight="bold"),
            anchor="w",
        ).pack(fill="x", padx=15, pady=(0, 5))
        for icon, name in NAV_ITEMS:
            button = ctk.CTkButton(
                self,
                text=f"{icon}    {name}",
                anchor="w",
                height=36,
                corner_radius=9,
                fg_color="transparent",
                text_color=("gray22", "gray82"),
                hover_color=("#edf2f8", "#202c3b"),
                font=ctk.CTkFont(size=12),
                command=lambda selected=name: self.on_navigate(selected),
            )
            button.pack(fill="x", padx=8, pady=1)
            self.buttons[name] = button

        summary = ctk.CTkFrame(
            self,
            corner_radius=10,
            fg_color=("#F8FAFC", "#1E293B"),
            border_width=1,
            border_color=("#e3e8ef", "#334155"),
        )
        summary.pack(fill="x", padx=9, pady=(10, 6))
        ctk.CTkLabel(
            summary,
            text="QUICK SUMMARY",
            text_color=("gray48", "gray62"),
            font=ctk.CTkFont(size=10, weight="bold"),
        ).pack(anchor="w", padx=9, pady=(8, 2))
        self.summary_text = ctk.CTkLabel(
            summary, text="0 pending · 0 upcoming", anchor="w", font=ctk.CTkFont(size=11)
        )
        self.summary_text.pack(anchor="w", padx=9, pady=(0, 7))

        self.focus_text = ctk.CTkLabel(
            self,
            text="✦  What should I do now?\nAdd a task to get a recommendation.",
            anchor="w",
            justify="left",
            wraplength=158,
            corner_radius=10,
            fg_color=("#eaf2ff", "#172b43"),
            text_color=("#315e91", "#a9cefa"),
            padx=9,
            pady=9,
            font=ctk.CTkFont(size=11, weight="bold"),
        )
        self.focus_text.pack(fill="x", padx=9, pady=(3, 9), side="bottom")
        ctk.CTkLabel(
            self,
            text=f"v{APP_VERSION}",
            text_color=("gray55", "gray60"),
            font=ctk.CTkFont(size=10),
            anchor="w",
        ).pack(side="bottom", anchor="w", padx=14, pady=(0, 10))

    def update_summary(self, pending: int, upcoming: int, recommended: str) -> None:
        self.summary_text.configure(text=f"{pending} pending · {upcoming} upcoming")
        focus = recommended or "You're all caught up."
        self.focus_text.configure(text=f"✦  What should I do now?\n{focus}")

    def set_active(self, name: str) -> None:
        for item, button in self.buttons.items():
            active = item == name
            button.configure(
                fg_color=("#e8f1ff", "#1a3654") if active else "transparent",
                text_color=("#215b9a", "#9ac9ff") if active else ("gray22", "gray82"),
                font=ctk.CTkFont(size=13, weight="bold" if active else "normal"),
            )


def create_card(master: ctk.CTkBaseClass, **kwargs: object) -> ctk.CTkFrame:
    return ctk.CTkFrame(
        master,
        corner_radius=10,
        border_width=1,
        border_color=("#e3e8ef", "#334155"),
        fg_color=("#F8FAFC", "#1E293B"),
        **kwargs,
    )


def create_page_header(
    master: ctk.CTkBaseClass,
    title: str,
    subtitle: str,
) -> ctk.CTkFrame:
    header = ctk.CTkFrame(master, fg_color="transparent")
    ctk.CTkLabel(
        header, text=title, font=ctk.CTkFont(size=25, weight="bold"), anchor="w"
    ).pack(anchor="w")
    ctk.CTkLabel(
        header,
        text=subtitle,
        text_color=("gray45", "gray65"),
        font=ctk.CTkFont(size=12),
        anchor="w",
    ).pack(anchor="w", pady=(3, 0))
    return header


def create_badge(master: ctk.CTkBaseClass, label: str, category: str) -> ctk.CTkLabel:
    background, foreground, border = CATEGORY_COLORS.get(
        category, ("#edf0f4", "#404a58", "#9aa5b1")
    )
    return ctk.CTkLabel(
        master,
        text=label,
        corner_radius=7,
        fg_color=(background, foreground),
        text_color=(border, "#ffffff"),
        font=ctk.CTkFont(size=10, weight="bold"),
        padx=8,
        pady=3,
    )


def create_priority_badge(master: ctk.CTkBaseClass, priority: str) -> ctk.CTkLabel:
    background, foreground, border = PRIORITY_COLORS.get(
        priority, PRIORITY_COLORS["Medium"]
    )
    return ctk.CTkLabel(
        master,
        text=priority,
        corner_radius=7,
        fg_color=(background, foreground),
        text_color=(border, "#ffffff"),
        font=ctk.CTkFont(size=10, weight="bold"),
        padx=8,
        pady=3,
    )
