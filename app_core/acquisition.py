from __future__ import annotations

import csv
import queue
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from .controller import DeviceController
from .models import ScheduleBlock


class AcquisitionWorker(threading.Thread):
    def __init__(
        self,
        controller: DeviceController,
        csv_path: Path,
        sample_interval_s: float,
        schedule: Optional[list[ScheduleBlock]],
        run_set_program: bool,
        out_queue: queue.Queue,
        stop_event: threading.Event,
    ):
        super().__init__(daemon=True)
        self.controller = controller
        self.csv_path = csv_path
        self.sample_interval_s = sample_interval_s
        self.schedule = schedule or []
        self.run_set_program = run_set_program
        self.out_queue = out_queue
        self.stop_event = stop_event

    def _state_at(self, elapsed_s: float) -> bool:
        if not self.run_set_program:
            return False
        cursor = 0.0
        for block in self.schedule:
            end = cursor + block.duration_s
            if elapsed_s < end:
                return block.state == "on"
            cursor = end
        return False

    def run(self) -> None:
        fh = None
        writer = None
        try:
            if self.run_set_program and not self.schedule:
                raise RuntimeError("Set program mode requires a valid off/on/off schedule.")

            self.csv_path.parent.mkdir(parents=True, exist_ok=True)
            fh = self.csv_path.open("w", newline="")
            writer = csv.writer(fh)
            writer.writerow(["time", "pH", "temperature", "shutter", "light_intensity"])

            self.controller.open()
            self.controller.validate()
            run_start = datetime.now()
            schedule_payload = self.schedule if self.run_set_program else []
            self.out_queue.put(("started", {"run_start": run_start, "schedule": schedule_payload}))

            run_mono_start = time.monotonic()
            schedule_duration_s = sum(block.duration_s for block in self.schedule) if self.run_set_program else None
            # Keep absolute cadence. If reading overruns, delay is <= 0 and we
            # immediately continue to catch up instead of drifting with sleep().
            next_sample = run_mono_start
            while not self.stop_event.is_set():
                elapsed_s = time.monotonic() - run_mono_start
                if schedule_duration_s is not None and elapsed_s >= schedule_duration_s:
                    break

                sample = self.controller.read_sample()
                if sample is None:
                    raise RuntimeError("No measurement returned by the meter.")

                sample.timestamp = datetime.now()
                sample.light_on = self.controller.shutter_is_open
                writer.writerow(
                    [
                        sample.timestamp.isoformat(timespec="seconds"),
                        f"{sample.ph:.4f}",
                        f"{sample.temperature:.4f}",
                        "open" if sample.light_on else "closed",
                        "" if sample.intensity is None else f"{sample.intensity:.4f}",
                    ]
                )
                fh.flush()
                self.out_queue.put(("sample", sample))

                elapsed_after_sample_s = time.monotonic() - run_mono_start
                desired_shutter_open = self._state_at(elapsed_after_sample_s)
                if desired_shutter_open != self.controller.shutter_is_open:
                    self.controller.set_light(desired_shutter_open)

                next_sample += self.sample_interval_s
                delay = next_sample - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
        except Exception as exc:  # propagate to GUI and stop cleanly
            self.out_queue.put(("error", str(exc)))
        finally:
            if fh is not None:
                fh.close()
            try:
                self.controller.set_light(False)
            except Exception:
                pass
            self.controller.close()
            self.out_queue.put(("done", None))
