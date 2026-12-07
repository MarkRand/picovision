#!/usr/bin/env python3
"""Copy local Python scripts and assets onto a Raspberry Pi Pico / PicoVision over USB.

Uses MicroPython's Raw REPL protocol directly over USB serial — no Thonny required.
"""

from __future__ import annotations

import argparse
import os
import posixpath
import sys
from pathlib import Path

from pico_serial import (
    DEFAULT_BAUDRATE,
    MicroPythonRepl,
    PicoError,
    SerialConnection,
    find_pico_port,
    list_candidate_ports,
)

IGNORED_DIRS = {
    "__pycache__",
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "node_modules",
}
IGNORED_FILES = {
    ".DS_Store",
    "Thumbs.db",
}
IGNORED_SUFFIXES = {
    ".pyc",
    ".pyo",
}


def _should_skip_name(name: str, is_dir: bool, include_hidden: bool) -> bool:
    if is_dir:
        if name in IGNORED_DIRS:
            return True
    else:
        if name in IGNORED_FILES:
            return True
        if any(name.endswith(sfx) for sfx in IGNORED_SUFFIXES):
            return True
    if not include_hidden and name.startswith("."):
        return True
    return False


def _walk_directory(root: Path, include_hidden: bool) -> list[Path]:
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if not _should_skip_name(d, is_dir=True, include_hidden=include_hidden)
        )
        for fname in sorted(filenames):
            if _should_skip_name(fname, is_dir=False, include_hidden=include_hidden):
                continue
            files.append(Path(dirpath) / fname)
    return files


def plan_transfers(
    sources: list[str],
    dest: str = "/",
    include_hidden: bool = False,
) -> list[tuple[Path, str]]:
    """Resolve local source files/directories into ``(local_path, remote_path)`` pairs."""
    if not sources:
        return []

    dest_raw = dest.strip() or "/"
    dest_is_dir_hint = dest_raw == "/" or dest_raw.endswith("/")
    dest_norm = MicroPythonRepl.normalize_remote_path(dest_raw)

    transfers: list[tuple[Path, str]] = []
    single_source = len(sources) == 1

    for raw_src in sources:
        src = Path(raw_src)
        if not src.exists():
            raise FileNotFoundError(f"Local path does not exist: {raw_src}")

        if src.is_file():
            if single_source and not dest_is_dir_hint:
                remote = dest_norm
            else:
                remote = MicroPythonRepl.normalize_remote_path(
                    posixpath.join(dest_norm, src.name)
                )
            transfers.append((src, remote))
        elif src.is_dir():
            has_trailing_slash = raw_src.endswith(("/", os.sep))
            if single_source or has_trailing_slash:
                base_remote = dest_norm
            else:
                base_remote = MicroPythonRepl.normalize_remote_path(
                    posixpath.join(dest_norm, src.name)
                )
            for local_file in _walk_directory(src, include_hidden=include_hidden):
                rel = local_file.relative_to(src).as_posix()
                remote = MicroPythonRepl.normalize_remote_path(
                    posixpath.join(base_remote, rel)
                )
                transfers.append((local_file, remote))
        else:
            raise ValueError(f"Unsupported path type: {raw_src}")

    return transfers


def _format_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.2f} MB"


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


def _print_remote_listing(repl: MicroPythonRepl, remote_dir: str = "/") -> None:
    entries = repl.list_files(remote_dir=remote_dir, recursive=True)
    if not entries:
        print(f"({remote_dir} is empty)")
        return
    print(f"Files on Pico ({remote_dir}):")
    for path, size, is_dir in entries:
        if is_dir:
            print(f"  {'<DIR>':>10}  {path}/")
        else:
            print(f"  {_format_size(size):>10}  {path}")


