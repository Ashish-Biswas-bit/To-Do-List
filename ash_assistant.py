"""OpenRouter and speech helpers for the Ash voice assistant."""

from __future__ import annotations

import asyncio
import io
import logging
import re
import tempfile
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import requests

import database

LOGGER = logging.getLogger(__name__)
KEYRING_SERVICE = "StudyFlow Planner"
KEYRING_USERNAME = "openrouter-api-key"
GROQ_STT_KEYRING_USERNAME = "groq-whisper-stt-key"
GROQ_TRANSCRIPT_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
FREE_MODELS = (
    "meta-llama/llama-3.3-70b-instruct:free",
    "google/gemini-2.0-flash-exp:free",
    "mistralai/mistral-small-3.1-24b-instruct:free",
    "openrouter/free",
)
TIMEZONE = ZoneInfo("Asia/Dhaka")
_SPEECH_LOCK = threading.Lock()
_SPEECH_ENGINE: Any | None = None
_ASSISTANT_MUSIC_LOCK = threading.Lock()
_ASSISTANT_MUSIC_ACTIVE = False
_ASSISTANT_CHANNEL: Any | None = None
_ACTIVE_WAKE_STREAM_LOCK = threading.Lock()
_ACTIVE_WAKE_STREAM: Any | None = None


def _keyring_module() -> Any:
    try:
        import keyring
    except ImportError as exc:
        raise RuntimeError(
            "Secure API-key storage is unavailable. Install the project requirements."
        ) from exc
    try:
        backend = keyring.get_keyring()
    except Exception as exc:
        raise RuntimeError("Could not access the system credential store.") from exc
    if getattr(backend, "priority", 0) <= 0:
        raise RuntimeError(
            "No secure system credential store is available for the OpenRouter API key."
        )
    return keyring


def get_api_key() -> str:
    try:
        value = _keyring_module().get_password(KEYRING_SERVICE, KEYRING_USERNAME)
    except Exception as exc:
        raise RuntimeError("Could not read the OpenRouter key from secure storage.") from exc
    return value or ""


def save_api_key(value: str) -> None:
    keyring = _keyring_module()
    try:
        if value.strip():
            keyring.set_password(KEYRING_SERVICE, KEYRING_USERNAME, value.strip())
        else:
            keyring.delete_password(KEYRING_SERVICE, KEYRING_USERNAME)
    except keyring.errors.PasswordDeleteError:
        return
    except Exception as exc:
        raise RuntimeError("Could not save the OpenRouter key to secure storage.") from exc


def get_groq_stt_key() -> str:
    try:
        value = _keyring_module().get_password(
            KEYRING_SERVICE, GROQ_STT_KEYRING_USERNAME
        )
    except Exception as exc:
        raise RuntimeError("Could not read the Groq STT key from secure storage.") from exc
    return value or ""


def save_groq_stt_key(value: str) -> None:
    keyring = _keyring_module()
    try:
        if value.strip():
            keyring.set_password(
                KEYRING_SERVICE,
                GROQ_STT_KEYRING_USERNAME,
                value.strip(),
            )
        else:
            keyring.delete_password(KEYRING_SERVICE, GROQ_STT_KEYRING_USERNAME)
    except keyring.errors.PasswordDeleteError:
        return
    except Exception as exc:
        raise RuntimeError("Could not save the Groq STT key to secure storage.") from exc


