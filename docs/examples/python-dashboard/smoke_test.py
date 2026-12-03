"""Exercise the preview at 80x24 with tmux, uv, and no Newt config."""

import os
from pathlib import Path
import subprocess
import tempfile
import time


DASHBOARD = Path(__file__).with_name("dashboard.py").resolve()


def main():
    with tempfile.TemporaryDirectory(prefix="monty-smoke-") as directory:
        socket = Path(directory) / "tmux.sock"
        environment = os.environ.copy()
        environment["NEWT_CONFIG_DIR"] = directory
        environment.pop("NEWT_CONFIG", None)

        def tmux(*args, check=True):
            result = subprocess.run(
                ["tmux", "-f", os.devnull, "-S", str(socket), *args],
                env=environment, capture_output=True, text=True, timeout=5,
            )
            if check and result.returncode:
                raise RuntimeError(result.stderr.strip())
            return result.stdout

        def screen_has(*labels):
            deadline = time.monotonic() + 20
            while True:
                screen = tmux("capture-pane", "-p", "-t", "preview:0.0")
                if all(label in screen for label in labels):
                    if not screen.isascii():
                        raise AssertionError(f"Unexpected non-ASCII output:\n{screen}")
                    return screen
                if time.monotonic() >= deadline:
                    raise AssertionError(f"Expected {labels!r} in terminal output:\n{screen}")
                time.sleep(0.05)

        def keys(*values):
            tmux("send-keys", "-t", "preview:0.0", *values)

        try:
            tmux(
                "new-session", "-d", "-s", "preview", "-x", "80", "-y", "24",
                "uv", "run", "--script", str(DASHBOARD), "--ascii", "--no-mouse",
            )
            screen_has("[6:Local]", "Live local metrics", "ASCII", "CPU", "Enter to chat")

            keys("2")
            summary = screen_has("[2:Metrics]", "[Summary]", "Local (", "LIVE", "REPLAY")
            first_source = next(
                line for line in summary.splitlines()
                if "LIVE" in line.split() or "REPLAY" in line.split()
            )
            if not first_source.lstrip().startswith("Local (") or "LIVE" not in first_source.split():
                raise AssertionError(f"Expected the live Local row first, got {first_source!r}")

            keys("Right")
            screen_has("[2:Metrics]", "[Local]", "Live local metrics")
            keys("Enter", "6")
            screen_has("[2:Metrics]", "Chat: > 6")
            keys("Escape")
            screen_has("[2:Metrics]", "Enter to chat")
        finally:
            tmux("kill-server", check=False)

    print("Dashboard startup, ASCII navigation, Local drill-down, and chat focus passed.")


if __name__ == "__main__":
    main()
