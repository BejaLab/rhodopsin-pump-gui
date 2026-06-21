from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class AppConfig:
    lamp_warmup_seconds: int = 15 * 60
    enable_auto_run_when_stable: bool = False
    enable_manual_lamp_controls: bool = False
    bypass_lamp_ready_check_for_debug: bool = True
    meter_user_id: str = "USER1"


DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "device_config.json"
LEGACY_DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "device_config.json"


def load_app_config(path: Path = DEFAULT_CONFIG_PATH) -> AppConfig:
    if path == DEFAULT_CONFIG_PATH and not path.exists() and LEGACY_DEFAULT_CONFIG_PATH.exists():
        path = LEGACY_DEFAULT_CONFIG_PATH
    if not path.exists():
        return AppConfig()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid config JSON at {path}: {exc}") from exc
    raw_warmup = payload.get("lamp_warmup_seconds", AppConfig.lamp_warmup_seconds)
    raw_enable_auto_run = payload.get(
        "enable_auto_run_when_stable",
        AppConfig.enable_auto_run_when_stable,
    )
    raw_enable_manual_lamp = payload.get(
        "enable_manual_lamp_controls",
        AppConfig.enable_manual_lamp_controls,
    )
    raw_bypass_lamp_ready_check = payload.get(
        "bypass_lamp_ready_check_for_debug",
        AppConfig.bypass_lamp_ready_check_for_debug,
    )
    raw_meter_user_id = payload.get("meter_user_id", AppConfig.meter_user_id)
    if not isinstance(raw_warmup, int):
        raise RuntimeError("Config key 'lamp_warmup_seconds' must be an integer.")
    if raw_warmup < 0:
        raise RuntimeError("Config key 'lamp_warmup_seconds' must be >= 0.")
    if not isinstance(raw_enable_auto_run, bool):
        raise RuntimeError("Config key 'enable_auto_run_when_stable' must be a boolean.")
    if not isinstance(raw_enable_manual_lamp, bool):
        raise RuntimeError("Config key 'enable_manual_lamp_controls' must be a boolean.")
    if not isinstance(raw_bypass_lamp_ready_check, bool):
        raise RuntimeError("Config key 'bypass_lamp_ready_check_for_debug' must be a boolean.")
    if not isinstance(raw_meter_user_id, str):
        raise RuntimeError("Config key 'meter_user_id' must be a string.")
    meter_user_id = raw_meter_user_id.strip()
    if not meter_user_id:
        raise RuntimeError("Config key 'meter_user_id' must not be empty.")
    return AppConfig(
        lamp_warmup_seconds=raw_warmup,
        enable_auto_run_when_stable=raw_enable_auto_run,
        enable_manual_lamp_controls=raw_enable_manual_lamp,
        bypass_lamp_ready_check_for_debug=raw_bypass_lamp_ready_check,
        meter_user_id=meter_user_id,
    )
