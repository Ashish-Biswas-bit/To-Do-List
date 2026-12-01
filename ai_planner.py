"""Conflict-aware daily study planning with optional OpenAI-compatible API support."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from datetime import date, datetime, time, timedelta
from typing import Any

import requests

import ash_assistant
import database

LOGGER = logging.getLogger(__name__)
PRIORITY_WEIGHTS = {"High": 3, "Medium": 2, "Low": 1}
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"


def _ai_settings() -> tuple[str, str, str]:
    try:
        settings = database.get_settings()
    except sqlite3.Error as exc:
        LOGGER.warning(
            "Could not read saved AI settings; checking environment variables: %s",
            exc,
        )
        settings = {}

    try:
        api_key = ash_assistant.get_api_key().strip()
    except RuntimeError as exc:
        LOGGER.warning(
            "Could not read the OpenRouter key from secure storage; "
            "checking OPENAI_API_KEY: %s",
            exc,
        )
        api_key = ""
    api_key = api_key or os.getenv("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "AI API key is not set in Settings or OPENAI_API_KEY."
        )

    base_url = (
        settings.get("openrouter_base_url", "").strip()
        or os.getenv("OPENAI_BASE_URL", "").strip()
        or DEFAULT_OPENAI_BASE_URL
    ).rstrip("/")
    if (
        ash_assistant.is_openrouter_endpoint(base_url)
        or ash_assistant.is_google_gemini_endpoint(base_url)
    ):
        base_url = ash_assistant.normalize_api_base_url(base_url)
    is_google_gemini = ash_assistant.is_google_gemini_endpoint(base_url)
    if not is_google_gemini and not base_url.endswith("/chat/completions"):
        base_url = f"{base_url}/chat/completions"
    is_openrouter = ash_assistant.is_openrouter_endpoint(base_url)
    is_google_gemini = ash_assistant.is_google_gemini_endpoint(base_url)
    default_model = (
        ash_assistant.DEFAULT_OPENROUTER_MODEL
        if is_openrouter
        else ash_assistant.DEFAULT_GOOGLE_GEMINI_MODEL
        if is_google_gemini
        else DEFAULT_OPENAI_MODEL
    )
    model = (
        settings.get("openrouter_model", "").strip()
        or os.getenv("OPENAI_MODEL", "").strip()
        or default_model
    )
    if is_google_gemini and (
        model == ash_assistant.DEFAULT_OPENROUTER_MODEL
        or model.endswith(":free")
    ):
        model = default_model
    return base_url, api_key, model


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
    endpoint, api_key, model = _ai_settings()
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
    is_google_gemini = ash_assistant.is_google_gemini_endpoint(endpoint)
    is_openrouter = ash_assistant.is_openrouter_endpoint(endpoint)
    if is_openrouter:
        models = ash_assistant.get_openrouter_model_chain(
            model,
            endpoint,
            api_key,
        )
    elif is_google_gemini:
        models = ash_assistant.get_google_gemini_model_chain(model)
    else:
        models = [model]
    headers = {"Authorization": f"Bearer {api_key}"}
    if is_openrouter:
        headers.update(
            {
                "HTTP-Referer": "http://localhost",
                "X-Title": "StudyFlow Planner",
            }
        )
    elif is_google_gemini:
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        }
    else:
        headers["Content-Type"] = "application/json"
    last_issue = "No model returned a valid task order."
    model_index = 0
    all_models_not_found = is_google_gemini
    live_models_added = False
    while model_index < len(models):
        model_name = models[model_index]
        model_index += 1
        if is_google_gemini:
            request_url = ash_assistant.google_gemini_generate_content_url(
                endpoint, model_name
            )
            request_payload = {
                "systemInstruction": {
                    "parts": [
                        {
                            "text": (
                                "Return only a valid JSON object with task_ids as "
                                "an ordered array of the supplied task IDs. Never "
                                "invent IDs."
                            )
                        }
                    ]
                },
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.2,
                    "maxOutputTokens": 800,
                    "responseMimeType": "application/json",
                },
            }
        else:
            request_url = endpoint
            request_payload = {
                "model": model_name,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.2,
                "max_tokens": 800,
                "response_format": {"type": "json_object"},
            }
            if is_openrouter:
                request_payload["reasoning"] = {"effort": "none"}
        try:
            response = requests.post(
                request_url,
                headers=headers,
                json=request_payload,
                timeout=(4, 10) if is_google_gemini else (4, 12),
            )
        except requests.RequestException as exc:
            last_issue = f"{type(exc).__name__}: {exc}"
            LOGGER.warning("AI schedule request failed: %s", last_issue)
            break
        if response.status_code >= 400:
            response_body = getattr(response, "text", "")
            if not isinstance(response_body, str):
                response_body = ""
            response_body = response_body[:300]
            last_issue = (
                f"HTTP {response.status_code} {response.reason or 'error'} "
                f"from {model_name}"
            )
            if is_google_gemini:
                LOGGER.warning(
                    "Google Gemini schedule model fallback: %s; response: %s",
                    last_issue,
                    response_body,
                )
                if response.status_code in {408, 429, 500, 502, 503, 504}:
                    all_models_not_found = False
                    break
            if response.status_code in {400, 404, 408, 429, 500, 502, 503, 504}:
                if response.status_code != 404:
                    all_models_not_found = False
                if (
                    is_google_gemini
                    and response.status_code == 404
                    and model_index == len(models)
                    and all_models_not_found
                    and not live_models_added
                ):
                    live_models = [
                        live_model
                        for live_model in ash_assistant.get_live_google_gemini_models(
                            api_key
                        )
                        if live_model not in models
                    ][:3]
                    models.extend(live_models)
                    live_models_added = True
                continue
            response.raise_for_status()
        all_models_not_found = False
        try:
            payload = response.json()
            if is_google_gemini:
                content = ash_assistant.extract_google_gemini_text(payload)
            else:
                choices = payload.get("choices", []) if isinstance(payload, dict) else []
                message = choices[0].get("message", {}) if choices else {}
                content = message.get("content") if isinstance(message, dict) else None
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
        if not isinstance(identifiers, list):
            last_issue = f"{model_name} returned no task_ids list."
            LOGGER.warning("AI schedule model fallback: %s", last_issue)
            continue
        ordered = []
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
