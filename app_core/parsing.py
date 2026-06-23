from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

FLOAT_RE = re.compile(r"[-+]?(?:\d*\.\d+|\d+)")
ER_RE = re.compile(r"^ER,\s*([123])(?:,|$)")
LAMP_INTENSITY_RE = re.compile(r"^LI\s+(\d{1,3})$")


@dataclass(frozen=True)
class FD70Measurement:
    ph: float
    temperature: float


def parse_measurement_line(line: str) -> tuple[float, float, Optional[float]]:
    matches = [float(v) for v in FLOAT_RE.findall(line)]
    if len(matches) < 2:
        raise ValueError(f"Could not parse pH and temperature from: {line!r}")
    intensity = matches[2] if len(matches) >= 3 else None
    return matches[0], matches[1], intensity


def parse_fd70_error_code(line: str) -> Optional[int]:
    match = ER_RE.match(line.strip())
    if not match:
        return None
    return int(match.group(1))


def parse_fd70_ack(line: str) -> None:
    token = line.strip()
    if token.startswith("OK"):
        return
    code = parse_fd70_error_code(token)
    if code is not None:
        raise RuntimeError(f"FD-70 rejected command with ER,{code}.")
    raise RuntimeError(f"Unexpected FD-70 control response: {line!r}")


def parse_fd70_rmd(line: str, expected_channel: int) -> FD70Measurement:
    token = line.strip()
    code = parse_fd70_error_code(token)
    if code is not None:
        raise RuntimeError(f"FD-70 request failed with ER,{code}.")
    fields = [part.strip() for part in token.split(",")]
    if not fields or fields[0] != "RMD":
        raise RuntimeError(f"Unexpected FD-70 data response: {line!r}")
    if len(fields) < 20:
        raise RuntimeError(f"Incomplete FD-70 RMD response: {line!r}")
    component = fields[3]
    if component != "01":
        raise RuntimeError(f"FD-70 channel is not in pH mode (component={component}).")
    try:
        channel = int(fields[4])
    except ValueError as exc:
        raise RuntimeError(f"Invalid channel in FD-70 RMD response: {line!r}") from exc
    if channel != expected_channel:
        raise RuntimeError(
            f"FD-70 returned channel {channel}, expected channel {expected_channel}."
        )

    # RMD layout in the FD-70 manual:
    # ... component(3), channel(4), ..., data(14), ..., temperature(18), ...
    try:
        ph_value = float(fields[14])
    except ValueError as exc:
        raise RuntimeError(f"Invalid pH value in FD-70 RMD response: {line!r}") from exc
    try:
        temp_value = float(fields[18])
    except ValueError as exc:
        raise RuntimeError(f"Invalid temperature value in FD-70 RMD response: {line!r}") from exc
    return FD70Measurement(ph=ph_value, temperature=temp_value)


def parse_lamp_ack(line: str) -> None:
    token = line.strip().upper()
    if token == "OK":
        return
    if token.startswith("ERROR "):
        raise RuntimeError(f"Lamp rejected command: {token}.")
    raise RuntimeError(f"Unexpected lamp response: {line!r}")


def parse_lamp_state(line: str, prefix: str, on_token: str, off_token: str) -> bool:
    token = line.strip().upper()
    expected_prefix = prefix.upper()
    if not token.startswith(expected_prefix):
        raise RuntimeError(f"Unexpected lamp state response: {line!r}")
    suffix = token[len(expected_prefix):].strip()
    if suffix == on_token.upper():
        return True
    if suffix == off_token.upper():
        return False
    raise RuntimeError(f"Unexpected lamp state value in response: {line!r}")


def parse_lamp_intensity(line: str) -> int:
    token = line.strip().upper()
    match = LAMP_INTENSITY_RE.match(token)
    if not match:
        raise RuntimeError(f"Unexpected lamp intensity response: {line!r}")
    intensity = int(match.group(1))
    if intensity < 5 or intensity > 100:
        raise RuntimeError(f"Lamp intensity out of range in response: {line!r}")
    return intensity


def parse_fd70_ph_calibration_history(line: str) -> dict[str, str]:
    token = line.strip()
    code = parse_fd70_error_code(token)
    if code is not None:
        raise RuntimeError(f"FD-70 request failed with ER,{code}.")
    fields = [part.strip() for part in token.split(",")]
    if not fields or fields[0] != "RPC":
        raise RuntimeError(f"Unexpected FD-70 calibration history response: {line!r}")

    def _field(index: int) -> str:
        return fields[index] if index < len(fields) else ""

    year = _field(8)
    month = _field(9)
    day = _field(10)
    hour = _field(11)
    minute = _field(12)
    second = _field(13)
    timestamp = ""
    if all([year, month, day, hour, minute, second]):
        timestamp = f"{year}-{month}-{day}T{hour}:{minute}:{second}"

    payload = {
        "operator_name": _field(1),
        "channel": _field(2),
        "calibration_points": _field(3),
        "calibration_result_code": _field(4),
        "temperature_setting_code": _field(5),
        "asymmetry_potential_mv": _field(6),
        "pre_use_inspection_code": _field(7),
        "calibration_year": year,
        "calibration_month": month,
        "calibration_day": day,
        "calibration_hour": hour,
        "calibration_minute": minute,
        "calibration_second": second,
        "calibration_timestamp": timestamp,
    }
    trailing = fields[14:]
    payload["trailing_field_count"] = str(len(trailing))
    for index, value in enumerate(trailing, start=1):
        payload[f"trailing_field_{index}"] = value
    return payload


def normalize_state(value: str) -> str:
    value = value.strip().lower()
    if value not in {"off", "on"}:
        raise ValueError("Schedule states must be 'off' or 'on'.")
    return value
