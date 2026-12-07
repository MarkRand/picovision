#!/usr/bin/env python3
"""USB serial terminal monitor / REPL for Raspberry Pi Pico & PicoVision.

Connects to the Pico's USB serial terminal and echoes all output directly to
your shell in real time. In an interactive TTY it also forwards keystrokes
(including Ctrl-C / Ctrl-D) to MicroPython; press Ctrl-] to quit, or pass
--readonly to only echo output and quit with Ctrl-C.
"""

from __future__ import annotations

import argparse
import datetime
import os
import select
import sys
import termios
import time
from typing import BinaryIO

from pico_serial import (
    DEFAULT_BAUDRATE,
    PicoNotFoundError,
    SerialConnection,
    SerialDisconnectedError,
    find_pico_port,
    list_candidate_ports,
)

EXIT_KEY = b"\x1d"  # Ctrl-]


class _TimestampStream:
    """Streams raw bytes to an output binary buffer, optionally prefixing lines with timestamps."""

    def __init__(self, out: BinaryIO, timestamps: bool = False) -> None:
        self.out = out
        self.timestamps = timestamps
        self._at_line_start = True

    def write(self, data: bytes) -> None:
        if not data:
            return
        if not self.timestamps:
            self.out.write(data)
            self.out.flush()
            return

        buf = bytearray()
        for byte in data:
            if self._at_line_start and byte not in (0x0A, 0x0D):
                ts = datetime.datetime.now().strftime("[%H:%M:%S.%f")[:-3] + "] "
                buf.extend(ts.encode("ascii"))
                self._at_line_start = False
            buf.append(byte)
            if byte == 0x0A:  # \n
                self._at_line_start = True
        self.out.write(bytes(buf))
        self.out.flush()


def _configure_raw_stdin(fd: int) -> list:
    """Put stdin into raw input mode while keeping terminal output formatting intact."""
    old_attrs = termios.tcgetattr(fd)
    new_attrs = termios.tcgetattr(fd)
    # Disable CR->NL translation and software flow control on input
    new_attrs[0] &= ~(
        termios.ICRNL
        | termios.IXON
        | termios.IXOFF
        | termios.BRKINT
        | termios.INPCK
        | termios.ISTRIP
    )
    # Disable local echo, canonical line buffering, and signal keys (Ctrl-C/Z)
    new_attrs[3] &= ~(termios.ECHO | termios.ICANON | termios.ISIG | termios.IEXTEN)
    new_attrs[6][termios.VMIN] = 1
    new_attrs[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSADRAIN, new_attrs)
    return old_attrs


def _print_ports() -> int:
    ports = list_candidate_ports()
    if not ports:
        print("No USB serial ports detected.")
        return 1
    for p in ports:
        tag = " [Pico]" if p.is_pico else ""
        vid_pid = (
            f" ({p.vid:04x}:{p.pid:04x})"
            if p.vid is not None and p.pid is not None
            else ""
        )
        print(f"{p.device}  - {p.description}{vid_pid}{tag}")
    return 0


def _session_loop(
    conn: SerialConnection,
    out_stream: _TimestampStream,
    interactive: bool,
    stdin_fd: int | None,
) -> bool:
    """Run one connected terminal session.

    Returns ``True`` if the user explicitly exited (Ctrl-] or Ctrl-C),
    or ``False`` if the serial device disconnected.
    """
    old_termios = None
    if interactive and stdin_fd is not None:
        old_termios = _configure_raw_stdin(stdin_fd)

    try:
        serial_fd = conn.fileno()
        while True:
            if serial_fd is not None:
                watch = [serial_fd]
                if interactive and stdin_fd is not None:
                    watch.append(stdin_fd)
                try:
                    readable, _, _ = select.select(watch, [], [], 0.1)
                except KeyboardInterrupt:
                    return True

                if serial_fd in readable:
                    data = conn.read_available(timeout=0.0)
                    if data:
                        out_stream.write(data)

                if interactive and stdin_fd is not None and stdin_fd in readable:
                    try:
                        key_bytes = os.read(stdin_fd, 256)
                    except OSError:
                        return True
                    if not key_bytes:
                        return True
                    if EXIT_KEY in key_bytes:
                        before = key_bytes.split(EXIT_KEY, 1)[0]
                        if before:
                            conn.write(before)
                        return True
                    conn.write(key_bytes)
            else:
                # Fallback when serial backend does not expose a selectable fd
                data = conn.read_available(timeout=0.05)
                if data:
                    out_stream.write(data)
    except SerialDisconnectedError:
        return False
    except KeyboardInterrupt:
        return True
    finally:
        if old_termios is not None and stdin_fd is not None:
            try:
                termios.tcsetattr(stdin_fd, termios.TCSADRAIN, old_termios)
            except OSError:
                pass


