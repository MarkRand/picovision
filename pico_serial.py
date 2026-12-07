"""USB serial connection and MicroPython Raw REPL helpers for Raspberry Pi Pico / PicoVision.

Uses ``pyserial`` when installed and falls back to a pure-stdlib POSIX
``termios`` implementation on macOS/Linux so the tools work out of the box
with zero third-party dependencies.
"""

from __future__ import annotations

import base64
import errno
import fcntl
import glob
import os
import posixpath
import select
import struct
import sys
import termios
import time
from dataclasses import dataclass
from typing import Callable

try:
    import serial  # type: ignore[import-untyped]
    import serial.tools.list_ports  # type: ignore[import-untyped]

    HAS_PYSERIAL = True
except ImportError:
    serial = None  # type: ignore[assignment]
    HAS_PYSERIAL = False


DEFAULT_BAUDRATE = 115200

# Raspberry Pi (Pico / Pico W / Pico 2 / PicoVision), MCS/Pimoroni, Adafruit RP2040
PICO_VIDS = {0x2E8A, 0x16D0, 0x239A}
PICO_KEYWORDS = (
    "pico",
    "rp2040",
    "rp2350",
    "micropython",
    "pimoroni",
    "board in fs mode",
)
IGNORED_MACOS_PREFIXES = (
    "/dev/cu.Bluetooth",
    "/dev/cu.debug-console",
    "/dev/cu.wlan-debug",
)


class PicoError(Exception):
    """Base error for Pico serial operations."""


class PicoNotFoundError(PicoError):
    """Raised when no unambiguous Pico USB serial port can be detected."""


class SerialDisconnectedError(PicoError):
    """Raised when the USB serial device disconnects mid-session."""


class MicroPythonError(PicoError):
    """Raised when MicroPython reports an exception or protocol error."""


@dataclass(frozen=True)
class PortInfo:
    device: str
    description: str = ""
    vid: int | None = None
    pid: int | None = None
    is_pico: bool = False


def list_candidate_ports() -> list[PortInfo]:
    """Return candidate USB serial ports, with likely Pico devices sorted first."""
    ports: list[PortInfo] = []

    if HAS_PYSERIAL:
        for info in serial.tools.list_ports.comports():
            device = info.device
            if sys.platform == "darwin" and device.startswith(IGNORED_MACOS_PREFIXES):
                continue
            desc = info.description or ""
            manufacturer = getattr(info, "manufacturer", None) or ""
            product = getattr(info, "product", None) or ""
            combined = f"{desc} {manufacturer} {product}".lower()
            is_pico = info.vid in PICO_VIDS or any(
                kw in combined for kw in PICO_KEYWORDS
            )
            # Only include likely USB serial ports unless it's explicitly a Pico
            is_usb = (
                is_pico
                or info.vid is not None
                or "usbmodem" in device.lower()
                or "usbserial" in device.lower()
                or "ttyacm" in device.lower()
                or "ttyusb" in device.lower()
                or device.upper().startswith("COM")
            )
            if is_usb:
                label = product or desc or "USB Serial Device"
                ports.append(
                    PortInfo(
                        device=device,
                        description=label,
                        vid=info.vid,
                        pid=info.pid,
                        is_pico=is_pico,
                    )
                )
    else:
        patterns: list[str]
        if sys.platform == "darwin":
            patterns = ["/dev/cu.usbmodem*", "/dev/cu.usbserial*"]
        else:
            patterns = ["/dev/ttyACM*", "/dev/ttyUSB*"]

        seen: set[str] = set()
        for pattern in patterns:
            for dev in sorted(glob.glob(pattern)):
                if dev in seen:
                    continue
                seen.add(dev)
                is_pico = "usbmodem" in dev or "ttyACM" in dev
                ports.append(
                    PortInfo(
                        device=dev,
                        description="USB CDC Serial Device",
                        is_pico=is_pico,
                    )
                )

    ports.sort(key=lambda p: (not p.is_pico, p.device))
    return ports


