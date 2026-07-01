# Copilot instructions for `rhodopsin-pump-gui`

## Build, run, test, and lint commands

### Environment / install
- `pip install -r requirements.txt` — install runtime dependencies for local development.
- `pip install -e .` — editable install of the package and entry points.
- `pip install git+https://github.com/BejaLab/rhodopsin-pump-gui` — install directly from GitHub (from README).

### Run the app
- `python app.py` — start the Tk GUI via the top-level launcher.
- `python -m app_core` — start the same GUI via package entrypoint.
- `rhodopsin-pump-gui` — installed GUI script from `pyproject.toml`.
- `rhodopsin-pump-gui-install-shortcuts` — Windows shortcut installer script.

### Packaging
- `python -m build` — build wheel/sdist (after `pip install build` if needed).

### Tests / lint
- There is currently no committed automated test suite or lint configuration in this repository.
- `tests/` is gitignored, so test commands (including single-test commands) are not repository-defined at this time.

## High-level architecture

- **Entry points:** `app.py` and `app_core/__main__.py` both launch `app_core.ui.App`.
- **UI orchestrator (`app_core/ui.py`):** central coordinator for device connect/disconnect, pre-run/run lifecycle, settings persistence, communication log panel, pH/temperature plotting, and queue polling.
- **Acquisition runtime (`app_core/acquisition.py`):** `AcquisitionWorker` thread owns sampling loop, fixed-cadence timing, CSV writes, schedule-driven shutter state changes, and queue events (`started`, `sample`, `comm`, `error`, `done`) back to UI.
- **Device protocol layer:**
  - `app_core/serial_io.py` detects endpoints and wraps transport (`SerialEndpoint` for COM, `UsbMeterEndpoint` for WinUSB meter target `WINUSB:11FB:100B`).
  - `app_core/controller.py` provides command-level operations (meter online mode, pH reads, shutter/lamp commands, intensity, calibration history).
  - `app_core/parsing.py` is strict protocol parsing/validation for FD-70 and lamp responses.
- **Data models (`app_core/models.py`):** `Sample` and `ScheduleBlock` dataclasses shared across UI/worker/controller.
- **Config (`app_core/config.py` + `device_config.json`):** feature flags and defaults (lamp warmup, auto-run enablement, manual lamp control, debug bypass, meter user ID) loaded at startup.
- **Run artifacts:** project directory output is managed by UI and includes `pre_run.csv`, `run.csv`, `communication.log`, `settings.json`, and `device_settings.txt`.

## Key codebase conventions

- **Pre-run is mandatory before Run:** Run is blocked until a successful current-session pre-run completes (`_pre_run_completed`) and output preflight is captured for the same project directory.
- **Device readiness gate:** starting acquisition enforces lamp ON + warmup complete unless `bypass_lamp_ready_check_for_debug` is enabled in config.
- **Auto-run behavior is config-gated twice:** UI checkbox is only active when `enable_auto_run_when_stable` is true in config; runtime also re-checks this flag before auto-starting Run.
- **Protocol handling is fail-fast, not permissive:** parser helpers raise `RuntimeError` on unexpected headers/field counts/ranges; controller methods rely on these strict checks.
- **FD-70 session pattern is important:** on open, controller sends `C,OL,1,...` then `C,PH,<channel>,...`; on close it attempts `C,OL,0,...` to return local mode.
- **Transport expectations come from manuals and are encoded in code:** ASCII commands with CRLF, meter at 2400 baud with RTS enabled, shutter/light source at 9600 baud, and uppercase response tokens (`OK`, `ER`, `SHUTTER`, `LAMP`, `LI`).
- **Queue-driven UI updates:** worker thread never mutates widgets directly; all UI state changes happen in `_poll_queue`.
- **Plot + communication log use the same rolling time window:** changing `plot_window_s` also prunes visible communication lines to that same window.

## Device command manuals

- **manuals/lamp_instructions.md:** commands for the light source device
- **manuals/ph_meter_instructions.md:** commands for the pH meter device