def build_schedule_context(now: datetime | None = None) -> str:
    local_now = now or datetime.now(TIMEZONE)
    local_now = (
        local_now.replace(tzinfo=TIMEZONE)
        if local_now.tzinfo is None
        else local_now.astimezone(TIMEZONE)
    )
    today = local_now.date()
    today_events: list[tuple[str, str]] = []
    busy_intervals: list[tuple[datetime, datetime]] = []

    category_names = {
        "class": "Class",
        "study": "Study session",
        "exam": "Exam",
        "project": "Project / work",
        "personal": "Personal task",
    }
    for item in database.get_classes_for_day(today):
        start = "All day" if item.get("all_day") else item["start_time"]
        end = "" if item.get("all_day") else f"–{item['end_time']}"
        today_events.append(
            (
                start,
                f"{category_names.get(item.get('event_type', 'class'), 'Schedule item')}: "
                f"{item['course']}{end}",
            )
        )
        if not item.get("all_day"):
            busy_intervals.append(
                (
                    datetime.combine(
                        today, datetime.strptime(item["start_time"], "%H:%M").time()
                    ),
                    datetime.combine(
                        today, datetime.strptime(item["end_time"], "%H:%M").time()
                    ),
                )
            )

    for item in database.get_schedules(today):
        if item.get("class_id") is not None:
            continue
        start = datetime.fromisoformat(item["start_time"])
        end = datetime.fromisoformat(item["end_time"])
        title = item.get("title") or category_names.get(item["event_type"], "Schedule item")
        kind = (
            item.get("category")
            if item.get("task_id") and item.get("category")
            else category_names.get(item["event_type"], "Schedule item")
        )
        today_events.append(
            (
                start.strftime("%H:%M"),
                f"{kind}: {title} ({start:%H:%M}–{end:%H:%M})",
            )
        )
        busy_intervals.append(
            (start.replace(tzinfo=None), end.replace(tzinfo=None))
        )

    tasks_today = database.get_tasks(include_done=False, on_date=today)
    for task in tasks_today:
        today_events.append(
            (
                "23:59",
                f"Due today: {task['title']} ({task['category']})",
            )
        )
    today_events.sort(key=lambda event: event[0])

    last_upcoming_day = today + timedelta(days=3)
    upcoming = [
        task
        for task in database.get_tasks(include_done=False)
        if task.get("deadline")
        and today < date.fromisoformat(task["deadline"]) <= last_upcoming_day
        and task.get("category") in {"Assignment", "Exam", "Exam / Deadline", "Class Test (CT)"}
    ]
    upcoming.sort(key=lambda task: (task["deadline"], task["title"].casefold()))

    today_text = "\n".join(f"{time}: {event}" for time, event in today_events)
    free_slots: list[str] = []
    workday_start = max(
        datetime.combine(today, datetime.strptime("08:00", "%H:%M").time()),
        local_now.replace(tzinfo=None),
    )
    workday_end = datetime.combine(today, datetime.strptime("22:00", "%H:%M").time())
    cursor = workday_start
    for busy_start, busy_end in sorted(busy_intervals):
        busy_start = max(workday_start, busy_start)
        busy_end = min(workday_end, busy_end)
        if busy_start > cursor:
            free_slots.append(f"{cursor:%H:%M}–{busy_start:%H:%M}")
        cursor = max(cursor, busy_end)
    if cursor < workday_end:
        free_slots.append(f"{cursor:%H:%M}–{workday_end:%H:%M}")
    upcoming_text = "\n".join(
        f"{task['deadline']}: {task['category']} — {task['title']}"
        for task in upcoming
    )
    return (
        f"Current local date: {local_now:%A, %B %d, %Y}\n"
        f"Current local time: {local_now:%I:%M %p} Asia/Dhaka\n"
        f"Today's schedule:\n{today_text or 'No events or tasks due today.'}\n"
        f"Potential free study slots (08:00–22:00, before considering breaks):\n"
        f"{', '.join(free_slots) or 'No clear free slot.'}\n"
        f"Assignments and exams due in the next three days:\n"
        f"{upcoming_text or 'None.'}"
    )


def normalize_api_base_url(base_url: str) -> str:
    cleaned = base_url.strip().rstrip("/")
    if not cleaned:
        raise ValueError("OpenRouter API Base URL cannot be empty.")
    if cleaned.casefold() == "https://openrouter.aiapi/v1":
        cleaned = "https://openrouter.ai/api/v1"
    elif cleaned.casefold().startswith("https://openrouter.aiapi/"):
        malformed_prefix = "https://openrouter.aiapi/"
        cleaned = "https://openrouter.ai/api/" + cleaned[len(malformed_prefix) :]
    if cleaned.endswith("/chat/completions"):
        cleaned = cleaned[: -len("/chat/completions")]
    if not cleaned.endswith("/api/v1"):
        cleaned = f"{cleaned}/api/v1"
    return cleaned