def copy_files(
    sources: list[str],
    dest: str = "/",
    port: str | None = None,
    baudrate: int = DEFAULT_BAUDRATE,
    include_hidden: bool = False,
    dry_run: bool = False,
    remove_paths: list[str] | None = None,
    list_after: bool = False,
    reset: bool = False,
    open_terminal: bool = False,
) -> int:
    """Copy planned files to the Pico and optionally list, reset, or open terminal."""
    transfers = plan_transfers(sources, dest=dest, include_hidden=include_hidden)

    if dry_run:
        if not transfers:
            print("Nothing to copy.")
        else:
            print("Dry run — files that would be copied:")
            for local_path, remote_path in transfers:
                size = local_path.stat().st_size
                print(f"  {local_path} -> {remote_path} ({_format_size(size)})")
        if remove_paths:
            print("Dry run — remote paths that would be deleted:")
            for rpath in remove_paths:
                print(f"  rm {MicroPythonRepl.normalize_remote_path(rpath)}")
        return 0

    resolved_port = find_pico_port(port)
    show_progress = sys.stdout.isatty()

    with SerialConnection(resolved_port, baudrate=baudrate) as conn:
        repl = MicroPythonRepl(conn)
        repl.enter_raw_repl()

        try:
            if remove_paths:
                for rpath in remove_paths:
                    norm = MicroPythonRepl.normalize_remote_path(rpath)
                    print(f"Removing {norm} ...")
                    repl.remove_path(norm)

            if transfers:
                total_bytes = 0
                for idx, (local_path, remote_path) in enumerate(transfers, start=1):
                    data = local_path.read_bytes()
                    size = len(data)
                    prefix = f"[{idx}/{len(transfers)}] {local_path} -> {remote_path}"

                    def _progress(written: int, total: int) -> None:
                        if not show_progress or total <= 1024:
                            return
                        pct = 100 if total == 0 else int((written / total) * 100)
                        print(f"\r{prefix} ({pct}%)", end="", flush=True)

                    repl.put_bytes(data, remote_path, progress_cb=_progress)
                    if show_progress and size > 1024:
                        print(f"\r{prefix} ({_format_size(size)})")
                    else:
                        print(f"{prefix} ({_format_size(size)})")
                    total_bytes += size

                print(
                    f"Copied {len(transfers)} file(s) ({_format_size(total_bytes)}) "
                    f"to {resolved_port}."
                )

            if list_after:
                _print_remote_listing(repl, "/")

            if reset:
                print("Soft-resetting Pico...")
                repl.soft_reset()
            else:
                repl.exit_raw_repl()
        except Exception:
            try:
                repl.exit_raw_repl()
            except Exception:
                pass
            raise

    if open_terminal:
        from pico_terminal import run_terminal

        return run_terminal(port=resolved_port, baudrate=baudrate)

    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pico_copy.py",
        description="Copy local scripts and folders onto a Raspberry Pi Pico / PicoVision over USB.",
        epilog=(
            "Examples:\n"
            "  python3 pico_copy.py main.py                    # copy to /main.py\n"
            "  python3 pico_copy.py demo.py --dest /main.py    # copy demo.py as /main.py\n"
            "  python3 pico_copy.py ./scripts --reset          # sync folder & reboot Pico\n"
            "  python3 pico_copy.py main.py -r -t              # copy, reboot, and open terminal\n"
            "  python3 pico_copy.py --list                     # list files on Pico"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "sources",
        nargs="*",
        help="Local file(s) or directory(ies) to copy onto the Pico",
    )
    parser.add_argument(
        "-d",
        "--dest",
        default="/",
        help="Destination file or directory on the Pico (default: /)",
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
        "--reset",
        action="store_true",
        help="Soft-reboot the Pico after copying so main.py starts immediately",
    )
    parser.add_argument(
        "-t",
        "--terminal",
        action="store_true",
        help="Open the USB terminal immediately after copying",
    )
    parser.add_argument(
        "-l",
        "--list",
        action="store_true",
        help="List all files currently stored on the Pico",
    )
    parser.add_argument(
        "--rm",
        action="append",
        metavar="REMOTE_PATH",
        help="Delete a file or directory from the Pico (repeatable)",
    )
    parser.add_argument(
        "--include-hidden",
        action="store_true",
        help="Include hidden dotfiles/folders when copying directories",
    )
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Show planned transfers without connecting to the Pico",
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

    if (
        not args.sources
        and not args.list
        and not args.rm
        and not args.reset
        and not args.terminal
    ):
        parser.print_help()
        return 1

    try:
        return copy_files(
            sources=args.sources,
            dest=args.dest,
            port=args.port,
            baudrate=args.baud,
            include_hidden=args.include_hidden,
            dry_run=args.dry_run,
            remove_paths=args.rm,
            list_after=args.list,
            reset=args.reset,
            open_terminal=args.terminal,
        )
    except (PicoError, FileNotFoundError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
