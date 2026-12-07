# picovision

Lightweight, Thonny-free Python tools for working with a Raspberry Pi Pico / Pimoroni PicoVision over USB.

Works out of the box on macOS/Linux with **zero third-party dependencies** (uses Python's built-in `termios` serial support, or `pyserial` automatically if installed via `uv` / `pip`).

## 1. USB Serial Terminal (`pico_terminal.py`)

Connects to the Pico's USB serial port and echoes all output to your terminal in real time, with automatic reconnect if you unplug or reset the board.

```bash
# Auto-detect Pico and open interactive terminal (Ctrl-] to quit)
python3 pico_terminal.py

# Echo-only monitor (doesn't forward keyboard input; Ctrl-C to quit)
python3 pico_terminal.py --readonly

# Add timestamps to each line and soft-reboot on connect
python3 pico_terminal.py --timestamps --reset

# Specify port manually or list detected USB serial ports
python3 pico_terminal.py --list-ports
python3 pico_terminal.py --port /dev/cu.usbmodem1101
```

In interactive mode:
- `Ctrl-C` interrupts a running script on the Pico
- `Ctrl-D` soft-reboots MicroPython (`boot.py` / `main.py`)
- `Ctrl-]` exits `pico_terminal.py` cleanly

## 2. Copy Scripts to Pico (`pico_copy.py`)

Copies local Python scripts, assets (text or binary), or entire folders onto the Pico over MicroPython's Raw REPL protocol.

```bash
# Copy a script to /main.py
python3 pico_copy.py main.py

# Copy a script under a different name on the Pico
python3 pico_copy.py demo.py --dest /main.py

# Copy an entire folder's contents recursively onto / (skips .git, __pycache__, .DS_Store)
python3 pico_copy.py ./my_scripts

# Copy, soft-reboot the Pico, and immediately attach the terminal
python3 pico_copy.py main.py --reset --terminal

# List or remove files currently on the Pico
python3 pico_copy.py --list
python3 pico_copy.py --rm /old_script.py
```

## Optional: Install with `uv`

If you want `pico-terminal` and `pico-copy` as commands with `pyserial` USB VID/PID detection:

```bash
uv run pico-terminal
uv run pico-copy main.py -r -t
```

## Tests

```bash
python3 -m unittest discover -s tests -v
```
