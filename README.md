# StudyFlow

A Python desktop app for managing classes, work, study, health, entertainment, habits, and dated schedule blocks. It uses a CustomTkinter interface, a local SQLite database, optional Google Gemini planning, and background desktop and voice reminders.

## Features

- Saturday–Friday weekly routine with six full-day blocks from 6:00 AM to midnight.
- Overlapping schedule items are saved and displayed as vertically stacked, category-colored cards with independent edit and delete controls.
- Eight lifestyle categories cover academics, study, work, deadlines, gaming, outings, fitness, and personal habits.
- Schedule cards display exact 12-hour time ranges and completed/incomplete markers.
- Universal schedule manager supports priority and one-time, weekly, daily, or custom-day recurrence.
- Daily History provides date navigation, completion KPIs, chronological records, and manual status changes. SQLite stores durable occurrence snapshots independently of active tasks and schedules.
- Assignments use a submission-date-only form and receive due-date badges plus same-day 9:00 AM and 6:00 PM reminders.
- Schedule time controls use explicit 12-hour AM/PM selectors while SQLite retains sortable 24-hour times.
- All-day flexible tasks can be added to the AI task planner; timed and recurring items stay as schedule blocks.
- Separate `Add/Edit Schedule` and `All Tasks` pages, with category filters, search, task completion, and edit/delete controls.
- Attach checklist notes to any task or class from the schedule manager.
- New installations start with an empty schedule; users can add recurring classes, one-time events, and tasks to suit their own routine.
- The AI Smart Planner works around classes and manually adjusted blocks. If the API is unavailable or not configured, the planner falls back to local priority ordering.
- Configurable day/hour/minute alert lead times for classes, assignments, exams, study sessions, projects, and personal tasks.
- APScheduler rebuilds one-time reminder jobs from SQLite at startup and after item or alert-setting changes. Reminders use the `Asia/Dhaka` timezone; date-only deadlines alert at 9:00 AM, and assignment reminders retain the same-day 6:00 PM alert.
- Stoppable alarm popups with a looping custom or generated WAV ringtone, desktop notification, edge-TTS speech, pyttsx3 fallback, and five-minute snooze.
- Task schedules alarm at their start time and receive end-time Ash voice check-ins. Completion, incomplete status, and extensions are saved to task history; manual check-in buttons remain available.
- Hands-free Ash Assistant supports Bangla, Banglish, and English schedule queries plus voice-based schedule add, edit, and cancel commands through the configured AI provider.
- System-tray support, dark/light/system appearance modes, task deadlines, and quick notes/sub-tasks.
- Persistent `%APPDATA%\StudyFlow` storage; database schema migrations run when the app starts.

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

On Windows, the app stores its database and runtime log in `%APPDATA%\StudyFlow`. On first startup, it copies an existing source-folder database into the persistent data directory with SQLite's backup API, preserving existing records before applying the normal schema migrations. Fresh databases contain no preloaded schedule items. Bundled read-only assets are resolved from the PyInstaller bundle; user data remains outside the executable.

## Build a Windows executable

Use a patched Python 3.10 release or newer, install the build dependencies, and run the helper from the project root. (The original Python 3.10.0 release has a bytecode-analysis issue with the current assistant module.)

```powershell
python -m pip install -r requirements-build.txt
python build_exe.py
```

The helper creates `dist\StudyFlow-v1.0.0.exe` using PyInstaller's one-file, windowed mode. Optional bundled icons and alarm audio can be placed in `assets\studyflow.ico` and `assets\alarm.wav`.

## Optional AI scheduling

AI schedule ordering and Ash voice commands prefer the lightweight Gemini model, then try the configured Gemini model fallbacks. Add a Gemini API key in **Settings → Ash Assistant · Google Gemini**; it is stored in the operating-system credential manager, while the model selection is stored in SQLite. If Gemini is unavailable, the app uses the saved Groq key as an LLM backup, then falls back to local schedule/command handling and offline task ordering.

## Reminders and voice

The app schedules upcoming events from SQLite in the `Asia/Dhaka` timezone and displays a Plyer notification. Settings control category-specific lead times and the optional looping alarm sound; without a selected file, the app generates a WAV alarm. The alarm popup can stop the ringtone and speech or snooze for five minutes. Speech uses edge-TTS and falls back to a detected female pyttsx3 voice if online speech is unavailable. The spoken name defaults to **Ashish** and can be changed in Settings. Closing or minimizing the window keeps the app available in the system tray; use the tray menu to reopen or quit.

## Ash voice assistant

Configure Gemini, the female voice, Direct Mode, and microphone sensitivity in **Settings → Ash Assistant · Google Gemini**. The saved Groq key in **Whisper STT Key (Groq)** also enables Groq LLM backup; ElevenLabs credentials are kept in the separate **Optional Speech Services** card. Ash is enabled by default and resumes listening automatically on startup; use the **Ash: Enabled / Ash: Disabled** navbar toggle to persistently control microphone access. Say “Hey Ash” followed by your question, or pause after the wake word and ask once the chime sounds. Ash accepts Bangla, Banglish, and English schedule questions and voice commands to add, edit, or cancel schedules. It can also answer specific saved-task and completion-history questions from all dated SQLite records. Speech is captured as 16 kHz audio and recognized with Google’s `en-US`/`bn-BD` service, with optional Groq Whisper and local PocketSphinx fallbacks. Online recognition requires internet access; install PocketSphinx separately to enable offline recognition. Normal silence or unintelligible audio does not display a toast. Replies are shown in a dismissible card and spoken through the same female-voice pipeline.

## Project modules

| File                                     | Purpose                                                                         |
| ---------------------------------------- | ------------------------------------------------------------------------------- |
| [main.py](main.py)                       | Application startup, navigation, pages, and UI event handling                   |
| [database.py](database.py)               | SQLite schema, migrations, and persistence                                      |
| [ai_planner.py](ai_planner.py)           | AI-assisted and offline daily study scheduling                                  |
| [scheduler_voice.py](scheduler_voice.py) | Background reminders, desktop notifications, and speech                         |
| [ash_assistant.py](ash_assistant.py)     | Google Gemini requests, voice intent classification, microphone capture, and assistant speech |
| [time_utils.py](time_utils.py)           | Shared 12-hour time formatting                                                 |
| [ui_components.py](ui_components.py)     | Shared UI components, colors, and sidebar                                       |

`ai_scheduler.py`, `voice_notifier.py`, and `ui_views.py` remain as compatibility modules for the original module names.
