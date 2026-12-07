"""End-to-end tests for pico_serial, pico_terminal, and pico_copy using a socketpair-backed MicroPython simulator."""

from __future__ import annotations

import io
import os
import select
import socket
import tempfile
import threading
import time
import traceback
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import pico_copy
import pico_serial
import pico_terminal


class _SocketSerialConnection:
    """Test SerialConnection backed by a real selectable UNIX socketpair fd."""

    def __init__(self, sock: socket.socket, port: str = "/dev/fake-pico") -> None:
        self.port = port
        self.baudrate = pico_serial.DEFAULT_BAUDRATE
        self._sock: socket.socket | None = sock
        self._sock.setblocking(False)

    def __enter__(self) -> "_SocketSerialConnection":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def fileno(self) -> int:
        if self._sock is None:
            raise pico_serial.SerialDisconnectedError("closed")
        return self._sock.fileno()

    def read_available(self, timeout: float = 0.05, max_bytes: int = 4096) -> bytes:
        fd = self.fileno()
        readable, _, _ = select.select([fd], [], [], max(0.0, timeout))
        if not readable:
            return b""
        try:
            data = self._sock.recv(max_bytes)  # type: ignore[union-attr]
        except BlockingIOError:
            return b""
        except OSError as exc:
            raise pico_serial.SerialDisconnectedError(str(exc)) from exc
        if data == b"":
            raise pico_serial.SerialDisconnectedError("EOF")
        return data

    def write(self, data: bytes) -> int:
        if self._sock is None:
            raise pico_serial.SerialDisconnectedError("closed")
        self._sock.setblocking(True)
        try:
            self._sock.sendall(data)
        except OSError as exc:
            raise pico_serial.SerialDisconnectedError(str(exc)) from exc
        finally:
            self._sock.setblocking(False)
        return len(data)

    def reset_input_buffer(self) -> None:
        while True:
            try:
                chunk = self.read_available(timeout=0.0)
            except pico_serial.SerialDisconnectedError:
                break
            if not chunk:
                break

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None


class FakePicoServer:
    """Minimal MicroPython REPL / Raw REPL simulator bound to a UNIX socketpair."""

    def __init__(self, root_dir: Path) -> None:
        self.root_dir = root_dir
        self.port_path = "/dev/cu.usbmodemFAKE1"
        self.soft_reboots = 0
        self.raw_repl_entries = 0
        self._stop = threading.Event()
        self._env = self._build_env()
        self._threads: list[threading.Thread] = []
        self._server_sockets: list[socket.socket] = []

    def _map_path(self, p: str) -> Path:
        rel = p.lstrip("/")
        target = (self.root_dir / rel).resolve()
        root_resolved = self.root_dir.resolve()
        if target != root_resolved and root_resolved not in target.parents:
            raise PermissionError(f"Escaped fake Pico root: {p}")
        return target

    def _build_env(self) -> dict:
        server = self

        class FakeOS:
            @staticmethod
            def mkdir(p: str) -> None:
                os.mkdir(server._map_path(p))

            @staticmethod
            def listdir(p: str = "/") -> list[str]:
                return os.listdir(server._map_path(p))

            @staticmethod
            def stat(p: str):
                return os.stat(server._map_path(p))

            @staticmethod
            def remove(p: str) -> None:
                os.remove(server._map_path(p))

            @staticmethod
            def rmdir(p: str) -> None:
                os.rmdir(server._map_path(p))

        real_open = open

        def fake_open(p: str, mode: str = "r", *args, **kwargs):
            return real_open(server._map_path(p), mode, *args, **kwargs)

        real_import = __import__

        def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "os":
                return FakeOS
            return real_import(name, globals, locals, fromlist, level)

        builtins_dict = dict(
            __builtins__ if isinstance(__builtins__, dict) else vars(__builtins__)
        )
        builtins_dict["open"] = fake_open
        builtins_dict["__import__"] = fake_import
        return {"__builtins__": builtins_dict}

    def open_client(self, port: str, baudrate: int = 115200) -> _SocketSerialConnection:
        server_sock, client_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server_sockets.append(server_sock)
        t = threading.Thread(
            target=self._serve_socket, args=(server_sock,), daemon=True
        )
        self._threads.append(t)
        t.start()
        return _SocketSerialConnection(client_sock, port=port)

    def stop(self) -> None:
        self._stop.set()
        for s in self._server_sockets:
            try:
                s.close()
            except OSError:
                pass
        for t in self._threads:
            t.join(timeout=2.0)

    def _serve_socket(self, sock: socket.socket) -> None:
        in_raw = False
        code_buf = bytearray()
        try:
            while not self._stop.is_set():
                try:
                    readable, _, _ = select.select([sock], [], [], 0.02)
                except (OSError, ValueError):
                    break
                if not readable:
                    continue
                try:
                    chunk = sock.recv(4096)
                except OSError:
                    break
                if not chunk:
                    break

                for byte in chunk:
                    if not in_raw:
                        if byte == 0x01:  # Ctrl-A -> enter raw REPL
                            in_raw = True
                            self.raw_repl_entries += 1
                            code_buf.clear()
                            sock.sendall(b"raw REPL; CTRL-B to exit\r\n>")
                        elif byte == 0x04:  # Ctrl-D -> soft reboot
                            self.soft_reboots += 1
                            sock.sendall(b"MPY: soft reboot\r\n>>> ")
                    else:
                        if byte == 0x02:  # Ctrl-B -> exit raw REPL
                            in_raw = False
                            code_buf.clear()
                            sock.sendall(b"\r\nMicroPython\r\n>>> ")
                        elif byte == 0x01:  # Ctrl-A again -> re-announce raw REPL
                            code_buf.clear()
                            sock.sendall(b"raw REPL; CTRL-B to exit\r\n>")
                        elif byte == 0x04:  # Ctrl-D -> execute buffered snippet
                            code = code_buf.decode("utf-8", errors="replace")
                            code_buf.clear()
                            stdout_capture = io.StringIO()
                            stderr_text = ""
                            try:
                                with redirect_stdout(stdout_capture):
                                    exec(code, self._env)
                            except Exception:
                                stderr_text = traceback.format_exc()
                            sock.sendall(
                                b"OK"
                                + stdout_capture.getvalue().encode("utf-8")
                                + b"\x04"
                                + stderr_text.encode("utf-8")
                                + b"\x04>"
                            )
                        else:
                            code_buf.append(byte)
        except OSError:
            pass
        finally:
            try:
                sock.close()
            except OSError:
                pass


class PlanTransfersTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_single_file_default_dest(self) -> None:
        f = self.base / "main.py"
        f.write_text("print('hi')\n")
        plan = pico_copy.plan_transfers([str(f)], dest="/")
        self.assertEqual(plan, [(f, "/main.py")])

    def test_single_file_rename_via_dest(self) -> None:
        f = self.base / "demo.py"
        f.write_text("print('demo')\n")
        plan = pico_copy.plan_transfers([str(f)], dest="/main.py")
        self.assertEqual(plan, [(f, "/main.py")])

    def test_single_directory_copies_contents_and_skips_ignored(self) -> None:
        proj = self.base / "scripts"
        (proj / "lib").mkdir(parents=True)
        (proj / "__pycache__").mkdir()
        (proj / ".git").mkdir()

        main_py = proj / "main.py"
        helper_py = proj / "lib" / "helper.py"
        main_py.write_text("import lib.helper\n")
        helper_py.write_text("X = 1\n")
        (proj / "__pycache__" / "main.cpython-314.pyc").write_bytes(b"\x00\x01")
        (proj / ".git" / "config").write_text("ignored")
        (proj / ".DS_Store").write_bytes(b"junk")
        (proj / ".env").write_text("SECRET=1")

        plan = pico_copy.plan_transfers([str(proj)], dest="/")
        self.assertEqual(
            plan,
            [
                (main_py, "/main.py"),
                (helper_py, "/lib/helper.py"),
            ],
        )

    def test_multiple_sources_preserve_subdir_name(self) -> None:
        main_py = self.base / "main.py"
        main_py.write_text("pass\n")
        lib_dir = self.base / "lib"
        lib_dir.mkdir()
        mod_py = lib_dir / "gfx.py"
        mod_py.write_text("pass\n")

        plan = pico_copy.plan_transfers([str(main_py), str(lib_dir)], dest="/")
        self.assertEqual(
            plan,
            [
                (main_py, "/main.py"),
                (mod_py, "/lib/gfx.py"),
            ],
        )


class EndToEndCopyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.pico_tmp = tempfile.TemporaryDirectory()
        self.local_tmp = tempfile.TemporaryDirectory()
        self.pico_root = Path(self.pico_tmp.name)
        self.local_root = Path(self.local_tmp.name)
        self.server = FakePicoServer(self.pico_root)

    def tearDown(self) -> None:
        self.server.stop()
        self.pico_tmp.cleanup()
        self.local_tmp.cleanup()

    def test_copy_text_and_binary_directory_list_remove_and_reset(self) -> None:
        proj = self.local_root / "my_app"
        (proj / "assets").mkdir(parents=True)
        script_text = "from picovision import PicoVision\nprint('hello picovision!')\n"
        (proj / "main.py").write_text(script_text, encoding="utf-8")
        # Binary payload containing all byte values including Ctrl-C (0x03) and Ctrl-D (0x04)
        binary_payload = bytes(range(256)) * 6
        (proj / "assets" / "sprite.bin").write_bytes(binary_payload)

        buf = io.StringIO()
        with (
            mock.patch.object(
                pico_copy, "SerialConnection", side_effect=self.server.open_client
            ),
            redirect_stdout(buf),
        ):
            rc = pico_copy.main(
                ["--port", self.server.port_path, str(proj), "--list", "--reset"]
            )
        self.assertEqual(rc, 0)

        self.assertEqual(
            (self.pico_root / "main.py").read_text(encoding="utf-8"), script_text
        )
        self.assertEqual(
            (self.pico_root / "assets" / "sprite.bin").read_bytes(), binary_payload
        )
        self.assertEqual(self.server.soft_reboots, 1)
        output = buf.getvalue()
        self.assertIn("/main.py", output)
        self.assertIn("/assets/sprite.bin", output)

        # Delete /assets recursively via --rm
        buf2 = io.StringIO()
        with (
            mock.patch.object(
                pico_copy, "SerialConnection", side_effect=self.server.open_client
            ),
            redirect_stdout(buf2),
        ):
            rc2 = pico_copy.main(
                ["--port", self.server.port_path, "--rm", "/assets", "--list"]
            )
        self.assertEqual(rc2, 0)
        self.assertFalse((self.pico_root / "assets").exists())
        self.assertTrue((self.pico_root / "main.py").exists())

    def test_exec_raw_error_propagates(self) -> None:
        with self.server.open_client(self.server.port_path) as conn:
            repl = pico_serial.MicroPythonRepl(conn)  # type: ignore[arg-type]
            repl.enter_raw_repl()
            with self.assertRaises(pico_serial.MicroPythonError) as ctx:
                repl.exec_raw("raise ValueError('boom')")
            self.assertIn("ValueError: boom", str(ctx.exception))
            repl.exit_raw_repl()


class TerminalEchoTests(unittest.TestCase):
    def test_readonly_echo_and_disconnect(self) -> None:
        pico_side, host_side = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)

        def producer() -> None:
            time.sleep(0.05)
            pico_side.sendall(b"PicoVision boot OK\r\n")
            time.sleep(0.05)
            pico_side.sendall(b"FPS: 60\r\n")
            time.sleep(0.05)
            pico_side.close()

        t = threading.Thread(target=producer, daemon=True)
        t.start()

        out_buf = io.BytesIO()
        try:
            with mock.patch.object(
                pico_terminal,
                "SerialConnection",
                return_value=_SocketSerialConnection(host_side, "/dev/cu.usbmodemFAKE"),
            ):
                rc = pico_terminal.run_terminal(
                    port="/dev/cu.usbmodemFAKE",
                    readonly=True,
                    timestamps=False,
                    reconnect=False,
                    out=out_buf,
                )
        finally:
            t.join(timeout=2.0)

        self.assertEqual(rc, 1)
        self.assertEqual(out_buf.getvalue(), b"PicoVision boot OK\r\nFPS: 60\r\n")

    def test_interactive_forwarding_and_ctrl_bracket_exit(self) -> None:
        pico_side, host_side = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        stdin_r, stdin_w = os.pipe()
        received_by_pico = bytearray()

        def echo_device() -> None:
            try:
                while True:
                    r, _, _ = select.select([pico_side], [], [], 0.2)
                    if not r:
                        continue
                    data = pico_side.recv(1024)
                    if not data:
                        break
                    received_by_pico.extend(data)
                    pico_side.sendall(b"ECHO:" + data)
            except OSError:
                pass
            finally:
                pico_side.close()

        def typer() -> None:
            time.sleep(0.05)
            os.write(stdin_w, b"print(42)\r")
            time.sleep(0.1)
            # Send Ctrl-] to exit terminal cleanly
            os.write(stdin_w, b"\x1d")

        t_dev = threading.Thread(target=echo_device, daemon=True)
        t_key = threading.Thread(target=typer, daemon=True)
        t_dev.start()
        t_key.start()

        out_buf = io.BytesIO()
        stream = pico_terminal._TimestampStream(out_buf, timestamps=False)
        conn = _SocketSerialConnection(host_side, "/dev/cu.usbmodemFAKE")
        try:
            with mock.patch.object(
                pico_terminal, "_configure_raw_stdin", return_value=None
            ):
                user_exited = pico_terminal._session_loop(
                    conn=conn,  # type: ignore[arg-type]
                    out_stream=stream,
                    interactive=True,
                    stdin_fd=stdin_r,
                )
        finally:
            conn.close()
            os.close(stdin_r)
            os.close(stdin_w)
            t_key.join(timeout=2.0)
            t_dev.join(timeout=2.0)

        self.assertTrue(user_exited)
        self.assertEqual(bytes(received_by_pico), b"print(42)\r")
        self.assertEqual(out_buf.getvalue(), b"ECHO:print(42)\r")

    def test_timestamp_stream_formatting(self) -> None:
        buf = io.BytesIO()
        ts = pico_terminal._TimestampStream(buf, timestamps=True)
        ts.write(b"hel")
        ts.write(b"lo\r\nworld\n")
        lines = buf.getvalue().decode("ascii").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("[") and lines[0].endswith("] hello"))
        self.assertTrue(lines[1].startswith("[") and lines[1].endswith("] world"))


if __name__ == "__main__":
    unittest.main()