def find_pico_port(port: str | None = None) -> str:
    """Resolve an explicit port or auto-detect a connected Pico USB serial port."""
    if port:
        return port

    candidates = list_candidate_ports()
    if not candidates:
        raise PicoNotFoundError(
            "No Pico USB serial port found.\n"
            "  - Check that your PicoVision is plugged in with a data-capable USB cable.\n"
            "  - Make sure MicroPython firmware is running (not BOOTSEL mass-storage mode).\n"
            "  - Or specify the port manually with --port <device>."
        )

    pico_matches = [p for p in candidates if p.is_pico]
    if len(pico_matches) == 1:
        return pico_matches[0].device

    if len(candidates) == 1:
        return candidates[0].device

    pool = pico_matches if pico_matches else candidates
    lines = ["Multiple USB serial ports found; please choose one with --port:"]
    for p in pool:
        vid_pid = (
            f" ({p.vid:04x}:{p.pid:04x})"
            if p.vid is not None and p.pid is not None
            else ""
        )
        lines.append(f"  {p.device}  - {p.description}{vid_pid}")
    raise PicoNotFoundError("\n".join(lines))


def _baudrate_constant(baudrate: int) -> int:
    const = getattr(termios, f"B{baudrate}", None)
    if const is None:
        raise ValueError(f"Unsupported POSIX baudrate: {baudrate}")
    return const


