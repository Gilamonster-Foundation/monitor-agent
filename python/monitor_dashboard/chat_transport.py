"""Text chat through Newt's bounded, confined headless member entry point."""
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import time
import tomllib


_SYSTEM_PROMPT = (
    "You are Monty, the monitor dashboard's chat assistant. Answer the user's "
    "question as conversational text. Use just the messages provided. "
    "You have no tools or access to this computer's metrics. Keep responses concise.\n"
)
_NO_TOOL_AUTHORITY = {
    "fs_read": {"only": []},
    "fs_write": {"only": []},
    "exec": {"only": []},
    "net": {"only": []},
    "max_calls": {"at_most": 0},
    "valid_for_generation": "all",
}
# Credential variables still go to Newt for provider authentication. The
# dashboard owns the invocation's tool authority, continuity and trace paths.
_LAUNCH_OVERRIDES = (
    "NEWT_AMBIENT", "NEWT_BENCH_OCAP", "NEWT_DISABLE_OCAP", "NEWT_FULL_ACCESS",
    "NEWT_UNSAFE_HOST_EXEC", "NEWT_EXEC_PATHS", "NEWT_NET_HOSTS", "NEWT_READ_PATHS",
    "NEWT_WRITE_PATHS", "NEWT_VENV", "NEWT_SHELL_ENV_PASSTHROUGH", "NEWT_SHELL_ENGINE",
    "NEWT_TEAM", "NEWT_LOADOUT", "NEWT_PROFILE", "NEWT_BUNDLE", "NEWT_RESUME",
    "NEWT_CONVERSATION_ID", "NEWT_FLIGHT_RECORDER", "NEWT_DENIAL_JOURNAL",
    "NEWT_METRICS_PORT", "NEWT_DEBUG", "NEWT_TRACE", "NEWT_CHILD_TMPDIR",
    "NEWT_BUILD_SCRATCH_DIR", "NEWT_SCRATCH_DIR",
)


def _read_toml(path):
    try:
        with path.open("rb") as source:
            return tomllib.load(source)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return {}


def _backend_choices(config_path, config_dir):
    configured = _read_toml(config_path).get("backends", [])
    if not isinstance(configured, list):
        configured = []
    entries = {
        backend["name"]: backend
        for backend in configured
        if isinstance(backend, dict) and isinstance(backend.get("name"), str)
    }
    for path in sorted((config_dir / "backends").glob("*.toml")):
        backend = _read_toml(path)
        if isinstance(backend.get("name"), str):
            entries[backend["name"]] = backend
    return ("default", *sorted(
        name for name, entry in entries.items()
        if name and name != "default" and entry.get("endpoint") and entry.get("kind") != "embedded"
    ))