def run_terminal(
    port: str | None = None,
    baudrate: int = DEFAULT_BAUDRATE,
    readonly: bool = False,
    timestamps: bool = False,
    reset_on_connect: bool = False,
    reconnect: bool = True,
    out: BinaryIO | None = None,
) -> int:
    """Connect to the Pico USB serial terminal and echo output until the user exits."""
    out_buf = out if out is not None else sys.stdout.buffer
    stream = _TimestampStream(out_buf, timestamps=timestamps)
    interactive = (not readonly) and sys.stdin.isatty()
    stdin_fd = sys.stdin.fileno() if interactive else None

    first_attempt = True
    waiting_notice_shown = False

    while True:
        try:
            resolved_port = find_pico_port(port)
        except PicoNotFoundError as exc:
            if not reconnect or (
                first_attempt and port is None and "Multiple USB" in str(exc)
            ):
                print(str(exc), file=sys.stderr)
                return 1
            if not waiting_notice_shown:
                print(
                    "[waiting for Pico USB serial port... press Ctrl-C to exit]",
                    file=sys.stderr,
                )
                waiting_notice_shown = True
            try:
                time.sleep(0.5)
            except KeyboardInterrupt:
                print("\n[exited]", file=sys.stderr)
                return 0
            continue

        try:
            conn = SerialConnection(resolved_port, baudrate=baudrate)
        except SerialDisconnectedError as exc:
            if not reconnect:
                print(f"Error: {exc}", file=sys.stderr)
                return 1
            if not waiting_notice_shown:
                print(
                    f"[waiting for {resolved_port}... press Ctrl-C to exit]",
                    file=sys.stderr,
                )
                waiting_notice_shown = True
            try:
                time.sleep(0.5)
            except KeyboardInterrupt:
                print("\n[exited]", file=sys.stderr)
                return 0
            continue

        waiting_notice_shown = False
        exit_hint = "Ctrl-] to exit" if interactive else "Ctrl-C to exit"
        mode_label = "interactive" if interactive else "read-only"
        print(
            f"[connected to {resolved_port} @ {baudrate} ({mode_label}) — {exit_hint}]",
            file=sys.stderr,
        )

        with conn:
            if reset_on_connect and first_attempt:
                conn.write(b"\x04")
            first_attempt = False
            user_exited = _session_loop(conn, stream, interactive, stdin_fd)

        if user_exited:
            print("\n[disconnected]", file=sys.stderr)
            return 0

        if not reconnect:
            print("\n[Pico disconnected]", file=sys.stderr)
            return 1

        print(
            "\n[Pico disconnected — waiting to reconnect... press Ctrl-C to exit]",
            file=sys.stderr,
        )
        waiting_notice_shown = True
        try:
            time.sleep(0.5)
        except KeyboardInterrupt:
            print("\n[exited]", file=sys.stderr)
            return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pico_terminal.py",
        description="Connect to a Raspberry Pi Pico / PicoVision USB terminal and echo output.",
    )
    parser.add_argument(
        "-p",
        "--port",
        help="USB serial port (auto-detected if omitted, e.g. /dev/cu.usbmodem1101)",
    )
    parser.add_argument(
        "-b",
        "--baud",
        type=int,
        default=DEFAULT_BAUDRATE,
        help=f"Baud rate (default: {DEFAULT_BAUDRATE})",
    )
    parser.add_argument(
        "-r",
        "--readonly",
        action="store_true",
        help="Echo output only without forwarding keyboard input (Ctrl-C exits)",
    )
    parser.add_argument(
        "-t",
        "--timestamps",
        action="store_true",
        help="Prefix each output line with a local timestamp",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Send a soft reboot (Ctrl-D) right after connecting",
    )
    parser.add_argument(
        "--no-reconnect",
        action="store_true",
        help="Exit immediately if the Pico disconnects instead of auto-reconnecting",
    )
    parser.add_argument(
        "--list-ports",
        action="store_true",
        help="List detected USB serial ports and exit",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.list_ports:
        return _print_ports()

    return run_terminal(
        port=args.port,
        baudrate=args.baud,
        readonly=args.readonly,
        timestamps=args.timestamps,
        reset_on_connect=args.reset,
        reconnect=not args.no_reconnect,
    )


if __name__ == "__main__":
    raise SystemExit(main())
