"""Adapt NewtUI's settings component and Newt's durable chat session."""

import fcntl
import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal


@dataclass(frozen=True)
class ChoiceSetting:
    key: str
    label: str
    value: str
    options: tuple[str, ...]


@dataclass(frozen=True)
class SettingRow:
    label: str
    value: str
    note: str
    selected: bool
    adjustable: bool


@dataclass(frozen=True)
class SettingsResult:
    kind: Literal["apply", "cancel", "open_backends"]
    changes: dict[str, str]
    model: str | None = None


class SettingsPanel:
    """Drive the native component, leaving drawing and saving to the host."""

    def __init__(
        self,
        settings: Iterable[ChoiceSetting],
        backend: str | None = None,
        models: tuple[str, ...] | None = None,
        current_model: str | None = None,
    ):
        import newtui

        self._keys = {
            "up": newtui.Key.UP,
            "down": newtui.Key.DOWN,
            "left": newtui.Key.LEFT,
            "right": newtui.Key.RIGHT,
            "enter": newtui.Key.ENTER,
            "escape": newtui.Key.ESC,
        }
        self._panel = newtui.settings_panel(
            settings=[
                newtui.Setting.choice(
                    setting.key,
                    setting.label,
                    setting.value,
                    [newtui.Choice(option, "") for option in setting.options],
                )
                for setting in settings
            ],
            backend=backend,
            models=list(models) if models is not None else None,
            current_model=current_model,
        )

    @property
    def rows(self) -> tuple[SettingRow, ...]:
        return tuple(
            SettingRow(row.label, row.value, row.note, row.selected, row.adjustable)
            for row in self._panel.view().rows
        )

    def handle(self, key: str) -> SettingsResult | None:
        native_key = self._keys.get(key)
        if native_key is None or not self._panel.handle(native_key).closed:
            return None
        intent = self._panel.intent()
        if intent is None:
            return SettingsResult("cancel", {})
        return SettingsResult(
            intent.kind,
            {change.key: change.value for change in intent.changes},
            intent.model,
        )


_AUTHORITY = "monitor-dashboard-chat"
_ROLES = {"You": "user", "Monty": "assistant"}
_SPEAKERS = {role: speaker for speaker, role in _ROLES.items()}
_TRANSCRIPT_LIMIT = 80
_CONTEXT_LIMIT = 4


class Transcript:
    """Restore one Newt harness session per dashboard profile.

    A None directory gives an in-memory conversation for replay or when
    transcript retention is disabled. Backend metadata stays in the transcript
    so switching between services does not send one service another's history.
    """

    def __init__(self, directory: Path | None):
        self._session = None
        self._closed = False
        self._messages: list[dict[str, str]] = []
        if directory is not None:
            self._session = self._open(directory)
            self._messages = json.loads(self._session.restored_messages())

    @staticmethod
    def _open(directory: Path):
        from newt_agent.harness import Session

        directory = directory.expanduser()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Serialize first launch, when there is no run for the harness to lock.
        with (directory / ".open.lock").open("a", encoding="ascii") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            heads = tuple(
                path for path in (directory / "heads").glob("*")
                if path.is_file() and not path.name.startswith(".")
            )
            if len(heads) > 1:
                raise ValueError(f"Multiple Newt chat sessions in {directory}")
            if heads:
                head = heads[0].read_text(encoding="ascii").strip()
                return Session.restore(str(directory), head, _AUTHORITY)
            return Session(json.dumps({"authority": _AUTHORITY}), str(directory))

    @property
    def messages(self) -> list[tuple[str, str]]:
        return [(_SPEAKERS[row["role"]], row["content"]) for row in self._messages]

    def context(self, backend: str) -> list[tuple[str, str]]:
        return [
            (_SPEAKERS[row["role"]], row["content"])
            for row in self._messages
            if row["backend"] == backend
        ][-_CONTEXT_LIMIT:]

    def append(self, speaker: str, text: str, *, backend: str = "default") -> None:
        entries = self._messages + [{"role": _ROLES[speaker], "content": text, "backend": backend}]
        self._replace(entries[-_TRANSCRIPT_LIMIT:])

    def clear(self) -> None:
        """Clear the displayed transcript and context for subsequent replies."""
        self._replace([])

    def _replace(self, entries: list[dict[str, str]]) -> None:
        if self._closed:
            raise RuntimeError("Chat transcript is closed")
        if self._session is not None:
            self._session.record_messages(json.dumps(entries, ensure_ascii=False))
        self._messages = entries

    def close(self) -> None:
        self._session = None
        self._closed = True