class NewtChat:
    def __init__(self, config):
        settings = config.get("chat", {})
        binary = settings.get("newt") or shutil.which("newt") or "newt"
        self.binary = str(Path(binary).expanduser().absolute()) if os.sep in binary else binary
        self.config_dir = Path(
            settings.get("config_dir") or os.environ.get("NEWT_CONFIG_DIR") or Path.home() / ".newt"
        ).expanduser().absolute()
        chosen_config = settings.get("config") or os.environ.get("NEWT_CONFIG")
        self.config_file = Path(chosen_config).expanduser().absolute() if chosen_config else self.config_dir / "config.toml"
        self.explicit_config = bool(chosen_config)
        self.timeout = float(settings.get("timeout_secs", 90))
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("chat.timeout_secs must be a positive finite number")
        self.choices = _backend_choices(self.config_file, self.config_dir)
        self.active = "default"
        self._history = {}
        self.history_provider = None
        self._pending = None
        self._turn = None
        self._work = None
        self._submitted = None
        self._started = None

    @property
    def busy(self):
        return self._turn is not None

    def run_setup(self):
        # The interactive wizard writes its user configuration in config_dir.
        # An explicit main config override belongs to chat turns only.
        env = os.environ.copy()
        env.pop("NEWT_CONFIG", None)
        command = [self.binary, "--config-dir", str(self.config_dir), "setup"]
        return subprocess.run(command, env=env, check=False).returncode

    def refresh_backends(self):
        if self.busy:
            return
        self.choices = _backend_choices(self.config_file, self.config_dir)
        if self.active not in self.choices:
            self.active = "default"

    def clear_history(self):
        self._history.clear()

    def select(self, name):
        if self.busy or name not in self.choices:
            return False
        self.active = name
        return True

    def submit(self, text):
        text = text.strip()
        if self.busy or self._pending or not text:
            return False
        try:
            self._start(text)
        except OSError:
            self._pending = ("Chat", "Could not start Newt. Check the chat.newt path and temporary directory.")
            self._clear()
        return True

    def _start(self, text):
        self._work = tempfile.TemporaryDirectory(prefix="monitor-newt-chat-", ignore_cleanup_errors=True)
        root = Path(self._work.name)
        workspace = root / "workspace"
        workspace.mkdir()
        (root / "system.txt").write_text(_SYSTEM_PROMPT, encoding="utf-8")
        (root / "authority.json").write_text(json.dumps(_NO_TOOL_AUTHORITY), encoding="utf-8")
        previous = (self.history_provider(self.active) if self.history_provider else self._history.get(self.active, [])[-4:])
        prompt = text
        if previous:
            context = "\n".join(f"{speaker}: {message}" for speaker, message in previous)
            prompt = f"Prior chat, for context:\n{context}\n\nCurrent user message:\n{text}"
        (root / "prompt.txt").write_text(prompt, encoding="utf-8")
        command = [self.binary, "--config-dir", str(self.config_dir)]
        if self.explicit_config:
            command += ["--config", str(self.config_file)]
        command += [
            "headless", "--cwd", str(workspace), "--instruction-file", str(root / "prompt.txt"),
            "--system-prompt-file", str(root / "system.txt"), "--events", str(root / "events.jsonl"),
            "--member-caveats", str(root / "authority.json"), "--member", "--member-tools=",
            "--confined", "--hermetic", "--ephemeral", "--no-agents-file",
            "--run-allowance", "1", "--output-allowance", "800", "--color", "never",
        ]
        env = os.environ.copy()
        for key in _LAUNCH_OVERRIDES:
            env.pop(key, None)
        if self.active != "default":
            env["NEWT_PROVIDER"] = self.active
        with (root / "stderr.log").open("wb") as err:
            self._turn = subprocess.Popen(
                command, cwd=workspace, env=env, start_new_session=True,
                # The member lane treats EOF on stdin as host cancellation.
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err,
            )
        self._submitted = text
        self._started = time.monotonic()

    def _clear(self):
        if self._turn is not None and self._turn.stdin is not None:
            self._turn.stdin.close()
        if self._work is not None:
            self._work.cleanup()
        self._work = self._turn = self._submitted = self._started = None

    def close(self):
        if self.busy and self._turn.poll() is None:
            try:
                os.killpg(self._turn.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                self._turn.wait(timeout=0.4)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self._turn.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                self._turn.wait()
        self._clear()

    def poll(self):
        if self._pending:
            pending, self._pending = self._pending, None
            return pending
        if not self.busy:
            return None
        code = self._turn.poll()
        if code is None:
            if time.monotonic() - self._started < self.timeout:
                return None
            self.close()
            return ("Chat", f"Newt timed out waiting for {self.active}.")
        try:
            record = None
            root = Path(self._work.name)
            trace = root / "events.jsonl"
            if trace.exists():
                with trace.open(encoding="utf-8") as events:
                    for line in events:
                        event = json.loads(line)
                        if isinstance(event, dict) and event.get("kind") == "member_end":
                            record = event
            reply = (record or {}).get("reply")
            if code or not isinstance(reply, str) or not reply.strip():
                raw = (record or {}).get("error")
                if not isinstance(raw, str) or not raw:
                    with (root / "stderr.log").open(encoding="utf-8", errors="replace") as err:
                        raw = err.read(16384)
                diagnostic = _diagnostic(raw)
                return ("Chat", f"{self.active}: {diagnostic}")
            reply = reply.strip()
            history = self._history.setdefault(self.active, [])
            history.extend((("You", self._submitted), ("Monty", reply)))
            del history[:-4]
            return ("Monty", reply)
        except (OSError, ValueError, TypeError):
            return ("Chat", f"{self.active}: Newt's reply could not be read.")
        finally:
            self._clear()


def _diagnostic(raw):
    # Provider errors can echo request details. Report the failure category only.
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", raw).lower()
    if any(term in text for term in ("401", "403", "unauthorized", "forbidden", "api key")):
        return "Authentication failed. Check Newt's credentials."
    if any(term in text for term in ("matches nothing", "no usable backend", "without endpoints", "has no model")):
        return "Backend or model missing from Newt's configuration."
    if any(term in text for term in ("error sending request", "connection", "timed out", "dns")):
        return "Could not reach the backend. Check its endpoint and service."
    if "429" in text:
        return "The backend rate-limited the request."
    if "unexpected argument" in text or "unrecognized" in text:
        return "This Newt build lacks the bounded chat entry point."
    if "404" in text:
        return "The backend could not find the configured model or API endpoint."
    return "Newt returned no reply. Check the selected backend with newt doctor."
