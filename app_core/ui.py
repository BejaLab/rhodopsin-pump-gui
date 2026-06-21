from __future__ import annotations

import json
import queue
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, TextIO

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.dates import AutoDateLocator, DateFormatter
from matplotlib.figure import Figure

from .acquisition import AcquisitionWorker
from .config import load_app_config
from .controller import DeviceController
from .models import Sample, ScheduleBlock
from .serial_io import METER_USB_TARGET, SerialEndpoint, UsbMeterEndpoint, find_lamp_port, find_meter_port


class App(tk.Tk):
    _SHUTTER_BAUD = 9600
    _SHUTTER_OPEN_CMD = "S1"
    _SHUTTER_CLOSE_CMD = "S0"
    _MIN_SAMPLE_INTERVAL_S = 1
    _DEFAULT_STABILITY_WINDOW_S = 30
    _DEFAULT_STABILITY_TOLERANCE = 0.002
    _LAST_SETTINGS_PATH = Path.home() / ".rhodopsin_pump_gui_last_settings.json"

    def __init__(self):
        super().__init__()
        self.title("Rhodopsin pump GUI")
        self.geometry("1380x860")

        icon_path = Path(__file__).parent / "assets" / "app_logo.png"
        icon_img = tk.PhotoImage(file=icon_path)
        self.iconphoto(False, icon_img)
        self.app_config = load_app_config()

        self.queue: queue.Queue = queue.Queue()
        self.stop_event = threading.Event()
        self.worker: Optional[AcquisitionWorker] = None
        self.run_start: Optional[datetime] = None
        self._run_start_marker: Optional[datetime] = None
        self._run_end_marker: Optional[datetime] = None
        self._last_run_sample_at: Optional[datetime] = None
        self.samples: list[Sample] = []
        self.schedule_blocks: list[ScheduleBlock] = []
        self._run_failed = False
        self._lamp_is_on = False
        self._lamp_turned_on_at: Optional[datetime] = None
        self._active_run_set_program = False
        self._stopping_requested = False
        self._pending_auto_run = False
        self._is_ph_stable = False
        self._latest_slope: Optional[float] = None
        self._is_connected = False
        self._pre_run_completed = False
        self._connected_meter_port: Optional[str] = None
        self._connected_light_source_port: Optional[str] = None
        self._pre_run_output_plan: Optional[dict[str, object]] = None

        self._communication_log_fh: Optional[TextIO] = None
        self._communication_log_path: Optional[Path] = None

        self._build_ui()
        self._load_last_settings()
        self._set_detected_port_status()
        self._update_control_states()
        self._refresh_stability_status()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(200, self._poll_queue)

    def _build_ui(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        self.main_pane = ttk.Panedwindow(self, orient=tk.VERTICAL)
        self.main_pane.grid(row=0, column=0, sticky="nsew")

        top_pane = ttk.Panedwindow(self.main_pane, orient=tk.HORIZONTAL)
        self.main_pane.add(top_pane, weight=2)

        controls = ttk.Frame(top_pane, padding=10)
        controls.columnconfigure(0, weight=1)
        controls.columnconfigure(1, weight=1)
        controls.columnconfigure(2, weight=1)

        comm_panel = ttk.Frame(top_pane, padding=10)
        comm_panel.columnconfigure(0, weight=1)
        comm_panel.rowconfigure(1, weight=1)

        plot_frame = ttk.Frame(self.main_pane, padding=10)
        plot_frame.rowconfigure(0, weight=1)
        plot_frame.columnconfigure(0, weight=1)

        top_pane.add(controls, weight=1)
        top_pane.add(comm_panel, weight=1)
        self.main_pane.add(plot_frame, weight=3)

        ttk.Label(controls, text="Project directory").grid(row=0, column=0, sticky="w")
        self.project_dir_var = tk.StringVar()
        ttk.Entry(controls, textvariable=self.project_dir_var, width=38).grid(row=0, column=1, sticky="ew")
        ttk.Button(controls, text="Browse", command=self._browse_project_directory).grid(row=0, column=2, padx=(6, 0))

        ttk.Button(controls, text="Import settings.json", command=self._import_settings_json).grid(
            row=1, column=0, columnspan=3, sticky="ew", pady=(8, 0)
        )

        ttk.Label(controls, text="Sampling interval (s)").grid(row=2, column=0, sticky="w", pady=(8, 0))
        self.interval_var = tk.StringVar(value=str(self._MIN_SAMPLE_INTERVAL_S))
        ttk.Spinbox(
            controls,
            from_=self._MIN_SAMPLE_INTERVAL_S,
            to=3600,
            increment=1,
            textvariable=self.interval_var,
            width=10,
            state="readonly",
        ).grid(row=2, column=1, sticky="w", pady=(8, 0))

        ttk.Label(controls, text="Stability window X (s)").grid(row=3, column=0, sticky="w", pady=(8, 0))
        self.stability_window_var = tk.StringVar(value=str(self._DEFAULT_STABILITY_WINDOW_S))
        ttk.Spinbox(
            controls,
            from_=5,
            to=3600,
            increment=1,
            textvariable=self.stability_window_var,
            width=10,
            state="readonly",
        ).grid(row=3, column=1, sticky="w", pady=(8, 0))

        ttk.Label(controls, text="Stability tolerance |slope|").grid(row=4, column=0, sticky="w", pady=(8, 0))
        self.stability_tolerance_var = tk.StringVar(value=f"{self._DEFAULT_STABILITY_TOLERANCE:.4f}")
        ttk.Entry(controls, textvariable=self.stability_tolerance_var, width=12).grid(
            row=4, column=1, sticky="w", pady=(8, 0)
        )

        self.auto_run_when_stable_var = tk.BooleanVar(value=False)
        self.auto_run_when_stable_check = ttk.Checkbutton(
            controls,
            text="Auto-run when pH is stable",
            variable=self.auto_run_when_stable_var,
            state=(tk.NORMAL if self.app_config.enable_auto_run_when_stable else tk.DISABLED),
        )
        if not self.app_config.enable_auto_run_when_stable:
            self.auto_run_when_stable_var.set(False)
        self.auto_run_when_stable_check.grid(row=5, column=0, columnspan=3, sticky="w", pady=(8, 0))

        self.stability_status = tk.StringVar(value="pH stability: waiting for samples")
        self.stability_status_label = tk.Label(controls, textvariable=self.stability_status, anchor="w", fg="dark red")
        self.stability_status_label.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        self.stability_indicator = tk.StringVar(value="UNSTABLE")
        self.stability_indicator_label = tk.Label(
            controls,
            textvariable=self.stability_indicator,
            anchor="e",
            fg="dark red",
        )
        self.stability_indicator_label.grid(row=6, column=2, sticky="e", pady=(4, 0))

        ttk.Separator(controls).grid(row=11, column=0, columnspan=3, sticky="ew", pady=10)
        ttk.Label(controls, text="Program (s)").grid(row=12, column=0, columnspan=3, sticky="w")

        intervals = ttk.Frame(controls)
        intervals.grid(row=13, column=0, columnspan=3, sticky="ew", pady=(6, 0))
        self.off1_duration_var = tk.StringVar(value="10")
        self.on_duration_var = tk.StringVar(value="10")
        self.off2_duration_var = tk.StringVar(value="10")
        ttk.Label(intervals, text="light off").grid(row=0, column=0, sticky="w")
        ttk.Spinbox(
            intervals,
            from_=1,
            to=86400,
            increment=1,
            textvariable=self.off1_duration_var,
            width=8,
            state="readonly",
        ).grid(row=0, column=1, padx=(4, 10), sticky="w")
        ttk.Label(intervals, text="light on").grid(row=0, column=2, sticky="w")
        ttk.Spinbox(
            intervals,
            from_=1,
            to=86400,
            increment=1,
            textvariable=self.on_duration_var,
            width=8,
            state="readonly",
        ).grid(row=0, column=3, padx=(4, 10), sticky="w")
        ttk.Label(intervals, text="light off").grid(row=0, column=4, sticky="w")
        ttk.Spinbox(
            intervals,
            from_=1,
            to=86400,
            increment=1,
            textvariable=self.off2_duration_var,
            width=8,
            state="readonly",
        ).grid(row=0, column=5, padx=(4, 0), sticky="w")

        ttk.Separator(controls).grid(row=15, column=0, columnspan=3, sticky="ew", pady=10)
        self.connect_btn = ttk.Button(controls, text="Connect", command=self.connect_devices)
        self.connect_btn.grid(row=16, column=0, pady=(4, 0), sticky="ew")
        self.disconnect_btn = ttk.Button(controls, text="Disconnect", command=self.disconnect_devices)
        self.disconnect_btn.grid(row=16, column=1, pady=(4, 0), sticky="ew")

        self.connect_status = tk.StringVar(value="Disconnected")
        ttk.Label(controls, textvariable=self.connect_status, foreground="blue").grid(
            row=17, column=0, columnspan=3, sticky="w", pady=(4, 0)
        )

        self.lamp_on_btn = ttk.Button(controls, text="Light source ON", command=self.turn_lamp_on)
        self.lamp_on_btn.grid(row=18, column=0, sticky="ew", pady=(8, 0))
        self.lamp_off_btn = ttk.Button(controls, text="Light source OFF", command=self.turn_lamp_off)
        self.lamp_off_btn.grid(row=18, column=1, sticky="ew", pady=(8, 0))
        self.lamp_status = tk.StringVar(value="Light source: OFF")
        ttk.Label(controls, textvariable=self.lamp_status).grid(row=18, column=2, sticky="w", pady=(8, 0))

        self.start_measure_btn = ttk.Button(controls, text="Pre-run", command=self.start_measurements)
        self.start_measure_btn.grid(row=19, column=0, sticky="ew", pady=(8, 0))
        self.start_program_btn = ttk.Button(controls, text="Run", command=self.start_set_program)
        self.start_program_btn.grid(row=19, column=1, sticky="ew", pady=(8, 0))
        self.stop_btn = ttk.Button(controls, text="Stop", command=self.stop_acquisition)
        self.stop_btn.grid(row=19, column=2, sticky="ew", pady=(8, 0))

        self.warmup_status = tk.StringVar(value=self._build_warmup_status())
        ttk.Label(controls, textvariable=self.warmup_status).grid(row=20, column=0, columnspan=3, sticky="w", pady=(6, 0))

        self.run_status = tk.StringVar(value="Idle")
        ttk.Label(controls, textvariable=self.run_status).grid(row=21, column=0, columnspan=3, sticky="w", pady=(6, 0))

        ttk.Label(comm_panel, text="Communication log").grid(row=0, column=0, sticky="w")
        comm_frame = ttk.Frame(comm_panel)
        comm_frame.grid(row=1, column=0, sticky="nsew", pady=(8, 0))
        comm_frame.columnconfigure(0, weight=1)
        comm_frame.rowconfigure(0, weight=1)
        self.comm_text = tk.Text(comm_frame, height=14, state=tk.DISABLED, wrap="none")
        self.comm_text.grid(row=0, column=0, sticky="nsew")
        comm_scroll = ttk.Scrollbar(comm_frame, orient="vertical", command=self.comm_text.yview)
        comm_scroll.grid(row=0, column=1, sticky="ns")
        self.comm_text.configure(yscrollcommand=comm_scroll.set)

        self.fig = Figure(figsize=(8.5, 6), dpi=100)
        self.ax_ph = self.fig.add_subplot(111)
        self.ax_temp = self.ax_ph.twinx()
        self.canvas = FigureCanvasTkAgg(self.fig, master=plot_frame)
        self.canvas.get_tk_widget().grid(row=0, column=0, sticky="nsew")
        self._configure_plot()
        self.after(0, lambda: top_pane.sashpos(0, 640))
        self.after(0, lambda: self.main_pane.sashpos(0, 420))

    def _append_communication_line(self, line: str) -> None:
        self.comm_text.config(state=tk.NORMAL)
        self.comm_text.insert(tk.END, line + "\n")
        self.comm_text.see(tk.END)
        self.comm_text.config(state=tk.DISABLED)

    def _handle_communication_event(self, payload: dict[str, str]) -> None:
        timestamp = payload.get("timestamp", datetime.now().isoformat(timespec="seconds"))
        role = payload.get("role", "serial")
        direction = payload.get("direction", "RX")
        message = payload.get("message", "")
        role_display = {
            "meter": "pH meter",
            "ph meter": "pH meter",
            "shutter": "light source",
            "light source": "light source",
            "serial": "serial",
        }.get(role.strip().lower(), role)
        line = f"{timestamp} [{role_display} {direction}] {message}"
        self._append_communication_line(line)
        if self._communication_log_fh is not None:
            self._communication_log_fh.write(line + "\n")
            self._communication_log_fh.flush()

    def _emit_communication_event(self, payload: dict[str, str]) -> None:
        self.queue.put(("comm", payload))

    def _close_communication_log(self) -> None:
        if self._communication_log_fh is not None:
            try:
                self._communication_log_fh.close()
            finally:
                self._communication_log_fh = None
                self._communication_log_path = None

    def _open_communication_log(self, path: Path, overwrite: bool) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        same_path = self._communication_log_path == path
        if same_path and self._communication_log_fh is not None and not overwrite:
            return
        self._close_communication_log()
        mode = "w" if overwrite else "a"
        self._communication_log_fh = path.open(mode, encoding="utf-8")
        self._communication_log_path = path

    def _set_detected_port_status(self) -> None:
        try:
            self._detect_device_ports()
            self.connect_status.set("Detected pH meter and light source.")
        except Exception:
            self.connect_status.set("No valid pH meter/light source endpoints detected.")

    def _detect_device_ports(self) -> tuple[str, str]:
        light_source_port = find_lamp_port()
        if light_source_port is None:
            raise RuntimeError("Could not identify light source serial endpoint (Prolific + S? probe failed).")
        meter_port = find_meter_port()
        if meter_port is None:
            raise RuntimeError("Could not identify pH meter WinUSB endpoint (VID=0x11FB PID=0x100B).")
        return meter_port, light_source_port

    def _build_controller(self, meter_port: str, light_source_port: str) -> DeviceController:
        meter_endpoint = (
            UsbMeterEndpoint(
                target=METER_USB_TARGET,
                role="pH meter",
                traffic_callback=self._emit_communication_event,
            )
            if meter_port == METER_USB_TARGET
            else SerialEndpoint(
                meter_port,
                2400,
                rts=True,
                role="pH meter",
                traffic_callback=self._emit_communication_event,
            )
        )
        return DeviceController(
            meter=meter_endpoint,
            shutter=SerialEndpoint(
                light_source_port,
                self._SHUTTER_BAUD,
                role="light source",
                traffic_callback=self._emit_communication_event,
            ),
            shutter_open_cmd=self._SHUTTER_OPEN_CMD,
            shutter_close_cmd=self._SHUTTER_CLOSE_CMD,
            meter_user_id=self.app_config.meter_user_id,
            allow_lamp_power_switching=self.app_config.enable_manual_lamp_controls,
        )

    def _build_connected_controller(self) -> DeviceController:
        if not self._is_connected or not self._connected_meter_port or not self._connected_light_source_port:
            raise RuntimeError("Devices are not connected.")
        return self._build_controller(self._connected_meter_port, self._connected_light_source_port)

    def _lamp_warmup_remaining_seconds(self) -> int:
        if not self._lamp_is_on or self._lamp_turned_on_at is None:
            return 0
        elapsed = int((datetime.now() - self._lamp_turned_on_at).total_seconds())
        return max(0, self.app_config.lamp_warmup_seconds - elapsed)

    @staticmethod
    def _format_seconds(value: int) -> str:
        minutes, seconds = divmod(max(0, value), 60)
        return f"{minutes:02d}:{seconds:02d}"

    def _build_warmup_status(self) -> str:
        if not self._lamp_is_on:
            return "Warm-up: light source is OFF"
        remaining = self._lamp_warmup_remaining_seconds()
        if remaining > 0:
            return f"Warm-up: {self._format_seconds(remaining)} remaining"
        return "Warm-up: ready"

    def _refresh_lamp_and_warmup_status(self) -> None:
        self.lamp_status.set("Light source: ON" if self._lamp_is_on else "Light source: OFF")
        self.warmup_status.set(self._build_warmup_status())

    def _set_lamp_power(self, on: bool) -> None:
        controller = self._build_connected_controller()
        controller.open()
        try:
            controller.set_lamp_power(on)
            self._lamp_is_on = controller.read_lamp_power()
        finally:
            controller.close()
        if on and self._lamp_is_on:
            self._lamp_turned_on_at = datetime.now()
        if not self._lamp_is_on:
            self._lamp_turned_on_at = None
        self._refresh_lamp_and_warmup_status()

    def turn_lamp_on(self) -> None:
        if not self.app_config.enable_manual_lamp_controls:
            messagebox.showinfo("Light source control disabled", "Manual Light source ON/OFF is disabled in device_config.json.")
            return
        try:
            self._set_lamp_power(True)
        except Exception as exc:
            messagebox.showerror("Light source control failed", str(exc))

    def turn_lamp_off(self) -> None:
        if not self.app_config.enable_manual_lamp_controls:
            messagebox.showinfo("Light source control disabled", "Manual Light source ON/OFF is disabled in device_config.json.")
            return
        if not messagebox.askyesno("Confirm Light source OFF", "Are you sure you want to turn the light source OFF?"):
            return
        try:
            self._set_lamp_power(False)
        except Exception as exc:
            messagebox.showerror("Light source control failed", str(exc))

    def _ensure_lamp_ready_for_run(self) -> None:
        if self._is_lamp_ready_check_bypassed():
            self._refresh_lamp_and_warmup_status()
            return
        controller = self._build_connected_controller()
        controller.open()
        try:
            self._lamp_is_on = controller.read_lamp_power()
        finally:
            controller.close()
        if not self._lamp_is_on:
            self._refresh_lamp_and_warmup_status()
            raise RuntimeError("Light source is OFF. Turn the light source ON before starting pre-run/run.")
        remaining = self._lamp_warmup_remaining_seconds()
        self._refresh_lamp_and_warmup_status()
        if remaining > 0:
            raise RuntimeError(
                f"Light source warm-up is still in progress ({self._format_seconds(remaining)} remaining)."
            )

    def _is_lamp_ready_check_bypassed(self) -> bool:
        return bool(self.app_config.bypass_lamp_ready_check_for_debug)

    def _configure_plot(self) -> None:
        self.ax_temp.patch.set_visible(False)
        self.ax_ph.set_zorder(2)
        self.ax_temp.set_zorder(1)
        self.ax_ph.set_xlabel("Time")
        self.ax_ph.set_ylabel("pH", color="tab:blue")
        self.ax_ph.yaxis.set_label_position("left")
        self.ax_ph.yaxis.tick_left()
        self.ax_ph.tick_params(axis="y", labelcolor="tab:blue")
        self.ax_temp.set_ylabel("Temp", color="tab:red", rotation=270)
        self.ax_temp.yaxis.set_label_position("right")
        self.ax_temp.yaxis.tick_right()
        self.ax_temp.tick_params(axis="y", labelcolor="tab:red")
        self.ax_ph.xaxis.set_major_locator(AutoDateLocator())
        self.ax_ph.xaxis.set_major_formatter(DateFormatter("%H:%M:%S"))
        self.ax_ph.grid(True, alpha=0.25)
        self.fig.tight_layout()

    def _browse_project_directory(self) -> None:
        path = filedialog.askdirectory(title="Select project directory")
        if path:
            self.project_dir_var.set(path)

    def _build_fixed_schedule(self) -> list[ScheduleBlock]:
        try:
            off1 = int(self.off1_duration_var.get())
            on = int(self.on_duration_var.get())
            off2 = int(self.off2_duration_var.get())
        except ValueError as exc:
            raise ValueError("Each program interval must be an integer number of seconds.") from exc
        durations = [off1, on, off2]
        if any(value <= 0 for value in durations):
            raise ValueError("Each program interval must be greater than zero.")
        blocks = [
            ScheduleBlock(state="off", duration_s=off1),
            ScheduleBlock(state="on", duration_s=on),
            ScheduleBlock(state="off", duration_s=off2),
        ]
        return blocks

    def _get_project_directory(self) -> Path:
        raw = self.project_dir_var.get().strip()
        if not raw:
            raise ValueError("Choose a project directory first.")
        path = Path(raw).expanduser()
        if path.exists() and not path.is_dir():
            raise ValueError(f"Project path is not a directory: {path}")
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _get_output_paths(self, project_dir: Path) -> dict[str, Path]:
        return {
            "pre_run_csv": project_dir / "pre_run.csv",
            "run_csv": project_dir / "run.csv",
            "communication_log": project_dir / "communication.log",
            "settings_json": project_dir / "settings.json",
        }

    def _collect_pre_run_output_overwrite_plan(
        self, project_dir: Path, output_paths: dict[str, Path]
    ) -> dict[str, object]:
        return {
            "project_dir": str(project_dir),
            "pre_run_csv_overwrite": self._confirm_overwrite(output_paths["pre_run_csv"], "pre_run.csv"),
            "run_csv_overwrite": self._confirm_overwrite(output_paths["run_csv"], "run.csv"),
            "settings_overwrite": self._confirm_overwrite(output_paths["settings_json"], "settings.json"),
            "log_overwrite": self._confirm_overwrite(
                output_paths["communication_log"],
                "communication.log",
                cancel_if_no=False,
            ),
        }

    def _get_run_output_overwrite_plan(self, project_dir: Path) -> dict[str, object]:
        if self._pre_run_output_plan is None:
            raise RuntimeError("Run requires output preflight from the current Pre-run.")
        planned_dir = Path(str(self._pre_run_output_plan["project_dir"])).expanduser()
        if planned_dir != project_dir:
            raise ValueError("Project directory changed since Pre-run. Run Pre-run again before starting Run.")
        return self._pre_run_output_plan

    def _confirm_overwrite(self, path: Path, label: str, cancel_if_no: bool = True) -> bool:
        if not path.exists():
            return False
        overwrite = messagebox.askyesno("Overwrite file?", f"{label} already exists:\n{path}\n\nOverwrite it?")
        if not overwrite and cancel_if_no:
            raise ValueError(f"Cancelled by user (did not overwrite {label}).")
        return overwrite

    def _get_stability_parameters(self) -> tuple[int, float]:
        try:
            window_s = int(self.stability_window_var.get())
        except ValueError as exc:
            raise ValueError("Stability window must be an integer number of seconds.") from exc
        try:
            tolerance = float(self.stability_tolerance_var.get())
        except ValueError as exc:
            raise ValueError("Stability tolerance must be a valid number.") from exc
        if window_s <= 0:
            raise ValueError("Stability window must be greater than zero.")
        if tolerance <= 0:
            raise ValueError("Stability tolerance must be greater than zero.")
        return window_s, tolerance

    def _collect_settings_payload(self) -> dict[str, object]:
        window_s, tolerance = self._get_stability_parameters()
        return {
            "project_directory": self.project_dir_var.get().strip(),
            "sampling_interval_s": int(self.interval_var.get()),
            "program_off1_s": int(self.off1_duration_var.get()),
            "program_on_s": int(self.on_duration_var.get()),
            "program_off2_s": int(self.off2_duration_var.get()),
            "stability_window_s": window_s,
            "stability_tolerance": tolerance,
            "auto_run_when_stable": (
                bool(self.auto_run_when_stable_var.get()) and self.app_config.enable_auto_run_when_stable
            ),
        }

    def _apply_settings_payload(self, payload: dict[str, object]) -> None:
        if "project_directory" in payload:
            self.project_dir_var.set(str(payload["project_directory"]))
        if "sampling_interval_s" in payload:
            self.interval_var.set(str(int(payload["sampling_interval_s"])))
        if "program_off1_s" in payload:
            self.off1_duration_var.set(str(int(payload["program_off1_s"])))
        if "program_on_s" in payload:
            self.on_duration_var.set(str(int(payload["program_on_s"])))
        if "program_off2_s" in payload:
            self.off2_duration_var.set(str(int(payload["program_off2_s"])))
        if "stability_window_s" in payload:
            self.stability_window_var.set(str(int(payload["stability_window_s"])))
        if "stability_tolerance" in payload:
            self.stability_tolerance_var.set(str(float(payload["stability_tolerance"])))
        if "auto_run_when_stable" in payload:
            if self.app_config.enable_auto_run_when_stable:
                self.auto_run_when_stable_var.set(bool(payload["auto_run_when_stable"]))
            else:
                self.auto_run_when_stable_var.set(False)
        self._refresh_stability_status()

    def _write_settings_json(self, path: Path) -> None:
        payload = self._collect_settings_payload()
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def _save_last_settings(self) -> None:
        self._LAST_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        payload = self._collect_settings_payload()
        self._LAST_SETTINGS_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def _load_last_settings(self) -> None:
        if not self._LAST_SETTINGS_PATH.exists():
            return
        try:
            payload = json.loads(self._LAST_SETTINGS_PATH.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                return
            self._apply_settings_payload(payload)
        except Exception:
            return

    def _import_settings_json(self) -> None:
        path = filedialog.askopenfilename(
            title="Import settings.json",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("settings.json must contain a JSON object.")
            self._apply_settings_payload(payload)
            self._save_last_settings()
        except Exception as exc:
            messagebox.showerror("Settings import failed", str(exc))

    def _calculate_stability(self) -> tuple[bool, Optional[float], str]:
        if len(self.samples) < 2:
            return False, None, "pH stability: waiting for samples"
        try:
            window_s, tolerance = self._get_stability_parameters()
        except ValueError as exc:
            return False, None, f"pH stability: invalid settings ({exc})"

        now = self.samples[-1].timestamp
        window_samples = [
            sample
            for sample in self.samples
            if (now - sample.timestamp).total_seconds() <= window_s
        ]
        if len(window_samples) < 2:
            window_samples = self.samples[-2:]

        t0 = window_samples[0].timestamp
        xs = [(sample.timestamp - t0).total_seconds() for sample in window_samples]
        ys = [sample.ph for sample in window_samples]
        span_s = xs[-1] - xs[0]
        if span_s <= 0:
            return False, None, "pH stability: insufficient time spread"
        mean_x = sum(xs) / len(xs)
        mean_y = sum(ys) / len(ys)
        var_x = sum((x - mean_x) ** 2 for x in xs)
        if var_x <= 0:
            return False, None, "pH stability: insufficient time spread"
        cov_xy = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
        slope = cov_xy / var_x
        drift_per_second = abs(ys[-1] - ys[0]) / span_s
        stable = abs(slope) <= tolerance or drift_per_second <= tolerance
        status = (
            f"pH stability: {'STABLE' if stable else 'UNSTABLE'} "
            f"(slope={slope:.6f}/s, drift={drift_per_second:.6f}/s, tol={tolerance:.6f}/s, window={window_s}s)"
        )
        return stable, slope, status

    def _refresh_stability_status(self) -> None:
        stable, slope, status = self._calculate_stability()
        self._is_ph_stable = stable
        self._latest_slope = slope
        self.stability_status.set(status)
        color = "dark green" if stable else "dark red"
        self.stability_status_label.config(fg=color)
        self.stability_indicator.set("STABLE" if stable else "UNSTABLE")
        self.stability_indicator_label.config(fg=color)

    def connect_devices(self) -> None:
        controller: Optional[DeviceController] = None
        try:
            self.schedule_blocks = self._build_fixed_schedule()
            meter_port, light_source_port = self._detect_device_ports()
            controller = self._build_controller(meter_port, light_source_port)
            controller.open()
            controller.validate()
            self._lamp_is_on = controller.read_lamp_power()
            self._connected_meter_port = meter_port
            self._connected_light_source_port = light_source_port
            self._is_connected = True
            self._pre_run_completed = False
            self._pre_run_output_plan = None
            self._stopping_requested = False
            self.connect_status.set("Connected to pH meter and light source.")
            self._refresh_lamp_and_warmup_status()
        except Exception as exc:
            self._is_connected = False
            self._connected_meter_port = None
            self._connected_light_source_port = None
            self._pre_run_completed = False
            self._pre_run_output_plan = None
            self._stopping_requested = False
            self.connect_status.set("Disconnected")
            messagebox.showerror("Connection failed", str(exc))
        finally:
            if controller is not None:
                controller.close()
        self._update_control_states()

    def _stop_active_acquisition(self, timeout_s: float = 5.0) -> bool:
        if self.worker is None or not self.worker.is_alive():
            return True
        self._stopping_requested = True
        self.stop_event.set()
        self.run_status.set("Stopping...")
        self._update_control_states()
        self.worker.join(timeout=timeout_s)
        return not self.worker.is_alive()

    def disconnect_devices(self) -> None:
        if not self._is_connected:
            self.connect_status.set("Disconnected")
            self._update_control_states()
            return
        if not messagebox.askyesno("Confirm disconnect", "Are you sure you want to disconnect the devices?"):
            return
        if not self._stop_active_acquisition():
            messagebox.showerror("Disconnect failed", "Could not stop active acquisition to disconnect safely.")
            return
        self.worker = None
        self.stop_event.clear()
        self._is_connected = False
        self._connected_meter_port = None
        self._connected_light_source_port = None
        self._pre_run_completed = False
        self._pre_run_output_plan = None
        self._stopping_requested = False
        self._pending_auto_run = False
        self._active_run_set_program = False
        self.connect_status.set("Disconnected")
        self.run_status.set("Idle")
        self._refresh_lamp_and_warmup_status()
        self._update_control_states()

    def _update_control_states(self) -> None:
        acquisition_active = self.worker is not None
        running = acquisition_active and not self._stopping_requested
        pre_run_active = running and not self._active_run_set_program
        run_active = running and self._active_run_set_program

        self.connect_btn.config(state=(tk.DISABLED if self._is_connected or acquisition_active else tk.NORMAL))
        self.disconnect_btn.config(state=(tk.NORMAL if self._is_connected else tk.DISABLED))
        can_start_pre_run = self._is_connected and not acquisition_active
        can_start_run_idle = self._is_connected and not acquisition_active and self._pre_run_completed
        can_start_run_while_pre_run = pre_run_active
        can_stop = acquisition_active and not self._stopping_requested

        self.start_measure_btn.config(state=(tk.NORMAL if can_start_pre_run else tk.DISABLED))
        self.start_program_btn.config(
            state=(tk.NORMAL if (can_start_run_idle or can_start_run_while_pre_run) else tk.DISABLED)
        )
        self.stop_btn.config(state=(tk.NORMAL if can_stop else tk.DISABLED))
        lamp_state = (
            tk.NORMAL
            if (self.app_config.enable_manual_lamp_controls and self._is_connected and not acquisition_active)
            else tk.DISABLED
        )
        self.lamp_on_btn.config(state=lamp_state)
        self.lamp_off_btn.config(state=lamp_state)

    def start_measurements(self) -> None:
        self._start_acquisition(run_set_program=False)

    def start_set_program(self) -> None:
        self._start_acquisition(run_set_program=True)

    def _start_acquisition(self, run_set_program: bool, bypass_unstable_warning: bool = False) -> None:
        if self.worker is not None:
            if run_set_program and not self._active_run_set_program and not self._stopping_requested:
                if not bypass_unstable_warning and not self._is_ph_stable:
                    proceed = messagebox.askyesno(
                        "pH not stable yet",
                        "pH is not yet stable. Do you want to start Run anyway?",
                    )
                    if not proceed:
                        return
                self._pending_auto_run = True
                self._stopping_requested = True
                self.stop_event.set()
                self.run_status.set("Starting Run...")
                self._update_control_states()
                return
            messagebox.showinfo("Already running", "Acquisition is already in progress.")
            return
        if not self._is_connected:
            messagebox.showerror("Cannot start", "Connect devices before starting Pre-run/Run.")
            return
        if run_set_program and not self._pre_run_completed:
            messagebox.showerror("Cannot start", "Run requires a completed current Pre-run.")
            return
        try:
            self._ensure_lamp_ready_for_run()
            if run_set_program and not bypass_unstable_warning and not self._is_ph_stable:
                proceed = messagebox.askyesno(
                    "pH not stable yet",
                    "pH is not yet stable. Do you want to start Run anyway?",
                )
                if not proceed:
                    return

            schedule_blocks = self._build_fixed_schedule() if run_set_program else []
            sample_interval = int(self.interval_var.get())
            if sample_interval < self._MIN_SAMPLE_INTERVAL_S:
                raise ValueError(f"Sampling interval must be at least {self._MIN_SAMPLE_INTERVAL_S} seconds.")

            project_dir = self._get_project_directory()
            output_paths = self._get_output_paths(project_dir)
            if run_set_program:
                output_plan = self._get_run_output_overwrite_plan(project_dir)
            else:
                output_plan = self._collect_pre_run_output_overwrite_plan(project_dir, output_paths)
                self._pre_run_output_plan = output_plan
            csv_path = output_paths["run_csv"] if run_set_program else output_paths["pre_run_csv"]
            csv_overwrite = bool(output_plan["run_csv_overwrite"] if run_set_program else output_plan["pre_run_csv_overwrite"])
            settings_overwrite = bool(output_plan["settings_overwrite"])
            log_overwrite = bool(output_plan["log_overwrite"])

            if csv_overwrite:
                csv_path.unlink(missing_ok=True)
            if settings_overwrite:
                output_paths["settings_json"].unlink(missing_ok=True)

            self._open_communication_log(output_paths["communication_log"], overwrite=log_overwrite)
            self._write_settings_json(output_paths["settings_json"])
            self._save_last_settings()

            controller = self._build_connected_controller()

            self.samples = []
            self.run_start = None
            self._run_start_marker = None
            self._run_end_marker = None
            self._last_run_sample_at = None
            self._run_failed = False
            self._active_run_set_program = run_set_program
            self._stopping_requested = False
            self._pending_auto_run = False
            if not run_set_program:
                self._pre_run_completed = False
            self.stop_event.clear()

            self.worker = AcquisitionWorker(
                controller=controller,
                csv_path=csv_path,
                sample_interval_s=sample_interval,
                schedule=schedule_blocks,
                run_set_program=run_set_program,
                out_queue=self.queue,
                stop_event=self.stop_event,
            )
            self.schedule_blocks = schedule_blocks
            self._update_control_states()
            self.run_status.set("Running")
            self.worker.start()
        except Exception as exc:
            self._update_control_states()
            messagebox.showerror("Cannot start", str(exc))

    def stop_acquisition(self) -> None:
        if self.worker is None or not self.worker.is_alive():
            return
        self._stopping_requested = True
        self.stop_event.set()
        self.run_status.set("Stopping...")
        self._update_control_states()

    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self.queue.get_nowait()
                if kind == "started":
                    self.run_start = payload["run_start"]
                    self.schedule_blocks = payload["schedule"]
                    if self._active_run_set_program:
                        self._run_start_marker = self.run_start
                        self._run_end_marker = None
                    self.run_status.set("Running")
                    self._stopping_requested = False
                    self._update_control_states()
                    self._redraw_plot()
                elif kind == "sample":
                    self.samples.append(payload)
                    if self._active_run_set_program:
                        self._last_run_sample_at = payload.timestamp
                    self._refresh_stability_status()
                    if (
                        not self._active_run_set_program
                        and self.app_config.enable_auto_run_when_stable
                        and self.auto_run_when_stable_var.get()
                        and self._is_ph_stable
                        and not self._pending_auto_run
                    ):
                        self._pending_auto_run = True
                        self._stopping_requested = True
                        self.run_status.set("Stable pH detected — auto-starting Run...")
                        self.stop_event.set()
                        self._update_control_states()
                    else:
                        self.run_status.set(f"Running — {len(self.samples)} sample(s)")
                    self._redraw_plot()
                elif kind == "comm":
                    self._handle_communication_event(payload)
                elif kind == "error":
                    self._run_failed = True
                    self.run_status.set("Error")
                    self._pre_run_completed = False
                    self._update_control_states()
                    messagebox.showerror("Acquisition error", payload)
                elif kind == "done":
                    if self._run_failed:
                        self.run_status.set("Error")
                    elif self._pending_auto_run:
                        self.run_status.set("Starting Run...")
                    elif not self.stop_event.is_set():
                        self.run_status.set("Idle")
                    else:
                        self.run_status.set("Stopped")
                    just_finished_run_set_program = self._active_run_set_program
                    if just_finished_run_set_program:
                        self._run_end_marker = self._last_run_sample_at
                    if not self._run_failed and not just_finished_run_set_program:
                        self._pre_run_completed = True
                    if self._run_failed:
                        self._pre_run_completed = False
                        self._pre_run_output_plan = None
                    should_start_run = self._pending_auto_run and not self._run_failed
                    self._pending_auto_run = False
                    self._stopping_requested = False
                    self._active_run_set_program = False
                    self.worker = None
                    self._update_control_states()
                    self._redraw_plot()
                    if should_start_run:
                        self.after(100, lambda: self._start_acquisition(run_set_program=True, bypass_unstable_warning=True))
        except queue.Empty:
            pass
        self._refresh_lamp_and_warmup_status()
        self.after(200, self._poll_queue)

    def _redraw_plot(self) -> None:
        self.ax_ph.clear()
        self.ax_temp.clear()
        self._configure_plot()

        if self.samples:
            xs = [sample.timestamp for sample in self.samples]
            ph_values = [sample.ph for sample in self.samples]
            temp_values = [sample.temperature for sample in self.samples]
            temp_span = max(temp_values) - min(temp_values)
            display_gap = 0.05 * max(1.0, temp_span)
            display_temp_values = [value + display_gap for value in temp_values]
            self.ax_ph.plot(xs, ph_values, color="tab:blue", label="pH")
            self.ax_temp.plot(xs, display_temp_values, color="tab:red", label="Temperature")

            ph_min, ph_max = min(ph_values), max(ph_values)
            temp_min, temp_max = min(display_temp_values), max(display_temp_values)
            self.ax_ph.set_ylim(ph_min - 0.1 * max(1.0, abs(ph_min)), ph_max + 0.1 * max(1.0, abs(ph_max)))
            self.ax_temp.set_ylim(
                temp_min - 0.1 * max(1.0, abs(temp_min)),
                temp_max + 0.1 * max(1.0, abs(temp_max)),
            )

        if self.run_start and self.schedule_blocks:
            cursor = self.run_start
            for block in self.schedule_blocks:
                end = cursor + timedelta(seconds=block.duration_s)
                if block.state == "on":
                    self.ax_ph.axvspan(cursor, end, color="gold", alpha=0.18)
                cursor = end

        self._draw_run_markers()

        self.ax_ph.set_xlabel("Time")
        self.ax_ph.xaxis.set_major_locator(AutoDateLocator())
        self.ax_ph.xaxis.set_major_formatter(DateFormatter("%H:%M:%S"))
        self.ax_ph.grid(True, alpha=0.25)
        self.fig.tight_layout()
        self.canvas.draw_idle()

    def _draw_run_markers(self) -> None:
        if self._run_start_marker is None:
            return
        self.ax_ph.axvline(self._run_start_marker, color="green", linestyle="--", linewidth=1.1, alpha=0.9)
        self.ax_ph.annotate(
            "Run start",
            xy=(self._run_start_marker, 1.0),
            xycoords=("data", "axes fraction"),
            xytext=(4, -6),
            textcoords="offset points",
            color="green",
            fontsize=8,
            rotation=90,
            va="top",
        )
        if self._run_end_marker is not None:
            self.ax_ph.axvline(self._run_end_marker, color="black", linestyle="--", linewidth=1.1, alpha=0.9)
            self.ax_ph.annotate(
                "Run end",
                xy=(self._run_end_marker, 1.0),
                xycoords=("data", "axes fraction"),
                xytext=(4, -6),
                textcoords="offset points",
                color="black",
                fontsize=8,
                rotation=90,
                va="top",
            )

    def _on_close(self) -> None:
        try:
            self._save_last_settings()
        except Exception:
            pass
        self._stop_active_acquisition()
        self._is_connected = False
        self._connected_meter_port = None
        self._connected_light_source_port = None
        self._pre_run_completed = False
        self._stopping_requested = False
        self._close_communication_log()
        self.destroy()
