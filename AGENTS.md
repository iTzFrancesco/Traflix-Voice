# AGENTS.md

Guidance for contributors and coding agents working in the Traflix Voice repository.

## Project overview

Traflix Voice is a Tauri 2 desktop application for voice dictation. It combines:

- a Rust/Tauri desktop shell for global hotkeys, clipboard integration, the system tray, persistence, and process supervision;
- a React and TypeScript frontend built with Vite;
- a Python sidecar for audio capture, Whisper model management, local inference, and optional Groq transcription.

Windows is the primary supported platform. Do not assume that platform-specific behavior works unchanged on macOS or Linux.

When changing timing-sensitive behavior, also perform a manual runtime check with the desktop application. Static tests do not fully cover audio capture, global hotkeys, clipboard paste, overlay behavior, or model loading.

## Architecture

### Tauri and Rust

The Rust layer owns the application lifecycle, global hotkey polling, clipboard operations, system-tray behavior, settings and statistics persistence, and Python sidecar supervision. The sidecar is restarted with bounded backoff after an unexpected exit.

### React frontend

The frontend is under `src/`. `App.tsx` coordinates application state, while the tab components provide the home, AI, hotkey, history, and system views. `overlay.tsx` implements the transparent always-on-top status widget.

### Python sidecar

`src-tauri/whisper_engine.py` is the sidecar entry point. The `src-tauri/whisper_engine/` package handles audio capture, local Whisper inference, model downloads, Groq requests, usage accounting, and line-delimited JSON IPC.

## Hotkeys and recording

The default hotkey is `XBUTTON2` (the forward mouse button) in click-to-toggle mode. The implementation also supports configurable combinations of modifier keys, letters, digits, function keys, Space, and supported mouse buttons.

When the main window has focus, keyboard listeners provide a local fallback for supported shortcuts. Any change to hotkey handling must be checked both with the main window focused and while another application is active.

## IPC contract

Rust sends line-delimited JSON commands to Python. Important commands include:

- `init` to configure models, compute device, provider, and the optional Groq key;
- `transcribe` to record and transcribe audio;
- `transcribe_audio_file` to transcribe 16 kHz mono PCM decoded from a local audio file by the desktop "Trascrivi audio" page;
- `stop` to stop the active recording;
- `download` to download a local Whisper model;
- `set_provider` to switch between local and cloud transcription;
- `set_groq_api_key` to update the optional cloud credential;
- `quit` to shut down the sidecar cleanly.

Python reports status through JSON events such as `listening`, `processing`, `result`, `volume`, `downloading`, `download_complete`, `ready`, `rate_limit`, `warning`, and `error`. File transcriptions always use the local model (no cloud provider, ChatJimmy correction, or personal vocabulary) and report through `file_processing`, `file_result`, and `file_error` events carrying a frontend-generated `request_id`, so they never trigger clipboard auto-paste or dictation statistics. They also request the local recognizer's accuracy profile (`quality: true`), which disables speculative decoding and asks for punctuation, number formatting, and the language hint instead of reusing the dictation decode settings. The sidecar releases the local model from memory when a file transcription finishes.

Preserve this contract when changing either side of the boundary. Add or update focused tests for new commands and status payloads.

## Data and credential handling

- Normal application use does not require a `.env` file.
- `.env`, `.env.*` (except `.env.example`), and `*.env` files must never be committed.
- `.env.example` may be committed as a documentation template, but it must contain placeholders only and never real credentials.
- Never place API keys, tokens, passwords, private keys, or real user data in source files, tests, documentation, screenshots, or logs.
- The optional Groq API key is entered in the application settings and passed to the sidecar at runtime. Do not print it or include it in error messages.
- Application data belongs in the OS application-data directory, not in the repository.
- Keep generated builds, downloaded models, caches, logs, and user recordings out of commits.

The optional live Groq benchmark may read `GROQ_API_KEY` from the process environment. It must not load `.env` files or print credentials.

## CI and releases

- CI runs Rust formatting, Clippy, Rust tests, Python checks, Python tests, and a Windows MSI build for pushes and pull requests targeting `main`.
- Read [docs/releasing.md](docs/releasing.md) before changing app versions, creating release tags, or publishing a release. Follow that guide for both Windows and Android.
- A request to push changes to GitHub means a normal push. Do not bump versions, create release tags, or run a local build unless the user explicitly asks for an updated release. The existing CI workflow still runs on pushes to `main` and creates a Windows MSI artifact; it does not publish a GitHub Release or update installed apps.
- An updated-build request means a GitHub Actions release for Windows and Android by default. Keep the work in small, focused commits, push the approved changes, then tag the approved `main` commit with `vX.Y.Z` and `android-vX.Y.Z`. Do not build the release locally. Follow the release guide for version bumps, signing secrets, artifacts, and verification.
- The Windows tag workflow publishes the signed MSI, its `.sig` file, and the generated Tauri updater manifest `latest.json`. The Android tag workflow publishes a signed `app-universal-release.apk` as a prerelease. Android updates use the `android-vX.Y.Z` tag and APK asset; neither client uses a `release.json` file.
- Determine versions from published releases in each platform channel. Stay on the current Windows major/minor series and increment only the patch by default (series 1.8; for example, 1.8.1 -> 1.8.2). Advance minor/major only when explicitly requested. Internal commits, bare tags, drafts and cancelled builds never consume a release version; do not skip versions because of them.
- Do not push to GitHub or create a secondary branch unless the user asks.
- Do not change release behavior, signing configuration, or updater settings without verifying the resulting artifact and its security implications.

## Change guidelines

- Keep changes focused and preserve existing IPC, settings, and persistence contracts.
- Prefer small, testable changes over broad rewrites.
- Use English for new public documentation and contributor guidance.
- Avoid adding comments or abstractions that do not explain a real constraint.
- After editing React or Tauri behavior, run the relevant checks and perform a manual runtime verification when the change affects user-visible or timing-sensitive behavior.