def _chat_completions_url(base_url: str) -> str:
    return f"{normalize_api_base_url(base_url)}/chat/completions"


def ask_openrouter(
    question: str,
    api_key: str,
    base_url: str,
    model: str,
    context: str | None = None,
) -> str:
    if not api_key.strip():
        raise RuntimeError("Add your OpenRouter API key in Settings before asking Ash.")
    if model not in FREE_MODELS:
        raise ValueError("Choose one of the listed OpenRouter free models.")
    prompt_context = context if context is not None else build_schedule_context()
    system_prompt = (
        "You are Ash, a smart personal study and schedule assistant. Use the supplied "
        "Asia/Dhaka date, time, and schedule as the source of truth; do not invent events. "
        "Answer in the same language as the user: conversational natural Bangla for Bangla "
        "or Banglish questions, and English for English questions. Return clean, spoken-friendly "
        "plain text only, with no markdown, headings, bullets, or asterisks. When relevant, "
        "summarize today's classes, identify free study time from the schedule, remind about "
        "due assignments, and say what task comes next. Be concise and clear.\n\n"
        f"Schedule context:\n{prompt_context}"
    )
    endpoint = _chat_completions_url(base_url)
    headers = {
        "Authorization": f"Bearer {api_key.strip()}",
        "HTTP-Referer": "http://localhost",
        "X-Title": "StudyFlow Planner",
    }

    models = list(dict.fromkeys((model, FREE_MODELS[1], "openrouter/free")))
    last_issue = "No model returned a response."
    for model_name in models:
        response = requests.post(
            endpoint,
            headers=headers,
            json={
                "model": model_name,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": question.strip()},
                ],
                "temperature": 0.4,
            },
            timeout=(5, 45),
        )
        if response.status_code == 401:
            raise RuntimeError(
                "OpenRouter returned HTTP 401 Unauthorized. Check your API key."
            )
        if response.status_code in {429, 404, 503}:
            last_issue = (
                f"HTTP {response.status_code} {response.reason or 'error'} "
                f"from {model_name}"
            )
            LOGGER.warning("OpenRouter fallback: %s", last_issue)
            continue
        response.raise_for_status()
        try:
            payload = response.json()
            choices = payload.get("choices", []) if isinstance(payload, dict) else []
            message = choices[0].get("message", {}) if choices else {}
            content = message.get("content") if isinstance(message, dict) else None
        except (AttributeError, IndexError, TypeError, ValueError):
            content = None
        if isinstance(content, str) and content.strip():
            return content.strip()
        last_issue = f"{model_name} returned an empty response."
        LOGGER.warning("OpenRouter fallback: %s", last_issue)
    raise RuntimeError(
        f"No configured free OpenRouter model could answer. Last result: {last_issue}"
    )


def _speech_recognition_module() -> Any:
    try:
        import speech_recognition as sr
    except ImportError as exc:
        raise RuntimeError("SpeechRecognition is not installed.") from exc
    return sr


def _recognize_google(
    audio: Any, recognizer: Any, language: str, sr: Any
) -> tuple[str | None, Exception | None]:
    try:
        transcript = recognizer.recognize_google(audio, language=language).strip()
    except sr.UnknownValueError:
        return None, None
    except sr.RequestError as exc:
        LOGGER.warning(
            "Google STT request failed (%s): %s",
            type(exc).__name__,
            str(exc),
        )
        return None, exc
    return (transcript or None), None


def _recognize_with_groq(audio: Any, api_key: str) -> str:
    wav_buffer = io.BytesIO(audio.get_wav_data())
    try:
        response = requests.post(
            GROQ_TRANSCRIPT_URL,
            headers={"Authorization": f"Bearer {api_key.strip()}"},
            data={"model": "whisper-large-v3"},
            files={"file": ("ash-command.wav", wav_buffer, "audio/wav")},
            timeout=(5, 45),
        )
    finally:
        wav_buffer.close()
    response.raise_for_status()
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError("Groq STT returned invalid JSON.") from exc
    transcript = payload.get("text") if isinstance(payload, dict) else None
    if not isinstance(transcript, str) or not transcript.strip():
        raise RuntimeError("Groq STT returned an empty transcript.")
    return transcript.strip()


