"""Conflict-aware daily study planning with Google Gemini support."""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import date, datetime, time, timedelta
from typing import Any

import requests

import ash_assistant
import database

LOGGER = logging.getLogger(__name__)
PRIORITY_WEIGHTS = {"High": 3, "Medium": 2, "Low": 1}


def _ai_settings() -> tuple[str, str]:
    try:
        settings = database.get_settings()
    except sqlite3.Error as exc:
        raise RuntimeError("Could not read saved Gemini settings.") from exc

    try:
        api_key = ash_assistant.get_gemini_api_key().strip()
    except RuntimeError as exc:
        LOGGER.warning("Could not read the Gemini key; trying backup providers: %s", exc)
        api_key = ""

    model = str(
        settings.get("gemini_model", ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL)
    ).strip()
    return api_key, model or ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL


def _parse_clock(value: str) -> time:
    try:
        parsed = time.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValueError("Study hours must use 24-hour HH:MM format.") from exc
    if parsed.second or parsed.microsecond:
        raise ValueError("Use HH:MM time without seconds.")
    return parsed


def _planner_local_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is not None:
        return parsed.astimezone(ash_assistant.TIMEZONE).replace(tzinfo=None)
    return parsed


def _offline_order(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    category_weight = {
        "Assignment / Deadline": 5,
        "Exam": 5,
        "Exam / Deadline": 5,
        "Class Test (CT)": 4,
        "Assignment": 3,
        "Project / Work": 3,
        "Study": 3,
        "Homework": 2,
        "Personal": 1,
        "Class / Academic": 2,
        "Study / Reading": 3,
        "Work / Project": 3,
        "Gaming / Entertainment": 1,
        "Outing / Hangout": 1,
        "Fitness / Health": 2,
        "Personal / Daily Habit": 1,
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
    pending = [
        task
        for task in available
        if str(task.get("status") or "").casefold()
        not in {"done", "completed", "incomplete"}
    ]
    return _offline_order(pending)[0] if pending else None


def _ai_order(
    tasks: list[dict[str, Any]],
    day: date,
    free_windows: list[tuple[datetime, datetime]],
    class_blocks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    api_key, model = _ai_settings()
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
    by_id = {int(task["id"]): task for task in tasks}
    models = ash_assistant.get_google_gemini_model_chain(model) if api_key else []
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }
    system_prompt = (
        "Return only a valid JSON object with task_ids as an ordered array of "
        "the supplied task IDs. Never invent IDs."
    )

    def ordered_from_ids(identifiers: object) -> list[dict[str, Any]] | None:
        if not isinstance(identifiers, list):
            return None
        ordered: list[dict[str, Any]] = []
        seen: set[int] = set()
        for identifier in identifiers:
            if (
                isinstance(identifier, int)
                and identifier in by_id
                and identifier not in seen
            ):
                ordered.append(by_id[identifier])
                seen.add(identifier)
        ordered.extend(
            task
            for task in _offline_order(tasks)
            if int(task["id"]) not in seen
        )
        return ordered

    last_issue = "No model returned a valid task order."
    for model_name in models:
        request_url = ash_assistant.google_gemini_generate_content_url(model_name)
        request_payload = {
            "systemInstruction": {
                "parts": [
                    {
                        "text": system_prompt
                    }
                ]
            },
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.2,
                "maxOutputTokens": 800,
                "thinkingConfig": {"thinkingBudget": 0},
                "responseMimeType": "application/json",
            },
        }
        try:
            response = requests.post(
                request_url,
                params={"key": api_key.strip()},
                headers=headers,
                json=request_payload,
                timeout=(6, 25),
            )
            response_body = getattr(response, "text", "")
            if (
                response.status_code == 400
                and "thinking" in str(response_body).casefold()
            ):
                retry_payload = {
                    **request_payload,
                    "generationConfig": {
                        key: value
                        for key, value in request_payload["generationConfig"].items()
                        if key != "thinkingConfig"
                    },
                }
                LOGGER.info(
                    "Gemini schedule model %s rejected thinkingConfig; retrying without it.",
                    model_name,
                )
                response = requests.post(
                    request_url,
                    params={"key": api_key.strip()},
                    headers=headers,
                    json=retry_payload,
                    timeout=(6, 25),
                )
        except requests.RequestException as exc:
            last_issue = (
                f"{type(exc).__name__}: "
                f"{ash_assistant._redact_api_key(str(exc), api_key.strip())}"
            )
            LOGGER.warning("AI schedule request failed: %s", last_issue)
            break
        if response.status_code >= 400:
            last_issue = ash_assistant._google_gemini_error_detail(
                response, model_name
            )
            LOGGER.warning("Google Gemini schedule model fallback: %s", last_issue)
            if response.status_code in {401, 403}:
                break
            if response.status_code in {408, 429, 500, 502, 503, 504}:
                break
            if response.status_code in {400, 404, 408, 429, 500, 502, 503, 504}:
                continue
            response.raise_for_status()
        try:
            payload = response.json()
            content = ash_assistant.extract_google_gemini_text(payload)
        except (AttributeError, IndexError, TypeError, ValueError):
            content = None
        if not isinstance(content, str) or not content.strip():
            last_issue = f"{model_name} returned an empty response."
            LOGGER.warning("AI schedule model fallback: %s", last_issue)
            continue
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError:
            last_issue = f"{model_name} returned invalid JSON."
            LOGGER.warning("AI schedule model fallback: %s", last_issue)
            continue
        identifiers = parsed.get("task_ids") if isinstance(parsed, dict) else None
        ordered = ordered_from_ids(identifiers)
        if ordered is None:
            last_issue = f"{model_name} returned no task_ids list."
            LOGGER.warning("AI schedule model fallback: %s", last_issue)
            continue
        return ordered

    try:
        groq_api_key = ash_assistant.get_groq_stt_key().strip()
    except RuntimeError as exc:
        LOGGER.warning("Could not read the saved Groq key: %s", exc)
        groq_api_key = ""
    if groq_api_key:
        try:
            groq_content = ash_assistant.ask_groq_chat(
                prompt,
                groq_api_key,
                system_prompt,
                structured_output=True,
            )
            parsed = json.loads(groq_content)
            identifiers = parsed.get("task_ids") if isinstance(parsed, dict) else None
            ordered = ordered_from_ids(identifiers)
            if ordered is not None:
                LOGGER.info("AI schedule ordering used Groq backup.")
                return ordered
            last_issue = "Groq returned no task_ids list."
        except json.JSONDecodeError:
            last_issue = "Groq returned invalid task-order JSON."
        except (ash_assistant.GroqUnavailableError, requests.RequestException) as exc:
            last_issue = str(exc)
        LOGGER.warning("Groq schedule fallback failed: %s", last_issue)
    raise RuntimeError(f"No available AI model could order tasks. {last_issue}")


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
    task_list = [
        task
        for task in task_list
        if str(task.get("status") or "").casefold()
        not in {"done", "completed", "incomplete"}
    ]
    blocks = class_blocks if class_blocks is not None else database.get_class_blocks(day)
    planner_blocks: list[dict[str, Any]] = []
    busy: list[tuple[datetime, datetime]] = []
    for item in blocks:
        block_start = _planner_local_datetime(item["start_time"])
        block_end = _planner_local_datetime(item["end_time"])
        planner_blocks.append(
            {
                **item,
                "start_time": block_start.isoformat(timespec="minutes"),
                "end_time": block_end.isoformat(timespec="minutes"),
            }
        )
        if block_start < window_end and block_end > window_start:
            busy.append(
                (
                    max(window_start, block_start),
                    min(window_end, block_end),
                )
            )
    busy.sort()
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
            ordered = _ai_order(task_list, day, free, planner_blocks)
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
