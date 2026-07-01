from __future__ import annotations

import time
from datetime import datetime
from typing import Optional

from .models import Sample
from .parsing import (
    parse_fd70_ack,
    parse_fd70_ph_calibration_history,
    parse_fd70_rmd,
    parse_lamp_ack,
    parse_lamp_intensity,
    parse_lamp_state,
)
from .serial_io import SerialEndpoint


class DeviceController:
    def __init__(
        self,
        meter: SerialEndpoint,
        shutter: Optional[SerialEndpoint],
        shutter_open_cmd: str,
        shutter_close_cmd: str,
        meter_user_id: str = "GUI",
        meter_channel: int = 1,
        meter_retry_delay_s: float = 2.0,
        allow_lamp_power_switching: bool = False,
    ):
        self.meter = meter
        self.shutter = shutter
        self.shutter_open_cmd = shutter_open_cmd.strip()
        self.shutter_close_cmd = shutter_close_cmd.strip()
        self.meter_user_id = meter_user_id.strip()
        self.meter_channel = meter_channel
        self.meter_retry_delay_s = meter_retry_delay_s
        self.allow_lamp_power_switching = allow_lamp_power_switching
        self.shutter_is_open = False

    @property
    def has_light_source(self) -> bool:
        return self.shutter is not None

    def open(self) -> None:
        self.meter.open()
        if self.shutter is not None:
            self.shutter.open()
        self._enter_meter_online_mode()

    def close(self) -> None:
        try:
            self._send_control("OL", "0")
        except Exception:
            pass
        if self.shutter is not None:
            try:
                self.shutter.write_line("L")
                parse_lamp_ack(self.shutter.read_line())
            except Exception:
                pass
        self.meter.close()
        if self.shutter is not None:
            self.shutter.close()

    def validate(self) -> None:
        meter_sample = self.read_sample()
        if meter_sample is None:
            raise RuntimeError("The meter did not return a readable sample.")
        self.set_light(False)

    def _send_control(self, name: str, *payload: str) -> None:
        parts = ["C", name, *payload, self.meter_user_id]
        self.meter.write_line(",".join(parts))
        parse_fd70_ack(self.meter.read_line())

    def _send_request(self, name: str, *payload: str) -> str:
        parts = ["R", name, *payload, self.meter_user_id]
        self.meter.write_line(",".join(parts))
        return self.meter.read_line()

    def _enter_meter_online_mode(self) -> None:
        if not self.meter_user_id:
            raise RuntimeError("FD-70 user ID is required.")
        if self.meter_channel not in (1, 2):
            raise RuntimeError("FD-70 channel must be 1 or 2.")
        self._send_control("OL", "1")
        self._send_control("PH", str(self.meter_channel))

    def read_sample(self) -> Optional[Sample]:
        attempts = 2
        last_error: Optional[Exception] = None
        for attempt in range(attempts):
            try:
                line = self._send_request("MD", str(self.meter_channel))
                if not line:
                    raise RuntimeError("Empty response from FD-70.")
                measurement = parse_fd70_rmd(line, expected_channel=self.meter_channel)
                return Sample(
                    timestamp=datetime.now(),
                    ph=measurement.ph,
                    temperature=measurement.temperature,
                    light_on=self.shutter_is_open,
                    intensity=None,
                )
            except Exception as exc:
                last_error = exc
                if attempt < attempts - 1:
                    time.sleep(self.meter_retry_delay_s)
                    continue
                raise
        if last_error:
            raise last_error
        return None

    def set_light(self, on: bool) -> None:
        if on == self.shutter_is_open:
            return
        if self.shutter is None:
            if on:
                raise RuntimeError("No light source is connected.")
            self.shutter_is_open = False
            return
        if on:
            if not self.shutter_open_cmd:
                raise RuntimeError("Missing shutter open command.")
            self.shutter.write_line(self.shutter_open_cmd)
            parse_lamp_ack(self.shutter.read_line())
        else:
            if not self.shutter_close_cmd:
                raise RuntimeError("Missing shutter close command.")
            self.shutter.write_line(self.shutter_close_cmd)
            parse_lamp_ack(self.shutter.read_line())
        self.shutter_is_open = on

    def read_shutter_state(self) -> bool:
        if self.shutter is None:
            raise RuntimeError("No light source is connected.")
        self.shutter.write_line("S?")
        state = parse_lamp_state(
            self.shutter.read_line(),
            prefix="SHUTTER",
            on_token="OPEN",
            off_token="CLOSE",
        )
        self.shutter_is_open = state
        return state

    def set_lamp_power(self, on: bool) -> None:
        if self.shutter is None:
            raise RuntimeError("No light source is connected.")
        if not self.allow_lamp_power_switching:
            raise RuntimeError("Lamp power switching is disabled by configuration.")
        self.shutter.write_line("PW1" if on else "PW0")
        parse_lamp_ack(self.shutter.read_line())

    def read_lamp_power(self) -> bool:
        if self.shutter is None:
            raise RuntimeError("No light source is connected.")
        self.shutter.write_line("PW?")
        return parse_lamp_state(
            self.shutter.read_line(),
            prefix="LAMP",
            on_token="ON",
            off_token="OFF",
        )

    def read_light_intensity(self) -> int:
        if self.shutter is None:
            raise RuntimeError("No light source is connected.")
        self.shutter.write_line("LI?")
        return parse_lamp_intensity(self.shutter.read_line())

    def set_light_intensity(self, intensity: int) -> None:
        if self.shutter is None:
            raise RuntimeError("No light source is connected.")
        if intensity < 5 or intensity > 100:
            raise RuntimeError("Light intensity must be between 5 and 100.")
        self.shutter.write_line(f"LI{intensity}")
        parse_lamp_ack(self.shutter.read_line())

    def ensure_light_intensity(self, target_intensity: int) -> int:
        if self.shutter is None:
            raise RuntimeError("No light source is connected.")
        if target_intensity < 5 or target_intensity > 100:
            raise RuntimeError("Light intensity must be between 5 and 100.")
        current = self.read_light_intensity()
        if current != target_intensity:
            self.set_light_intensity(target_intensity)
            return target_intensity
        return current

    def request_ph_calibration_history(self) -> dict[str, str]:
        response = self._send_request("PC", str(self.meter_channel))
        return parse_fd70_ph_calibration_history(response)