def _recognize_offline(
    audio: Any, recognizer: Any, sr: Any
) -> str | None:
    try:
        transcript = recognizer.recognize_sphinx(audio).strip()
    except sr.UnknownValueError:
        return None
    except sr.RequestError as exc:
        LOGGER.debug(
            "Offline PocketSphinx is unavailable (%s): %s",
            type(exc).__name__,
            str(exc),
        )
        return None
    return transcript or None


def _get_groq_stt_key_for_fallback() -> str:
    try:
        return get_groq_stt_key()
    except RuntimeError as exc:
        LOGGER.warning(
            "Could not access optional Groq STT credentials (%s): %s",
            type(exc).__name__,
            str(exc),
        )
        return ""


def _recognize(audio: Any, recognizer: Any, groq_api_key: str = "") -> str:
    sr = _speech_recognition_module()
    request_errors: list[Exception] = []
    for language in ("en-US", "bn-BD"):
        transcript, error = _recognize_google(audio, recognizer, language, sr)
        if transcript:
            return transcript
        if error is not None:
            request_errors.append(error)

    api_key = groq_api_key or _get_groq_stt_key_for_fallback()
    if api_key:
        try:
            return _recognize_with_groq(audio, api_key)
        except (requests.RequestException, RuntimeError) as exc:
            LOGGER.warning(
                "Groq STT request failed (%s): %s",
                type(exc).__name__,
                str(exc),
            )
            request_errors.append(exc)

    offline_transcript = _recognize_offline(audio, recognizer, sr)
    if offline_transcript:
        return offline_transcript
    if request_errors:
        details = "; ".join(
            f"{type(error).__name__}: {error}" for error in request_errors
        )
        raise RuntimeError(f"Speech recognition service failed: {details}") from request_errors[-1]
    return ""


_WAKE_WORD_PATTERN = re.compile(
    r"(?<!\w)(?:hey[\s,]+ash|hi[\s,]+ash|he[\s,]+ash|hey[\s,]+aish|"
    r"hay[\s,]+ash|hey[\s,]+as|hey[\s,]+s|ok[\s,]+ash|"
    r"ash(?=[,،]|\b)|aish|ei[\s,]+ash|"
    r"হেয়ার|হেয়ার|হে[\s,]+আস|হে[\s,]+আশ|হেই[\s,]+আশ|"
    r"হেই[\s,]+অ্যাশ|হে[\s,]+অ্যাশ|এই[\s,]+অ্যাশ|এশ|অ্যাশ)(?!\w)",
    re.IGNORECASE,
)


def extract_wake_command(text: str) -> str | None:
    match = _WAKE_WORD_PATTERN.search(text)
    if match is None:
        return None
    return text[match.end() :].strip(" \t,.;:!?-")


def _has_wake_word(text: str) -> bool:
    return extract_wake_command(text) is not None


def needs_follow_up(command: str) -> bool:
    return len(command.split()) < 2


def _recognize_wake_word(
    audio: Any, recognizer: Any, groq_api_key: str = ""
) -> str:
    sr = _speech_recognition_module()
    request_errors: list[Exception] = []
    transcripts: list[str] = []
    for language in ("en-US", "bn-BD"):
        transcript, error = _recognize_google(audio, recognizer, language, sr)
        if transcript:
            transcripts.append(transcript)
            if _has_wake_word(transcript):
                return transcript
        if error is not None:
            request_errors.append(error)
    if transcripts:
        return transcripts[0]

    api_key = groq_api_key or _get_groq_stt_key_for_fallback()
    if api_key:
        try:
            transcript = _recognize_with_groq(audio, api_key)
            if transcript:
                return transcript
        except (requests.RequestException, RuntimeError) as exc:
            LOGGER.warning(
                "Groq STT request failed (%s): %s",
                type(exc).__name__,
                str(exc),
            )
            request_errors.append(exc)

    offline_transcript = _recognize_offline(audio, recognizer, sr)
    if offline_transcript:
        return offline_transcript
    if request_errors:
        details = "; ".join(
            f"{type(error).__name__}: {error}" for error in request_errors
        )
        raise RuntimeError(f"Speech recognition service failed: {details}") from request_errors[-1]
    return ""


