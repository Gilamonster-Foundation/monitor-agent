"""Use the packaged Newt transport from the earlier curses preview."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "python"))

from monitor_dashboard.chat_transport import NewtChat

__all__ = ["NewtChat"]
