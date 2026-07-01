from __future__ import annotations

import json
import queue
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, TextIO

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

try:
    import cv2
except ImportError:  # optional dependency for camera preview
    cv2 = None

try:
    from PIL import Image, ImageTk
except ImportError:  # optional dependency for camera preview rendering
    Image = None
    ImageTk = None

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
    _MIN_LIGHT_INTENSITY = 5
    _MAX_LIGHT_INTENSITY = 100
    _DEFAULT_LIGHT_INTENSITY = 40
    _DEFAULT_PLOT_WINDOW_S = 600
    _DEFAULT_STABILITY_WINDOW_S = 60
    _DEFAULT_STABILITY_TOLERANCE = 0.00001
    _PLOT_X_MARGIN_FRACTION = 0.05
    _Y_RANGE_PADDING_FRACTION = 0.10
    _PH_MIN_Y_RANGE = 0.2
    _TEMP_MIN_Y_RANGE = 1.0
    _MAX_QUEUE_EVENTS_PER_POLL = 250
    _COMM_LOG_MAX_LINES = 3000
    _COMM_LOG_TRIM_TO_LINES = 2500
    _CONTROLS_PANEL_WIDTH = 480
    _CONTROLS_PANEL_HEIGHT = 420
    _LAST_SETTINGS_PATH = Path.home() / ".rhodopsin_pump_gui_last_settings.json"
    _CAMERA_REFRESH_MS = 100
    _CAMERA_DEFAULT_WIDTH = 420
    _CAMERA_DEFAULT_HEIGHT = 320

    def __init__(self):
        super().__init__()
        self.title("Rhodopsin pump GUI")
        self.geometry("1380x860")
        self.resizable(True, True)

        icon_path = Path(__file__).parent / "assets" / "logo.png"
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
        self._camera_capture = None
        self._camera_photo: Optional[tk.PhotoImage] = None
        self._camera_running = False
        self._camera_preview_host: Optional[ttk.Frame] = None
        self._camera_aspect_ratio: Optional[float] = None

        self._communication_log_fh: Optional[TextIO] = None
        self._communication_log_path: Optional[Path] = None
        self._visible_comm_lines: list[tuple[datetime, str]] = []
        self._redraw_pending = False
        self._force_next_redraw = False
        self._last_plot_redraw_monotonic = 0.0

        self._build_ui()
        self._load_last_settings()
        self._set_detected_port_status()
        self._start_camera_preview()
        self._update_control_states()
        self._refresh_stability_status()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(200, self._poll_queue)

    def _build_ui(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        main_layout = ttk.Frame(self)
        main_layout.grid(row=0, column=0, sticky="nsew")
        main_layout.columnconfigure(0, weight=1)
        main_layout.rowconfigure(1, weight=1)

        top_row = ttk.Frame(main_layout)
        top_row.grid(row=0, column=0, sticky="ew")
        top_row.columnconfigure(1, weight=1)
        top_row.columnconfigure(2, weight=1)

        controls = ttk.Frame(
            top_row,
            padding=10,
            width=self._CONTROLS_PANEL_WIDTH,
            height=self._CONTROLS_PANEL_HEIGHT,
        )
        controls.columnconfigure(0, weight=1)
        controls.grid_propagate(False)
        controls.grid(row=0, column=0, sticky="nsw")

        comm_panel = ttk.Frame(top_row, padding=10)
        comm_panel.columnconfigure(0, weight=1)
        comm_panel.rowconfigure(1, weight=1)
        comm_panel.grid(row=0, column=1, sticky="nsew")
        self.comm_panel = comm_panel

        camera_panel = ttk.Frame(top_row, padding=10)
        camera_panel.columnconfigure(0, weight=1)
        camera_panel.rowconfigure(1, weight=1)
        camera_panel.grid(row=0, column=2, sticky="nsew")
        ttk.Label(camera_panel, text="USB camera").grid(row=0, column=0, sticky="w")
        camera_preview_host = ttk.Frame(camera_panel)
        camera_preview_host.columnconfigure(0, weight=1)
        camera_preview_host.rowconfigure(0, weight=1)
        camera_preview_host.grid(row=1, column=0, sticky="ns", pady=(8, 4))
        camera_preview_host.grid_propagate(False)
        self._camera_preview_host = camera_preview_host
        self.camera_preview = ttk.Label(camera_preview_host, text="Camera preview unavailable", anchor="center")
        self.camera_preview.grid(row=0, column=0, sticky="nsew")
        self.camera_status = tk.StringVar(value="Camera: initializing")
        ttk.Label(camera_panel, textvariable=self.camera_status).grid(row=2, column=0, sticky="w")

        plot_frame = ttk.Frame(main_layout, padding=10)
        plot_frame.rowconfigure(0, weight=1)
        plot_frame.columnconfigure(0, weight=1)
        plot_frame.grid(row=1, column=0, sticky="nsew")

        project_row = ttk.Frame(controls)
        project_row.grid(row=0, column=0, sticky="w")
        ttk.Label(project_row, text="Project directory").grid(row=0, column=0, sticky="w")
        self.project_dir_var = tk.StringVar()
        ttk.Entry(project_row, textvariable=self.project_dir_var, width=38).grid(row=0, column=1, sticky="w", padx=(6, 0))
        ttk.Button(project_row, text="Browse", command=self._browse_project_directory).grid(row=0, column=2, padx=(6, 0))
        ttk.Separator(controls, orient="horizontal").grid(row=1, column=0, sticky="ew", pady=(10, 2))
        
        #ttk.Button(controls, text="Import settings.json", command=self._import_settings_json).grid(
        #    row=1, column=0, sticky="w", pady=(8, 0)
        #)

        settings_row = ttk.Frame(controls)
        settings_row.grid(row=2, column=0, sticky="w", pady=(8, 0))
        ttk.Label(settings_row, text="Sampling interval (sec)").grid(row=0, column=0, sticky="w")
        self.interval_var = tk.StringVar(value=str(self._MIN_SAMPLE_INTERVAL_S))
        ttk.Spinbox(
            settings_row,
            from_=self._MIN_SAMPLE_INTERVAL_S,
            to=3600,
            increment=1,
            textvariable=self.interval_var,
            width=10,
            state="readonly",
        ).grid(row=0, column=1, sticky="w", padx=(4, 0))
        ttk.Label(settings_row, text="Plot window (sec)").grid(row=0, column=2, sticky="w", padx=(14, 0))
        self.plot_window_var = tk.StringVar(value=str(self._DEFAULT_PLOT_WINDOW_S))
        ttk.Spinbox(
            settings_row,
            from_=1,
            to=86400,
            increment=1,
            textvariable=self.plot_window_var,
            width=10,
            state="readonly",
        ).grid(row=0, column=3, sticky="w", padx=(4, 0))
        self.plot_window_var.trace_add("write", self._on_plot_window_changed)

        ttk.Separator(controls).grid(row=3, column=0, sticky="ew", pady=10)

        stability_controls = ttk.Frame(controls)
        stability_controls.grid(row=4, column=0, sticky="w", pady=(6, 0))
        stability_controls.columnconfigure(0, weight=0)
        stability_controls.columnconfigure(1, weight=0)

        stability_left = ttk.Frame(stability_controls)
        stability_left.grid(row=0, column=0, sticky="w", padx=(0, 6))
        stability_right = ttk.Frame(stability_controls)
        stability_right.grid(row=0, column=1, sticky="w", padx=(6, 0))

        stability_left_row = ttk.Frame(stability_left)
        stability_left_row.grid(row=0, column=0, sticky="w")
        ttk.Label(stability_left_row, text="Stability window (sec)").grid(row=0, column=0, sticky="w")
        self.stability_window_var = tk.StringVar(value=str(self._DEFAULT_STABILITY_WINDOW_S))
        ttk.Spinbox(
            stability_left_row,
            from_=5,
            to=3600,
            increment=1,
            textvariable=self.stability_window_var,
            width=10,
            state="readonly",
        ).grid(row=0, column=1, sticky="w", padx=(4, 0))

        stability_right_row = ttk.Frame(stability_right)
        stability_right_row.grid(row=0, column=0, sticky="w")
        ttk.Label(stability_right_row, text="Stability tolerance |slope|").grid(row=0, column=0, sticky="w")
        self.stability_tolerance_var = tk.StringVar(value=f"{self._DEFAULT_STABILITY_TOLERANCE:.4f}")
        ttk.Entry(stability_right_row, textvariable=self.stability_tolerance_var, width=12).grid(
            row=0, column=1, sticky="w", padx=(4, 0)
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
        self.auto_run_when_stable_check.grid(row=5, column=0, sticky="w", pady=(6, 0))

        stability_status_row = ttk.Frame(controls)
        stability_status_row.grid(row=6, column=0, sticky="w", pady=(4, 0))
        self.stability_status = tk.StringVar(value="pH stability: waiting for samples")
        self.stability_status_label = tk.Label(
            stability_status_row,
            textvariable=self.stability_status,
            anchor="w",
            fg="dark red",
        )
        self.stability_status_label.grid(row=0, column=0, sticky="w")
        self.stability_indicator = tk.StringVar(value="UNSTABLE")
        self.stability_indicator_label = tk.Label(
            stability_status_row,
            textvariable=self.stability_indicator,
            anchor="w",
            fg="dark red",
        )
        self.stability_indicator_label.grid(row=0, column=1, sticky="w", padx=(8, 0))

        ttk.Separator(controls).grid(row=7, column=0, sticky="ew", pady=10)

        intervals = ttk.Frame(controls)
        intervals.grid(row=8, column=0, sticky="w", pady=(6, 0))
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

        ttk.Separator(controls).grid(row=9, column=0, sticky="ew", pady=10)
        action_button_width = 14
        connect_row = ttk.Frame(controls)
        connect_row.grid(row=10, column=0, sticky="w", pady=(4, 0))
        self.connect_btn = ttk.Button(connect_row, text="Connect", command=self.connect_devices, width=action_button_width)
        self.connect_btn.grid(row=0, column=0, sticky="w")
        self.disconnect_btn = ttk.Button(
            connect_row,
            text="Disconnect",
            command=self.disconnect_devices,
            width=action_button_width,
        )
        self.disconnect_btn.grid(row=0, column=1, sticky="w", padx=(6, 0))

        self.connect_status = tk.StringVar(value="Disconnected")
        ttk.Label(controls, textvariable=self.connect_status, foreground="blue").grid(
            row=11, column=0, sticky="w", pady=(4, 0)
        )

        lamp_row = ttk.Frame(controls)
        intensity_row = ttk.Frame(controls)
        intensity_row.grid(row=12, column=0, sticky="w", pady=(8, 0))
        ttk.Label(intensity_row, text="Light intensity").grid(row=0, column=0, sticky="w")
        self.light_intensity_var = tk.StringVar(value=str(self._DEFAULT_LIGHT_INTENSITY))
        self.light_intensity_spinbox = ttk.Spinbox(
            intensity_row,
            from_=self._MIN_LIGHT_INTENSITY,
            to=self._MAX_LIGHT_INTENSITY,
            increment=1,
            textvariable=self.light_intensity_var,
            width=10,
            state="readonly",
        )
        self.light_intensity_spinbox.grid(row=0, column=1, sticky="w", padx=(6, 0))

        lamp_row = ttk.Frame(controls)
        lamp_row.grid(row=13, column=0, sticky="w", pady=(8, 0))
        self.lamp_on_btn = ttk.Button(lamp_row, text="Lamp ON", command=self.turn_lamp_on, width=action_button_width)
        self.lamp_on_btn.grid(row=0, column=0, sticky="w")
        self.lamp_off_btn = ttk.Button(lamp_row, text="Lamp OFF", command=self.turn_lamp_off, width=action_button_width)
        self.lamp_off_btn.grid(row=0, column=1, sticky="w", padx=(6, 0))
        self.lamp_status = tk.StringVar(value=self._build_lamp_status())
        ttk.Label(lamp_row, textvariable=self.lamp_status).grid(row=0, column=2, sticky="w", padx=(8, 0))

        run_row = ttk.Frame(controls)
        run_row.grid(row=14, column=0, sticky="w", pady=(8, 0))
        self.start_measure_btn = ttk.Button(run_row, text="Pre-run", command=self.start_measurements, width=action_button_width)
        self.start_measure_btn.grid(row=0, column=0, sticky="w")
        self.start_program_btn = ttk.Button(run_row, text="Run", command=self.start_set_program, width=action_button_width)
        self.start_program_btn.grid(row=0, column=1, sticky="w", padx=(6, 0))
        self.stop_btn = ttk.Button(run_row, text="Stop", command=self.stop_acquisition, width=action_button_width)
        self.stop_btn.grid(row=0, column=2, sticky="w", padx=(6, 0))

        self.run_status = tk.StringVar(value="Idle")
        ttk.Label(controls, textvariable=self.run_status).grid(row=15, column=0, sticky="w", pady=(6, 0))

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

    def _append_communication_line(self, line: str, event_timestamp: datetime) -> None:
        self._visible_comm_lines.append((event_timestamp, line))
        self._prune_visible_communication_lines(event_timestamp)
        self._refresh_communication_text_widget()

    def _refresh_communication_text_widget(self) -> None:
        visible_lines = [line for _, line in self._visible_comm_lines]
        self.comm_text.config(state=tk.NORMAL)
        self.comm_text.delete("1.0", tk.END)
        if visible_lines:
            self.comm_text.insert(tk.END, "\n".join(visible_lines) + "\n")
        self.comm_text.see(tk.END)
        self.comm_text.config(state=tk.DISABLED)

    def _prune_visible_communication_lines(self, reference_timestamp: datetime) -> bool:
        window_s = self._get_plot_window_seconds()
        cutoff = reference_timestamp - timedelta(seconds=window_s)
        removed = False
        while self._visible_comm_lines and self._visible_comm_lines[0][0] < cutoff:
            self._visible_comm_lines.pop(0)
            removed = True
        return removed

    def _handle_communication_event(self, payload: dict[str, str]) -> None:
        timestamp = payload.get("timestamp", datetime.now().isoformat(timespec="seconds"))
        try:
            parsed_timestamp = datetime.fromisoformat(timestamp)
        except ValueError:
            parsed_timestamp = datetime.now()
            timestamp = parsed_timestamp.isoformat(timespec="seconds")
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
        self._append_communication_line(line, parsed_timestamp)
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
        meter_port = find_meter_port()
        light_source_port = find_lamp_port()
        if meter_port and light_source_port:
            self.connect_status.set("Detected pH meter and light source.")
        elif meter_port:
            self.connect_status.set("Detected pH meter (light source not detected).")
        elif light_source_port:
            self.connect_status.set("Detected light source only (pH meter not detected).")
        else:
            self.connect_status.set("No valid pH meter/light source endpoints detected.")

    def _detect_device_ports(self) -> tuple[str, Optional[str]]:
        meter_port = find_meter_port()
        if meter_port is None:
            raise RuntimeError("Could not identify pH meter WinUSB endpoint (VID=0x11FB PID=0x100B).")
        light_source_port = find_lamp_port()
        return meter_port, light_source_port

    def _build_controller(self, meter_port: str, light_source_port: Optional[str]) -> DeviceController:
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
        light_source_endpoint = (
            SerialEndpoint(
                light_source_port,
                self._SHUTTER_BAUD,
                role="light source",
                traffic_callback=self._emit_communication_event,
            )
            if light_source_port
            else None
        )
        return DeviceController(
            meter=meter_endpoint,
            shutter=light_source_endpoint,
            shutter_open_cmd=self._SHUTTER_OPEN_CMD,
            shutter_close_cmd=self._SHUTTER_CLOSE_CMD,
            meter_user_id=self.app_config.meter_user_id,
            allow_lamp_power_switching=self.app_config.enable_manual_lamp_controls,
        )

    def _build_connected_controller(self, require_light_source: bool = False) -> DeviceController:
        if not self._is_connected or not self._connected_meter_port:
            raise RuntimeError("Devices are not connected.")
        if require_light_source and not self._connected_light_source_port:
            raise RuntimeError("Light source is not connected.")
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
        if self._is_connected and not self._connected_light_source_port:
            return "Warm-up: unavailable"
        if not self._lamp_is_on:
            return "Warm-up: inactive"
        remaining = self._lamp_warmup_remaining_seconds()
        if remaining > 0:
            return f"Warm-up: {self._format_seconds(remaining)} remaining"
        return "Warm-up: ready"

    def _build_lamp_status(self) -> str:
        if self._is_connected and not self._connected_light_source_port:
            return "Lamp: unavailable | Warm-up: unavailable"
        return f"Lamp: {'ON' if self._lamp_is_on else 'OFF'} | {self._build_warmup_status()}"

    def _refresh_lamp_and_warmup_status(self) -> None:
        self.lamp_status.set(self._build_lamp_status())

    def _set_lamp_power(self, on: bool) -> None:
        controller = self._build_connected_controller(require_light_source=True)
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
        controller = self._build_connected_controller(require_light_source=True)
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
        self.ax_temp.set_ylabel("T°C", color="tab:red", rotation=270)
        self.ax_temp.yaxis.set_label_position("right")
        self.ax_temp.yaxis.tick_right()
        self.ax_temp.tick_params(axis="y", labelcolor="tab:red")
        self.ax_ph.xaxis.set_major_locator(AutoDateLocator())
        self.ax_ph.xaxis.set_major_formatter(DateFormatter("%H:%M:%S"))
        self.ax_ph.grid(True, alpha=0.25)
        self.fig.tight_layout()

    def _start_camera_preview(self) -> None:
        if cv2 is None or Image is None or ImageTk is None:
            self.camera_status.set("Camera: unavailable (install opencv-python and Pillow)")
            self.camera_preview.config(text="Camera dependencies are not installed", image="")
            return
        capture = cv2.VideoCapture(0)
        if not capture.isOpened():
            self.camera_status.set("Camera: no default USB camera detected")
            self.camera_preview.config(text="No camera signal", image="")
            capture.release()
            return
        self._camera_capture = capture
        self._camera_running = True
        self._camera_aspect_ratio = None
        self.camera_status.set("Camera: live")
        self._refresh_camera_frame()

    def _refresh_camera_frame(self) -> None:
        if not self._camera_running or self._camera_capture is None:
            return
        ok, frame = self._camera_capture.read()
        if not ok:
            self.camera_status.set("Camera: signal lost")
            self.camera_preview.config(text="No camera signal", image="")
            self.after(self._CAMERA_REFRESH_MS, self._refresh_camera_frame)
            return
        frame_rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        image = Image.fromarray(frame_rgb)
        preview_host = self._camera_preview_host if self._camera_preview_host is not None else self.camera_preview
        target_width = preview_host.winfo_width()
        target_height = preview_host.winfo_height()
        if target_width <= 1 or target_height <= 1:
            target_width = self._CAMERA_DEFAULT_WIDTH
            target_height = self._CAMERA_DEFAULT_HEIGHT
        src_width, src_height = image.size
        if self._camera_aspect_ratio is None and src_height > 0:
            self._camera_aspect_ratio = src_width / src_height
        aspect_ratio = self._camera_aspect_ratio if self._camera_aspect_ratio is not None else (src_width / src_height)
        target_width = max(1, int(target_height * aspect_ratio))
        if self._camera_preview_host is not None:
            self._camera_preview_host.configure(width=target_width)
        image = image.resize((target_width, target_height), Image.LANCZOS)
        self._camera_photo = ImageTk.PhotoImage(image=image)
        self.camera_preview.config(image=self._camera_photo, text="")
        self.after(self._CAMERA_REFRESH_MS, self._refresh_camera_frame)

    def _stop_camera_preview(self) -> None:
        self._camera_running = False
        self._camera_aspect_ratio = None
        if self._camera_capture is not None:
            self._camera_capture.release()
            self._camera_capture = None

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
            "device_settings_txt": project_dir / "device_settings.txt",
        }

    def _collect_pre_run_output_overwrite_plan(
        self, project_dir: Path, output_paths: dict[str, Path]
    ) -> dict[str, object]:
        return {
            "project_dir": str(project_dir),
            "pre_run_csv_overwrite": self._confirm_overwrite(output_paths["pre_run_csv"], "pre_run.csv"),
            "run_csv_overwrite": self._confirm_overwrite(output_paths["run_csv"], "run.csv"),
            "settings_overwrite": self._confirm_overwrite(output_paths["settings_json"], "settings.json"),
            "device_settings_overwrite": self._confirm_overwrite(
                output_paths["device_settings_txt"],
                "device_settings.txt",
            ),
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

    def _get_light_intensity_setting(self) -> int:
        try:
            intensity = int(self.light_intensity_var.get())
        except ValueError as exc:
            raise ValueError("Light intensity must be an integer.") from exc
        if intensity < self._MIN_LIGHT_INTENSITY or intensity > self._MAX_LIGHT_INTENSITY:
            raise ValueError(
                f"Light intensity must be between {self._MIN_LIGHT_INTENSITY} and {self._MAX_LIGHT_INTENSITY}."
            )
        return intensity

    def _get_plot_window_seconds(self) -> int:
        try:
            window_s = int(self.plot_window_var.get())
        except ValueError as exc:
            raise ValueError("Plot window must be an integer number of seconds.") from exc
        if window_s <= 0:
            raise ValueError("Plot window must be greater than zero.")
        return window_s

    def _on_plot_window_changed(self, *_args: str) -> None:
        if not hasattr(self, "ax_ph") or not hasattr(self, "ax_temp"):
            return
        self._prune_visible_communication_lines(datetime.now())
        self._refresh_communication_text_widget()
        self._redraw_plot()
        self._last_plot_redraw_monotonic = time.monotonic()

    def _get_sampling_interval_seconds(self) -> int:
        try:
            sample_interval = int(self.interval_var.get())
        except ValueError as exc:
            raise ValueError("Sampling interval must be an integer number of seconds.") from exc
        if sample_interval < self._MIN_SAMPLE_INTERVAL_S:
            raise ValueError(f"Sampling interval must be at least {self._MIN_SAMPLE_INTERVAL_S} seconds.")
        return sample_interval

    def _collect_settings_payload(self) -> dict[str, object]:
        window_s, tolerance = self._get_stability_parameters()
        return {
            "project_directory": self.project_dir_var.get().strip(),
            "sampling_interval_s": int(self.interval_var.get()),
            "light_intensity": self._get_light_intensity_setting(),
            "plot_window_s": self._get_plot_window_seconds(),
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
        if "light_intensity" in payload:
            intensity = int(payload["light_intensity"])
            if intensity < self._MIN_LIGHT_INTENSITY or intensity > self._MAX_LIGHT_INTENSITY:
                raise ValueError(
                    f"Light intensity must be between {self._MIN_LIGHT_INTENSITY} and {self._MAX_LIGHT_INTENSITY}."
                )
            self.light_intensity_var.set(str(intensity))
        if "plot_window_s" in payload:
            plot_window_s = int(payload["plot_window_s"])
            if plot_window_s <= 0:
                raise ValueError("Plot window must be greater than zero.")
            self.plot_window_var.set(str(plot_window_s))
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

    @staticmethod
    def _write_device_settings_txt(path: Path, payload: dict[str, str]) -> None:
        lines = [f"{key}={value}" for key, value in payload.items()]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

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
            if light_source_port is not None:
                desired_intensity = self._get_light_intensity_setting()
                controller.ensure_light_intensity(desired_intensity)
                self.light_intensity_var.set(str(desired_intensity))
                self._lamp_is_on = controller.read_lamp_power()
            else:
                self._lamp_is_on = False
                self._lamp_turned_on_at = None
            self._connected_meter_port = meter_port
            self._connected_light_source_port = light_source_port
            self._is_connected = True
            self._pre_run_completed = False
            self._pre_run_output_plan = None
            self._stopping_requested = False
            if light_source_port is not None:
                self.connect_status.set("Connected to pH meter and light source.")
            else:
                self.connect_status.set("Connected to pH meter (light source not detected). Pre-run available; Run disabled.")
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

    def _return_devices_to_local_mode(self) -> None:
        if not self._is_connected:
            return
        controller = self._build_connected_controller()
        controller.open()
        controller.close()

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
        try:
            self._return_devices_to_local_mode()
        except Exception as exc:
            messagebox.showwarning(
                "Disconnect warning",
                f"Could not confirm return to local mode before disconnecting: {exc}",
            )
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
        has_light_source = self._connected_light_source_port is not None

        self.connect_btn.config(state=(tk.DISABLED if self._is_connected or acquisition_active else tk.NORMAL))
        self.disconnect_btn.config(state=(tk.NORMAL if self._is_connected else tk.DISABLED))
        can_start_pre_run = self._is_connected and not acquisition_active
        can_start_run_idle = self._is_connected and has_light_source and not acquisition_active and self._pre_run_completed
        can_start_run_while_pre_run = pre_run_active and has_light_source
        can_stop = acquisition_active and not self._stopping_requested

        self.start_measure_btn.config(state=(tk.NORMAL if can_start_pre_run else tk.DISABLED))
        self.start_program_btn.config(
            state=(tk.NORMAL if (can_start_run_idle or can_start_run_while_pre_run) else tk.DISABLED)
        )
        self.stop_btn.config(state=(tk.NORMAL if can_stop else tk.DISABLED))
        lamp_state = (
            tk.NORMAL
            if (
                self.app_config.enable_manual_lamp_controls
                and self._is_connected
                and has_light_source
                and not acquisition_active
            )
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
        if run_set_program and self._connected_light_source_port is None:
            messagebox.showerror("Cannot start", "Run requires a connected light source.")
            return
        try:
            if run_set_program:
                self._ensure_lamp_ready_for_run()
            elif self._connected_light_source_port is None:
                messagebox.showwarning(
                    "Pre-run in meter-only mode",
                    "Light source is not connected. Pre-run will continue, but Run is unavailable until light source is connected.",
                )
            if run_set_program and not bypass_unstable_warning and not self._is_ph_stable:
                proceed = messagebox.askyesno(
                    "pH not stable yet",
                    "pH is not yet stable. Do you want to start Run anyway?",
                )
                if not proceed:
                    return

            schedule_blocks = self._build_fixed_schedule() if run_set_program else []
            sample_interval = self._get_sampling_interval_seconds()
            desired_intensity = self._get_light_intensity_setting()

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
            device_settings_overwrite = bool(output_plan.get("device_settings_overwrite", False))
            log_overwrite = bool(output_plan["log_overwrite"])

            if csv_overwrite:
                csv_path.unlink(missing_ok=True)
            if settings_overwrite:
                output_paths["settings_json"].unlink(missing_ok=True)
            if not run_set_program and device_settings_overwrite:
                output_paths["device_settings_txt"].unlink(missing_ok=True)

            self._open_communication_log(output_paths["communication_log"], overwrite=log_overwrite)
            self._write_settings_json(output_paths["settings_json"])
            self._save_last_settings()

            controller = self._build_connected_controller()
            if not run_set_program:
                if self._connected_meter_port is None:
                    raise RuntimeError("Devices are not connected.")
                controller.open()
                try:
                    calibration_history = controller.request_ph_calibration_history()
                    if self._connected_light_source_port is not None:
                        final_intensity = controller.ensure_light_intensity(desired_intensity)
                        self.light_intensity_var.set(str(final_intensity))
                        lamp_on = controller.read_lamp_power()
                    else:
                        final_intensity = desired_intensity
                        lamp_on = False
                finally:
                    controller.close()
                device_settings_payload = {
                    "light_intensity": str(final_intensity),
                    "meter_port": self._connected_meter_port,
                    "light_source_port": self._connected_light_source_port or "unavailable",
                    "sampling_interval_s": str(sample_interval),
                    "lamp_on": "true" if lamp_on else "false",
                }
                for key, value in calibration_history.items():
                    device_settings_payload[f"ph_calibration_{key}"] = value
                self._write_device_settings_txt(output_paths["device_settings_txt"], device_settings_payload)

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
            for _ in range(self._MAX_QUEUE_EVENTS_PER_POLL):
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
                    self._redraw_pending = True
                    self._force_next_redraw = True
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
                    self._redraw_pending = True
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
                    self._redraw_pending = True
                    self._force_next_redraw = True
                    if should_start_run:
                        self.after(100, lambda: self._start_acquisition(run_set_program=True, bypass_unstable_warning=True))
        except queue.Empty:
            pass
        if self._redraw_pending:
            redraw_interval_s = self._get_sampling_interval_seconds()
            now_mono = time.monotonic()
            if self._force_next_redraw or (now_mono - self._last_plot_redraw_monotonic) >= redraw_interval_s:
                self._redraw_plot()
                self._last_plot_redraw_monotonic = now_mono
                self._redraw_pending = False
                self._force_next_redraw = False
        if self._prune_visible_communication_lines(datetime.now()):
            self._refresh_communication_text_widget()
        self._refresh_lamp_and_warmup_status()
        self.after(200, self._poll_queue)

    def _get_time_axis_limits(self, latest_timestamp: datetime) -> tuple[datetime, datetime]:
        plot_window_s = self._get_plot_window_seconds()
        margin_s = plot_window_s * self._PLOT_X_MARGIN_FRACTION
        return (
            latest_timestamp - timedelta(seconds=plot_window_s + margin_s),
            latest_timestamp + timedelta(seconds=margin_s),
        )

    def _compute_y_limits(self, values: list[float], min_range: float) -> tuple[float, float]:
        value_min = min(values)
        value_max = max(values)
        data_range = value_max - value_min
        padded_range = data_range * (1.0 + (2.0 * self._Y_RANGE_PADDING_FRACTION))
        target_range = max(min_range, padded_range)
        center = (value_min + value_max) / 2.0
        half_range = target_range / 2.0
        return center - half_range, center + half_range

    def _draw_latest_value_overlays(self, latest_sample: Sample) -> None:
        self.ax_ph.text(
            0.01,
            0.98,
            f"pH {latest_sample.ph:.3f}",
            transform=self.ax_ph.transAxes,
            ha="left",
            va="top",
            color="tab:blue",
            fontsize=20,
            fontweight="bold",
        )
        interval_elapsed_label = self._build_active_run_interval_elapsed_label(latest_sample.timestamp)
        if interval_elapsed_label is not None:
            self.ax_ph.text(
                0.20,
                0.98,
                interval_elapsed_label,
                transform=self.ax_ph.transAxes,
                ha="left",
                va="top",
                color="green",
                fontsize=16,
                fontweight="bold",
            )
        self.ax_ph.text(
            0.99,
            0.98,
            f"{latest_sample.temperature:.2f}°C",
            transform=self.ax_ph.transAxes,
            ha="right",
            va="top",
            color="tab:red",
            fontsize=20,
            fontweight="bold",
        )

    def _build_active_run_interval_elapsed_label(self, reference_timestamp: datetime) -> Optional[str]:
        if (
            not getattr(self, "_active_run_set_program", False)
            or getattr(self, "run_start", None) is None
            or not getattr(self, "schedule_blocks", [])
        ):
            return None
        elapsed_s = (reference_timestamp - self.run_start).total_seconds()
        if elapsed_s < 0:
            return None
        interval_start_s = 0.0
        for block in self.schedule_blocks:
            interval_end_s = interval_start_s + block.duration_s
            if elapsed_s < interval_end_s:
                interval_elapsed_s = int(elapsed_s - interval_start_s)
                return f"Current interval: {self._format_seconds(interval_elapsed_s)}"
            interval_start_s = interval_end_s
        return None

    def _redraw_plot(self) -> None:
        self.ax_ph.clear()
        self.ax_temp.clear()
        self._configure_plot()

        if self.samples:
            latest_sample = self.samples[-1]
            latest_timestamp = latest_sample.timestamp
            x_min, x_max = self._get_time_axis_limits(latest_timestamp)
            visible_samples = [sample for sample in self.samples if sample.timestamp >= x_min]
            if not visible_samples:
                visible_samples = [latest_sample]
            xs = [sample.timestamp for sample in visible_samples]
            ph_values = [sample.ph for sample in visible_samples]
            temp_values = [sample.temperature for sample in visible_samples]
            self.ax_ph.plot(xs, ph_values, color="tab:blue", label="pH")
            self.ax_temp.plot(xs, temp_values, color="tab:red", label="T°C")
            self.ax_ph.set_xlim(x_min, x_max)

            self.ax_ph.set_ylim(*self._compute_y_limits(ph_values, min_range=self._PH_MIN_Y_RANGE))
            self.ax_temp.set_ylim(*self._compute_y_limits(temp_values, min_range=self._TEMP_MIN_Y_RANGE))
            self._draw_latest_value_overlays(latest_sample)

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
            xy=(self._run_start_marker, 0.0),
            xycoords=("data", "axes fraction"),
            xytext=(4, 6),
            textcoords="offset points",
            color="green",
            fontsize=8,
            rotation=90,
            va="bottom",
        )
        if self._run_end_marker is not None:
            self.ax_ph.axvline(self._run_end_marker, color="black", linestyle="--", linewidth=1.1, alpha=0.9)
            self.ax_ph.annotate(
                "Run end",
                xy=(self._run_end_marker, 0.0),
                xycoords=("data", "axes fraction"),
                xytext=(4, 6),
                textcoords="offset points",
                color="black",
                fontsize=8,
                rotation=90,
                va="bottom",
            )

    def _on_close(self) -> None:
        try:
            self._save_last_settings()
        except Exception:
            pass
        self._stop_camera_preview()
        self._stop_active_acquisition()
        if self._is_connected:
            try:
                self._return_devices_to_local_mode()
            except Exception:
                pass
        self._is_connected = False
        self._connected_meter_port = None
        self._connected_light_source_port = None
        self._pre_run_completed = False
        self._stopping_requested = False
        self._close_communication_log()
        self.destroy()