class _WakeListenerStopped(Exception):
    pass


class _StopAwareStream:
    def __init__(self, stream: Any, stop_event: threading.Event) -> None:
        self._stream = stream
        self._stop_event = stop_event
        self._lock = threading.Lock()
        self._closed = False

    def read(self, size: int) -> bytes:
        with self._lock:
            if self._closed or self._stop_event.is_set():
                raise _WakeListenerStopped()
            stream = self._stream
        return stream.read(size)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            stream = self._stream
        stream.close()


def stop_wake_listener() -> None:
    with _ACTIVE_WAKE_STREAM_LOCK:
        stream = _ACTIVE_WAKE_STREAM
    if stream is not None:
        stream.close()


def _print_heard(transcript: str) -> None:
    try:
        print(f"[Ash Heard]: {transcript}", flush=True)
    except UnicodeEncodeError:
        safe_transcript = transcript.encode("ascii", "backslashreplace").decode("ascii")
        print(f"[Ash Heard]: {safe_transcript}", flush=True)


def listen_for_wake_word(
    stop_event: threading.Event,
    busy_event: threading.Event,
    microphone_lock: threading.Lock,
    on_wake: Any,
    on_error: Any,
    on_heard: Any | None = None,
    direct_mode_enabled: Callable[[], bool] | None = None,
) -> None:
    global _ACTIVE_WAKE_STREAM
    try:
        import speech_recognition as sr
    except ImportError as exc:
        on_error(
            "Wake-word listening is unavailable. Install SpeechRecognition with its audio extra."
        )
        return

    recognizer = sr.Recognizer()
    recognizer.pause_threshold = 0.8
    recognizer.non_speaking_duration = 0.4
    wake_stream: _StopAwareStream | None = None
    try:
        with sr.Microphone(sample_rate=16000) as source:
            wake_stream = _StopAwareStream(source.stream, stop_event)
            source.stream = wake_stream
            with _ACTIVE_WAKE_STREAM_LOCK:
                _ACTIVE_WAKE_STREAM = wake_stream
            recognizer.dynamic_energy_threshold = True
            recognizer.adjust_for_ambient_noise(source, duration=0.5)
            conversation_until = 0.0
            while not stop_event.is_set():
                if busy_event.wait(0.1):
                    continue
                try:
                    with microphone_lock:
                        if stop_event.is_set() or busy_event.is_set():
                            continue
                        audio = recognizer.listen(
                            source, timeout=1, phrase_time_limit=7
                        )
                except sr.WaitTimeoutError:
                    continue
                if stop_event.is_set() or busy_event.is_set():
                    continue
                try:
                    transcript = _recognize_wake_word(audio, recognizer)
                except RuntimeError as exc:
                    LOGGER.warning(
                        "Ash transcription failed (%s): %s",
                        type(exc).__name__,
                        str(exc),
                    )
                    if on_heard is not None:
                        on_heard(f"Transcription failed: {exc}")
                    continue
                if not transcript:
                    continue
                _print_heard(transcript)
                if on_heard is not None:
                    on_heard(transcript)
                has_wake_word = _has_wake_word(transcript)
                is_follow_up = (
                    len(transcript.split()) > 1
                    and time.monotonic() < conversation_until
                )
                direct_mode = (
                    len(transcript.split()) > 1
                    and direct_mode_enabled is not None
                    and direct_mode_enabled()
                )
                if has_wake_word or is_follow_up or direct_mode:
                    busy_event.set()
                    on_wake(source, recognizer, transcript)
                    conversation_until = time.monotonic() + 15
    finally:
        with _ACTIVE_WAKE_STREAM_LOCK:
            if _ACTIVE_WAKE_STREAM is wake_stream:
                _ACTIVE_WAKE_STREAM = None


def listen_after_wake(
    source: Any,
    recognizer: Any,
    stop_event: threading.Event,
) -> str:
    audio = recognizer.listen(source, timeout=6, phrase_time_limit=6)
    if stop_event.is_set():
        return ""
    return _recognize(audio, recognizer, _get_groq_stt_key_for_fallback()).strip()


