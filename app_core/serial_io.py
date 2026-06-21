from __future__ import annotations

from datetime import datetime
from typing import Any, Callable, Optional

from serial import EIGHTBITS, PARITY_NONE, STOPBITS_ONE, Serial, SerialException
from serial.tools import list_ports

try:
    import usb.core as usb_core
    import usb.util as usb_util
    import libusb_package
except ImportError:  # optional dependency; detection fails cleanly if unavailable
    usb_core = None
    usb_util = None
    libusb_package = None

METER_VENDOR_ID = 0x11FB
METER_PRODUCT_ID = 0x100B
METER_USB_TARGET = f"WINUSB:{METER_VENDOR_ID:04X}:{METER_PRODUCT_ID:04X}"


def _normalize(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip().lower()


def find_lamp_port() -> Optional[str]:
    ports = [
        port
        for port in list_ports.comports()
        if _normalize(getattr(port, "description", "")).startswith("prolific usb-to-serial comm port")
    ]
    for port in ports:
        try:
            ser = Serial(
                port=port.device,
                baudrate=9600,
                bytesize=EIGHTBITS,
                parity=PARITY_NONE,
                stopbits=STOPBITS_ONE,
                timeout=1.5,
                write_timeout=1.5,
            )
            try:
                ser.reset_input_buffer()
                ser.reset_output_buffer()
                ser.write(b"S?\r\n")
                response = ser.readline().decode("utf-8").strip()
                if "SHUTTER" in response.upper():
                    return port.device
            finally:
                ser.close()
        except (SerialException, ValueError):
            continue
    return None


def find_meter_port(exclude: Optional[set[str]] = None) -> Optional[str]:
    _ = exclude
    if libusb_package is None:
        return None
    device = libusb_package.find(idVendor=METER_VENDOR_ID, idProduct=METER_PRODUCT_ID)
    if device is not None:
        return METER_USB_TARGET
    return None


class SerialEndpoint:
    def __init__(
        self,
        port: str,
        baudrate: int,
        timeout: float = 1.0,
        newline: str = "\r\n",
        rts: Optional[bool] = None,
        role: str = "serial",
        traffic_callback: Optional[Callable[[dict[str, str]], None]] = None,
    ):
        self.port = port
        self.baudrate = baudrate
        self.timeout = timeout
        self.newline = newline
        self.rts = rts
        self.role = role
        self.traffic_callback = traffic_callback
        self._serial: Optional[Serial] = None

    def _emit_traffic(self, direction: str, message: str) -> None:
        if self.traffic_callback is None:
            return
        self.traffic_callback(
            {
                "timestamp": datetime.now().isoformat(timespec="seconds"),
                "direction": direction,
                "role": self.role,
                "port": self.port,
                "message": message,
            }
        )

    def open(self) -> None:
        self._serial = Serial(self.port, self.baudrate, timeout=self.timeout)
        if self.rts is not None:
            self._serial.rts = self.rts
        self._serial.reset_input_buffer()
        self._serial.reset_output_buffer()

    def close(self) -> None:
        if self._serial is not None:
            try:
                self._serial.close()
            finally:
                self._serial = None

    @property
    def serial(self) -> Serial:
        if self._serial is None:
            raise RuntimeError("Serial port is not open.")
        return self._serial

    def write_line(self, text: str) -> None:
        try:
            payload = (text + self.newline).encode("ascii")
        except UnicodeEncodeError as exc:
            raise RuntimeError(f"Serial command must be ASCII encodable: {text!r}") from exc
        self._emit_traffic("TX", text)
        self.serial.write(payload)
        self.serial.flush()

    def read_line(self) -> str:
        raw = self.serial.readline()
        line = raw.decode(errors="replace").strip()
        self._emit_traffic("RX", line)
        return line


class UsbMeterEndpoint:
    def __init__(
        self,
        target: str = METER_USB_TARGET,
        timeout: float = 2.0,
        newline: str = "\r\n",
        role: str = "meter",
        traffic_callback: Optional[Callable[[dict[str, str]], None]] = None,
    ):
        self.target = target
        self.timeout = timeout
        self.newline = newline
        self.role = role
        self.traffic_callback = traffic_callback
        self._device: Any = None
        self._ep_out: Any = None
        self._ep_in: Any = None

    def _emit_traffic(self, direction: str, message: str) -> None:
        if self.traffic_callback is None:
            return
        self.traffic_callback(
            {
                "timestamp": datetime.now().isoformat(timespec="seconds"),
                "direction": direction,
                "role": self.role,
                "port": self.target,
                "message": message,
            }
        )

    def open(self) -> None:
        if libusb_package is None or usb_core is None or usb_util is None:
            raise RuntimeError("WinUSB meter detection requires 'pyusb' and 'libusb-package' packages.")
        device = libusb_package.find(idVendor=METER_VENDOR_ID, idProduct=METER_PRODUCT_ID)
        if device is None:
            raise RuntimeError("FD-70 WinUSB device not found (VID=0x11FB PID=0x100B).")
        device.set_configuration()
        cfg = device.get_active_configuration()
        intf = cfg[(0, 0)]
        ep_out = usb_util.find_descriptor(
            intf,
            custom_match=lambda e: usb_util.endpoint_direction(e.bEndpointAddress) == usb_util.ENDPOINT_OUT,
        )
        ep_in = usb_util.find_descriptor(
            intf,
            custom_match=lambda e: usb_util.endpoint_direction(e.bEndpointAddress) == usb_util.ENDPOINT_IN,
        )
        if not ep_out or not ep_in:
            raise RuntimeError("Could not map FD-70 WinUSB read/write endpoints.")
        self._device = device
        self._ep_out = ep_out
        self._ep_in = ep_in

    def close(self) -> None:
        if self._device is not None and usb_util is not None:
            try:
                usb_util.dispose_resources(self._device)
            finally:
                self._device = None
                self._ep_out = None
                self._ep_in = None

    def write_line(self, text: str) -> None:
        if self._ep_out is None:
            raise RuntimeError("WinUSB meter endpoint is not open.")
        try:
            payload = (text + self.newline).encode("ascii")
        except UnicodeEncodeError as exc:
            raise RuntimeError(f"USB command must be ASCII encodable: {text!r}") from exc
        self._emit_traffic("TX", text)
        self._ep_out.write(payload)

    def read_line(self) -> str:
        if self._ep_in is None:
            raise RuntimeError("WinUSB meter endpoint is not open.")
        timeout_ms = max(1, int(self.timeout * 1000))
        try:
            response = self._ep_in.read(512, timeout=timeout_ms)
        except usb_core.USBError as exc:
            raise RuntimeError(f"FD-70 WinUSB read timeout or USB error: {exc}") from exc
        line = "".join(chr(x) for x in response).strip()
        self._emit_traffic("RX", line)
        return line
