# Smart To-Do and Weekly Study Planner

A Python desktop app for managing academic tasks, recurring classes, dated schedule blocks, and daily study plans. It uses a CustomTkinter interface, a local SQLite database, optional OpenAI-compatible scheduling, and background desktop and voice reminders.

## Features

- Saturday–Friday weekly timetable with color-coded days and multi-slot lab blocks.
- Universal schedule manager for classes, study sessions, assignments, projects, deadlines, and personal tasks, with priority and one-time, weekly, daily, or custom-day recurrence.
- Assignments use a submission-date-only form and receive due-date badges plus same-day 9:00 AM and 6:00 PM reminders.
- Schedule time controls use explicit 12-hour AM/PM selectors while SQLite retains sortable 24-hour times.
- All-day flexible tasks can be added to the AI task planner; timed and recurring items stay as schedule blocks.
- Separate `Add/Edit Schedule` and `All Tasks` pages, with category filters, search, task completion, and edit/delete controls.
- Attach checklist notes to any task or class from the schedule manager.
- Seeded fixed university classes are stored as protected records and are not overwritten by AI planning.
- Daily AI-assisted scheduling works around classes and manually adjusted study blocks. If the API is unavailable or not configured, the planner falls back to local priority ordering.
- Configurable day/hour/minute alert lead times for classes, assignments, exams, study sessions, projects, and personal tasks.
- APScheduler rebuilds one-time reminder jobs from SQLite at startup and after item or alert-setting changes. Reminders use the `Asia/Dhaka` timezone; date-only deadlines alert at 9:00 AM, and assignment reminders retain the same-day 6:00 PM alert.
- Stoppable alarm popups with a looping custom or generated WAV ringtone, desktop notification, edge-TTS speech, pyttsx3 fallback, and five-minute snooze.
- Hands-free Ash Assistant with the Hey Ash wake word, Bangla/English voice input and replies, and OpenRouter free-model schedule context.
- System-tray support, dark/light/system appearance modes, task deadlines, and quick notes/sub-tasks.
- Local persistence in `study_planner.db`; database migrations and fixed-class seeding run when the app starts.

## Requirements

- Windows
- Python 3.10 or later

Install the project dependencies from [requirements.txt](requirements.txt):

```powershell
py -3.10 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

## Run

```powershell
python main.py
```

The app creates or migrates `study_planner.db` beside the Python files and writes runtime logs to `study_planner.log`. Existing database records are retained during migration.

## Optional AI scheduling

AI ordering uses an OpenAI-compatible Chat Completions API. Set the API key in PowerShell before starting the app:

```powershell
$env:OPENAI_API_KEY = "your-api-key"
```

Optional configuration:

```powershell
$env:OPENAI_BASE_URL = "https://api.openai.com/v1/chat/completions"
$env:OPENAI_MODEL = "gpt-4o-mini"
```

When these variables are not configured, the planner still creates schedules using its offline task-ordering logic.

## Reminders and voice

The app schedules upcoming events from SQLite in the `Asia/Dhaka` timezone and displays a Plyer notification. Settings control category-specific lead times and the optional looping alarm sound; without a selected file, the app generates a WAV alarm. The alarm popup can stop the ringtone and speech or snooze for five minutes. Speech uses edge-TTS and falls back to pyttsx3 if online speech is unavailable. The spoken name defaults to **Ashish** and can be changed in Settings. Closing or minimizing the window keeps the app available in the system tray; use the tray menu to reopen or quit.

## Ash voice assistant

Install dependencies from `requirements.txt`, then add an OpenRouter API key under Settings → Ash Assistant. The OpenRouter key and optional Groq Whisper STT key are stored using the operating system credential manager; the base URL, free-model selection, direct-conversation mode, and enabled state are stored in SQLite. The **AI Study Schedule** generator uses the same saved OpenRouter credentials and model, with `OPENAI_API_KEY`, `OPENAI_BASE_URL`, and `OPENAI_MODEL` as fallbacks. Ash voice is enabled by default and resumes listening automatically on startup; use the **Ash: Enabled / Ash: Disabled** navbar toggle to persistently control microphone access. Say “Hey Ash” followed by your question, or pause after the wake word and ask once the chime sounds. Ash also accepts Bangla phonetic wake-word variants and remains ready for follow-up questions for 15 seconds after replying. Enable **Direct Mode (No Wake-Word Required)** in Settings to send recognized speech longer than one word to Ash without a wake phrase. Speech is captured as 16 kHz audio and recognized with Google’s `en-US`/`bn-BD` service, with optional Groq Whisper and local PocketSphinx fallbacks. Online recognition requires internet access; install PocketSphinx separately to enable offline recognition. Normal silence or unintelligible audio does not display a toast. Ash sends the current Asia/Dhaka schedule and nearby assignment/exam deadlines to the selected OpenRouter model. Replies are shown in a dismissible card and spoken with edge-TTS, with pyttsx3 as an offline fallback.

## Project modules

| File | Purpose |
| --- | --- |
| [main.py](main.py) | Application startup, navigation, pages, and UI event handling |
| [database.py](database.py) | SQLite schema, migrations, fixed-class seeding, and persistence |
| [ai_planner.py](ai_planner.py) | AI-assisted and offline daily study scheduling |
| [scheduler_voice.py](scheduler_voice.py) | Background reminders, desktop notifications, and speech |
| [ash_assistant.py](ash_assistant.py) | OpenRouter requests, schedule context, microphone capture, and assistant speech |
| [ui_components.py](ui_components.py) | Shared UI components, colors, and sidebar |

`ai_scheduler.py`, `voice_notifier.py`, and `ui_views.py` remain as compatibility modules for the original module names.