def play_listening_chime() -> None:
    try:
        import winsound

        winsound.MessageBeep(winsound.MB_OK)
    except (ImportError, RuntimeError):
        LOGGER.debug("Could not play the listening chime.", exc_info=True)


def speak_reply(text: str, stop_event: threading.Event) -> None:
    try:
        _speak_with_edge_tts(text, stop_event)
    except Exception:
        if stop_event.is_set():
            return
        LOGGER.info("edge-TTS speech unavailable; using offline speech.", exc_info=True)
        _speak_offline(text, stop_event)


def speak_offline(text: str, stop_event: threading.Event) -> None:
    _speak_offline(text, stop_event)


def _speak_with_edge_tts(text: str, stop_event: threading.Event) -> None:
    global _ASSISTANT_CHANNEL, _ASSISTANT_MUSIC_ACTIVE
    import edge_tts
    import pygame

    voice = (
        "bn-BD-NabanitaNeural"
        if re.search(r"[\u0980-\u09ff]", text)
        else "en-US-AriaNeural"
    )

    async def synthesize(path: str) -> None:
        await edge_tts.Communicate(text, voice).save(path)

    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as audio:
        path = Path(audio.name)
    try:
        asyncio.run(synthesize(str(path)))
        if stop_event.is_set():
            return
        if not pygame.mixer.get_init():
            pygame.mixer.init()
        if pygame.mixer.music.get_busy():
            sound = pygame.mixer.Sound(str(path))
            channel = pygame.mixer.Channel(2)
            with _ASSISTANT_MUSIC_LOCK:
                if stop_event.is_set():
                    return
                _ASSISTANT_CHANNEL = channel
            try:
                channel.play(sound)
                while channel.get_busy() and not stop_event.wait(0.1):
                    pass
            finally:
                if stop_event.is_set():
                    channel.stop()
                with _ASSISTANT_MUSIC_LOCK:
                    if _ASSISTANT_CHANNEL is channel:
                        _ASSISTANT_CHANNEL = None
            return
        with _ASSISTANT_MUSIC_LOCK:
            if stop_event.is_set():
                return
            _ASSISTANT_MUSIC_ACTIVE = True
        try:
            pygame.mixer.music.load(str(path))
            pygame.mixer.music.play()
            while pygame.mixer.music.get_busy() and not stop_event.wait(0.1):
                pass
        finally:
            try:
                pygame.mixer.music.stop()
                pygame.mixer.music.unload()
            except pygame.error:
                LOGGER.debug("Could not unload assistant audio.", exc_info=True)
            with _ASSISTANT_MUSIC_LOCK:
                _ASSISTANT_MUSIC_ACTIVE = False
    finally:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def _speak_offline(text: str, stop_event: threading.Event) -> None:
    global _SPEECH_ENGINE
    import pyttsx3

    if stop_event.is_set():
        return
    engine = pyttsx3.init()
    with _SPEECH_LOCK:
        _SPEECH_ENGINE = engine
    try:
        engine.say(text)
        engine.runAndWait()
    finally:
        engine.stop()
        with _SPEECH_LOCK:
            if _SPEECH_ENGINE is engine:
                _SPEECH_ENGINE = None


def stop_speech() -> None:
    global _ASSISTANT_CHANNEL, _ASSISTANT_MUSIC_ACTIVE
    with _SPEECH_LOCK:
        engine = _SPEECH_ENGINE
    if engine is not None:
        engine.stop()
    try:
        import pygame
    except ImportError:
        LOGGER.debug("Could not stop assistant audio.", exc_info=True)
        return
    with _ASSISTANT_MUSIC_LOCK:
        channel = _ASSISTANT_CHANNEL
        music_active = _ASSISTANT_MUSIC_ACTIVE
    try:
        if channel is not None:
            channel.stop()
        if music_active and pygame.mixer.get_init():
            pygame.mixer.music.stop()
            pygame.mixer.music.unload()
    except pygame.error:
        LOGGER.debug("Could not stop assistant audio.", exc_info=True)