class _PosixSerial:
    """Minimal POSIX serial port wrapper using termios + select (no dependencies)."""

    def __init__(self, port: str, baudrate: int = DEFAULT_BAUDRATE) -> None:
        self.port = port
        self.baudrate = baudrate
        self._fd: int | None = None
        self.open()

    def open(self) -> None:
        try:
            fd = os.open(self.port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        except OSError as exc:
            raise SerialDisconnectedError(f"Cannot open {self.port}: {exc}") from exc

        try:
            attrs = termios.tcgetattr(fd)
            # Raw 8N1 serial settings
            attrs[0] = 0  # iflag: no input processing / no XON-XOFF
            attrs[1] = 0  # oflag: no output processing
            cflag_clear = (
                termios.CSIZE | termios.PARENB | termios.PARODD | termios.CSTOPB
            )
            if hasattr(termios, "CRTSCTS"):
                cflag_clear |= termios.CRTSCTS
            attrs[2] = (
                (attrs[2] & ~cflag_clear) | termios.CS8 | termios.CREAD | termios.CLOCAL
            )
            attrs[3] = 0  # lflag: non-canonical, no echo, no signals
            speed = _baudrate_constant(self.baudrate)
            attrs[4] = speed  # ispeed
            attrs[5] = speed  # ospeed
            attrs[6][termios.VMIN] = 0
            attrs[6][termios.VTIME] = 0
            termios.tcsetattr(fd, termios.TCSANOW, attrs)

            # Assert DTR & RTS — RP2040 TinyUSB CDC requires DTR before sending output
            if hasattr(termios, "TIOCMBIS"):
                bits = termios.TIOCM_DTR | termios.TIOCM_RTS
                try:
                    fcntl.ioctl(fd, termios.TIOCMBIS, struct.pack("I", bits))
                except OSError:
                    # PTYs (used in tests) do not support modem control lines
                    pass
        except Exception:
            os.close(fd)
            raise

        self._fd = fd

    @property
    def is_open(self) -> bool:
        return self._fd is not None

    def fileno(self) -> int:
        if self._fd is None:
            raise SerialDisconnectedError("Serial port is closed")
        return self._fd

    def read_available(self, timeout: float = 0.05, max_bytes: int = 4096) -> bytes:
        fd = self.fileno()
        try:
            readable, _, _ = select.select([fd], [], [], max(0.0, timeout))
        except (OSError, ValueError) as exc:
            raise SerialDisconnectedError(f"Serial read wait failed: {exc}") from exc

        if not readable:
            return b""

        try:
            data = os.read(fd, max_bytes)
        except BlockingIOError:
            return b""
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return b""
            raise SerialDisconnectedError(f"Device disconnected ({exc})") from exc

        if data == b"":
            raise SerialDisconnectedError("Device disconnected (EOF)")
        return data

    def write(self, data: bytes, timeout: float = 5.0) -> int:
        fd = self.fileno()
        view = memoryview(data)
        total = 0
        deadline = time.monotonic() + timeout

        while total < len(view):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SerialDisconnectedError("Timed out writing to serial port")
            try:
                _, writable, _ = select.select([], [fd], [], remaining)
            except (OSError, ValueError) as exc:
                raise SerialDisconnectedError(
                    f"Serial write wait failed: {exc}"
                ) from exc
            if not writable:
                continue
            try:
                written = os.write(fd, view[total:])
            except BlockingIOError:
                continue
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    continue
                raise SerialDisconnectedError(f"Serial write failed: {exc}") from exc
            if written == 0:
                raise SerialDisconnectedError("Serial write returned 0 bytes")
            total += written
        return total

    def reset_input_buffer(self) -> None:
        if self._fd is None:
            return
        try:
            termios.tcflush(self._fd, termios.TCIFLUSH)
        except OSError:
            pass
        # Drain anything already queued in OS buffers
        while True:
            try:
                chunk = self.read_available(timeout=0.0)
            except SerialDisconnectedError:
                break
            if not chunk:
                break

    def close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None


class SerialConnection:
    """Unified USB serial connection backed by pyserial or POSIX termios."""

    def __init__(self, port: str, baudrate: int = DEFAULT_BAUDRATE) -> None:
        self.port = port
        self.baudrate = baudrate
        self._pyserial = None
        self._posix: _PosixSerial | None = None

        if HAS_PYSERIAL:
            try:
                self._pyserial = serial.Serial(
                    port=port,
                    baudrate=baudrate,
                    timeout=0,
                    write_timeout=5.0,
                )
                # Ensure DTR/RTS are asserted for RP2040 TinyUSB CDC
                try:
                    self._pyserial.dtr = True
                    self._pyserial.rts = True
                except (OSError, ValueError):
                    pass
            except Exception as exc:
                raise SerialDisconnectedError(f"Cannot open {port}: {exc}") from exc
        else:
            self._posix = _PosixSerial(port=port, baudrate=baudrate)

    def __enter__(self) -> "SerialConnection":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def fileno(self) -> int | None:
        if self._pyserial is not None:
            try:
                return self._pyserial.fileno()
            except Exception:
                return None
        if self._posix is not None and self._posix.is_open:
            return self._posix.fileno()
        return None

    def read_available(self, timeout: float = 0.05, max_bytes: int = 4096) -> bytes:
        if self._pyserial is not None:
            try:
                waiting = self._pyserial.in_waiting
                if waiting > 0:
                    return self._pyserial.read(min(waiting, max_bytes))
                if timeout <= 0:
                    return b""
                self._pyserial.timeout = timeout
                first = self._pyserial.read(1)
                if not first:
                    return b""
                more = self._pyserial.in_waiting
                if more > 0:
                    return first + self._pyserial.read(min(more, max_bytes - 1))
                return first
            except Exception as exc:
                raise SerialDisconnectedError(f"Device disconnected: {exc}") from exc

        assert self._posix is not None
        return self._posix.read_available(timeout=timeout, max_bytes=max_bytes)

    def write(self, data: bytes) -> int:
        if self._pyserial is not None:
            try:
                written = self._pyserial.write(data)
                self._pyserial.flush()
                return int(written or 0)
            except Exception as exc:
                raise SerialDisconnectedError(f"Serial write failed: {exc}") from exc

        assert self._posix is not None
        return self._posix.write(data)

    def reset_input_buffer(self) -> None:
        if self._pyserial is not None:
            try:
                self._pyserial.reset_input_buffer()
            except Exception:
                pass
            return
        if self._posix is not None:
            self._posix.reset_input_buffer()

    def close(self) -> None:
        if self._pyserial is not None:
            try:
                self._pyserial.close()
            except Exception:
                pass
            self._pyserial = None
        if self._posix is not None:
            self._posix.close()
            self._posix = None


class MicroPythonRepl:
    """MicroPython Raw REPL client for executing commands and transferring files."""

    RAW_REPL_BANNER = b"raw REPL; CTRL-B to exit\r\n>"

    def __init__(self, conn: SerialConnection) -> None:
        self.conn = conn
        self._in_raw_repl = False
        self._rx_buf = bytearray()

    def _read_until(self, marker: bytes, timeout: float = 5.0) -> bytes:
        deadline = time.monotonic() + timeout
        while True:
            idx = self._rx_buf.find(marker)
            if idx != -1:
                end = idx + len(marker)
                result = bytes(self._rx_buf[:end])
                del self._rx_buf[:end]
                return result

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                preview = bytes(self._rx_buf[-120:])
                raise MicroPythonError(
                    f"Timed out waiting for {marker!r} from Pico "
                    f"(buffered tail: {preview!r})"
                )

            chunk = self.conn.read_available(timeout=min(0.05, remaining))
            if chunk:
                self._rx_buf.extend(chunk)

    def _read_exact(self, count: int, timeout: float = 5.0) -> bytes:
        deadline = time.monotonic() + timeout
        while len(self._rx_buf) < count:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MicroPythonError(
                    f"Timed out waiting for {count} bytes from Pico "
                    f"(got {len(self._rx_buf)} bytes: {bytes(self._rx_buf)!r})"
                )
            chunk = self.conn.read_available(timeout=min(0.05, remaining))
            if chunk:
                self._rx_buf.extend(chunk)
        result = bytes(self._rx_buf[:count])
        del self._rx_buf[:count]
        return result

    def _drain(self, duration: float = 0.08) -> None:
        self._rx_buf.clear()
        self.conn.reset_input_buffer()
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            chunk = self.conn.read_available(timeout=0.02)
            if not chunk:
                break

    def enter_raw_repl(self, retries: int = 3) -> None:
        """Interrupt any running script and enter MicroPython Raw REPL mode."""
        last_err: Exception | None = None
        for _ in range(retries):
            # Send Ctrl-C twice to interrupt running scripts (e.g. tight PicoVision loops)
            self.conn.write(b"\r\x03\x03")
            time.sleep(0.1)
            self._drain(0.1)

            # Ctrl-A enters Raw REPL
            self.conn.write(b"\r\x01")
            try:
                self._read_until(self.RAW_REPL_BANNER, timeout=2.0)
                self._in_raw_repl = True
                return
            except MicroPythonError as exc:
                last_err = exc
                time.sleep(0.1)

        raise MicroPythonError(
            f"Could not enter MicroPython Raw REPL: {last_err}\n"
            "Make sure no other program (like Thonny) is connected to the Pico."
        )

    def exit_raw_repl(self) -> None:
        """Return from Raw REPL to normal interactive REPL (Ctrl-B)."""
        if self._in_raw_repl:
            self.conn.write(b"\r\x02")
            self._in_raw_repl = False
            time.sleep(0.05)

    def soft_reset(self) -> None:
        """Exit Raw REPL if active and trigger a MicroPython soft reboot (Ctrl-D)."""
        if self._in_raw_repl:
            self.exit_raw_repl()
            time.sleep(0.05)
        self.conn.write(b"\x04")

    def exec_raw(self, command: str, timeout: float = 10.0) -> bytes:
        """Execute a Python snippet in Raw REPL and return stdout bytes."""
        if not self._in_raw_repl:
            raise MicroPythonError("Not in Raw REPL mode; call enter_raw_repl() first")

        payload = command.encode("utf-8")
        # Write in modest chunks to avoid overflowing the RP2040 USB CDC RX buffer
        step = 256
        for offset in range(0, len(payload), step):
            self.conn.write(payload[offset : offset + step])
            if offset + step < len(payload):
                time.sleep(0.005)

        # Ctrl-D executes the submitted code
        self.conn.write(b"\x04")

        ok = self._read_exact(2, timeout=timeout)
        if ok != b"OK":
            raise MicroPythonError(f"Expected b'OK' from Raw REPL, got {ok!r}")

        stdout_with_delim = self._read_until(b"\x04", timeout=timeout)
        stderr_with_delim = self._read_until(b"\x04", timeout=timeout)
        self._read_until(b">", timeout=timeout)

        stdout = stdout_with_delim[:-1]
        stderr = stderr_with_delim[:-1]
        if stderr:
            raise MicroPythonError(stderr.decode("utf-8", errors="replace").strip())
        return stdout

    @staticmethod
    def normalize_remote_path(path: str) -> str:
        norm = posixpath.normpath("/" + path.lstrip("/"))
        return norm

    def mkdir_p(self, remote_dir: str) -> None:
        """Recursively create directories on the Pico filesystem."""
        norm = self.normalize_remote_path(remote_dir)
        if norm == "/":
            return
        parts = [p for p in norm.split("/") if p]
        code_lines = ["import os"]
        current = ""
        for part in parts:
            current = f"{current}/{part}"
            code_lines.append(
                f"try:\n"
                f"    os.mkdir({current!r})\n"
                f"except OSError as _e:\n"
                f"    if _e.args[0] != 17:\n"
                f"        raise"
            )
        self.exec_raw("\n".join(code_lines))

    def put_bytes(
        self,
        data: bytes,
        remote_path: str,
        chunk_size: int = 512,
        progress_cb: Callable[[int, int], None] | None = None,
        verify: bool = True,
    ) -> int:
        """Write raw bytes (text or binary) to ``remote_path`` on the Pico."""
        remote = self.normalize_remote_path(remote_path)
        parent = posixpath.dirname(remote)
        if parent and parent != "/":
            self.mkdir_p(parent)

        self.exec_raw(
            "try:\n"
            "    import binascii as _b\n"
            "except ImportError:\n"
            "    import ubinascii as _b\n"
            f"_f = open({remote!r}, 'wb')"
        )

        total = len(data)
        written = 0
        try:
            for offset in range(0, total, chunk_size):
                chunk = data[offset : offset + chunk_size]
                encoded = base64.b64encode(chunk).decode("ascii")
                self.exec_raw(f"_f.write(_b.a2b_base64({encoded!r}))")
                written += len(chunk)
                if progress_cb is not None:
                    progress_cb(written, total)
            if total == 0 and progress_cb is not None:
                progress_cb(0, 0)
        finally:
            self.exec_raw("try:\n    _f.close()\nexcept Exception:\n    pass")

        if verify:
            out = self.exec_raw(f"import os\nprint(os.stat({remote!r})[6])")
            remote_size = int(out.decode("utf-8").strip())
            if remote_size != total:
                raise MicroPythonError(
                    f"Size mismatch for {remote}: expected {total} bytes, got {remote_size}"
                )

        return total

    def list_files(
        self, remote_dir: str = "/", recursive: bool = True
    ) -> list[tuple[str, int, bool]]:
        """Return ``(path, size, is_dir)`` entries on the Pico filesystem."""
        root = self.normalize_remote_path(remote_dir)
        script = (
            "import os\n"
            f"_rec = {bool(recursive)!r}\n"
            "def _walk(p):\n"
            "    try:\n"
            "        entries = sorted(os.listdir(p))\n"
            "    except OSError:\n"
            "        return\n"
            "    for name in entries:\n"
            "        full = ('/' + name) if p == '/' else (p + '/' + name)\n"
            "        st = os.stat(full)\n"
            "        is_dir = bool(st[0] & 0x4000)\n"
            "        size = 0 if is_dir else st[6]\n"
            "        print(('D' if is_dir else 'F') + '\\t' + str(size) + '\\t' + full)\n"
            "        if is_dir and _rec:\n"
            "            _walk(full)\n"
            f"_walk({root!r})\n"
        )
        out = self.exec_raw(script).decode("utf-8", errors="replace")
        results: list[tuple[str, int, bool]] = []
        for line in out.splitlines():
            if not line.strip():
                continue
            parts = line.split("\t", 2)
            if len(parts) != 3:
                continue
            kind, size_str, path = parts
            results.append((path, int(size_str), kind == "D"))
        return results

    def remove_path(self, remote_path: str) -> None:
        """Delete a file or recursively delete a directory on the Pico."""
        target = self.normalize_remote_path(remote_path)
        if target == "/":
            raise MicroPythonError("Refusing to delete root directory '/'")
        script = (
            "import os\n"
            "def _rm(p):\n"
            "    st = os.stat(p)\n"
            "    if st[0] & 0x4000:\n"
            "        for name in os.listdir(p):\n"
            "            _rm(p + '/' + name)\n"
            "        os.rmdir(p)\n"
            "    else:\n"
            "        os.remove(p)\n"
            f"_rm({target!r})\n"
        )
        self.exec_raw(script)
