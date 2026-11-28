"""Conflict-aware daily study planning with optional OpenAI-compatible API support."""

from __future__ import annotations

import json
import logging
import os
from datetime import date, datetime, time, timedelta
from typing import Any

import requests

import database

LOGGER = logging.getLogger(__name__)
PRIORITY_WEIGHTS = {"High": 3, "Medium": 2, "Low": 1}


def _parse_clock(value: str) -> time:
    try:
        parsed = time.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValueError("Study hours must use 24-hour HH:MM format.") from exc
    if parsed.second or parsed.microsecond:
        raise ValueError("Use HH:MM time without seconds.")
    return parsed


def _offline_order(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    category_weight = {
        "Exam": 5,
        "Exam / Deadline": 5,
        "Class Test (CT)": 4,
        "Assignment": 3,
        "Project / Work": 3,
        "Study": 3,
        "Homework": 2,
        "Personal": 1,
    }

    def key(task: dict[str, Any]) -> tuple[int, str, int]:
        priority = PRIORITY_WEIGHTS.get(task.get("priority", "Medium"), 2)
        deadline = task.get("deadline") or "9999-12-31"
        category = category_weight.get(task.get("category", ""), 1)
        return (-(priority * 2 + category), deadline, int(task["id"]))

    return sorted(tasks, key=key)


def get_recommended_task(
    tasks: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    available = tasks if tasks is not None else database.get_tasks(include_done=False)
    pending = [task for task in available if task.get("status") != "Done"]
    return _offline_order(pending)[0] if pending else None


def _ai_order(
    tasks: list[dict[str, Any]],
    day: date,
    free_windows: list[tuple[datetime, datetime]],
    class_blocks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is not set.")
    endpoint = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1/chat/completions")
    model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
    data = [
        {
            key: task.get(key)
            for key in ("id", "title", "category", "course", "deadline", "priority", "estimated_minutes")
        }
        for task in tasks
    ]
    windows = [
        {"start": start.isoformat(timespec="minutes"), "end": end.isoformat(timespec="minutes")}
        for start, end in free_windows
    ]
    busy_events = [
        {
            "title": block.get("title", "Scheduled event"),
            "start": block["start_time"],
            "end": block["end_time"],
            "fixed": bool(block.get("is_fixed_class")),
            "category": block.get("category", "class"),
            "priority": block.get("priority", "Medium"),
            "description": block.get("description", ""),
        }
        for block in class_blocks
    ]
    prompt = (
        "Return a JSON object with task_ids as an ordered array of IDs. Order pending "
        "university study tasks for the provided day, favoring deadlines and importance. "
        "Never invent IDs. Existing fixed and custom scheduled events must remain unchanged "
        "and unavailable for study tasks. "
        f"Day: {day.isoformat()}; existing events: {json.dumps(busy_events)}; "
        f"free windows: {json.dumps(windows)}; tasks: {json.dumps(data)}"
    )
    response = requests.post(
        endpoint,
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
        },
        timeout=(5, 25),
    )
    response.raise_for_status()
    content = response.json()["choices"][0]["message"]["content"]
    parsed = json.loads(content)
    identifiers = parsed.get("task_ids")
    if not isinstance(identifiers, list):
        raise ValueError("AI response did not contain a task_ids list.")
    by_id = {int(task["id"]): task for task in tasks}
    ordered = []
    seen: set[int] = set()
    for identifier in identifiers:
        if isinstance(identifier, int) and identifier in by_id and identifier not in seen:
            ordered.append(by_id[identifier])
            seen.add(identifier)
    ordered.extend(task for task in _offline_order(tasks) if int(task["id"]) not in seen)
    return ordered


def generate_schedule(
    start_hour: str,
    end_hour: str,
    tasks: list[dict[str, Any]] | None = None,
    day: date | None = None,
    class_blocks: list[dict[str, Any]] | None = None,
    use_ai: bool = True,
) -> list[dict[str, Any]]:
    day = day or date.today()
    start_clock = _parse_clock(start_hour)
    end_clock = _parse_clock(end_hour)
    window_start = datetime.combine(day, start_clock)
    window_end = datetime.combine(day, end_clock)
    if window_end <= window_start:
        raise ValueError("Study window must end after it starts on the same day.")

    task_list = tasks if tasks is not None else database.get_tasks(include_done=False)
    task_list = [task for task in task_list if task.get("status") != "Done"]
    blocks = class_blocks if class_blocks is not None else database.get_class_blocks(day)
    busy = sorted(
        (
            max(window_start, datetime.fromisoformat(item["start_time"])),
            min(window_end, datetime.fromisoformat(item["end_time"])),
        )
        for item in blocks
        if datetime.fromisoformat(item["start_time"]) < window_end
        and datetime.fromisoformat(item["end_time"]) > window_start
    )
    free: list[tuple[datetime, datetime]] = []
    cursor = window_start
    for busy_start, busy_end in busy:
        if busy_start > cursor:
            free.append((cursor, busy_start))
        cursor = max(cursor, busy_end)
    if cursor < window_end:
        free.append((cursor, window_end))

    if use_ai and task_list:
        try:
            ordered = _ai_order(task_list, day, free, blocks)
        except Exception as exc:
            LOGGER.warning("AI schedule unavailable; using offline ordering: %s", exc)
            ordered = _offline_order(task_list)
    else:
        ordered = _offline_order(task_list)

    plan: list[dict[str, Any]] = []
    window_index = 0
    cursor = free[0][0] if free else window_end
    for task in ordered:
        duration = max(int(task.get("estimated_minutes", 30)), 1)
        while window_index < len(free):
            window_start_i, window_end_i = free[window_index]
            cursor = max(cursor, window_start_i)
            if cursor + timedelta(minutes=duration) <= window_end_i:
                break
            window_index += 1
            if window_index < len(free):
                cursor = free[window_index][0]
        if window_index >= len(free):
            break
        end = cursor + timedelta(minutes=duration)
        plan.append(
            {
                "task_id": int(task["id"]),
                "start_time": cursor.isoformat(timespec="minutes"),
                "end_time": end.isoformat(timespec="minutes"),
            }
        )
        cursor = end
    return plan
