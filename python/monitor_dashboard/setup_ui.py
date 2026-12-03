"""Interactive, review-before-save forms for adding monitoring sources."""

import asyncio
from datetime import datetime, timezone
from difflib import unified_diff
import json
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, Select, Static
import tomlkit

from .setup_tools import (
    SetupProposal, fetch_grafana_dashboard, grafana_proposal, prometheus_proposal,
    read_grafana_export,
)
from .sources import JsonEndpoint, Prometheus, SourceError


class _SetupModal(ModalScreen[SetupProposal | None]):
    DEFAULT_CSS = """
    _SetupModal {
        align: center middle;
        background: $background 75%;
    }
    .setup-shell {
        width: 76;
        height: 90%;
        max-width: 98%;
        padding: 0 1;
        border: round $accent;
        background: $surface;
    }
    .setup-shell.ascii {
        border: ascii $accent;
    }
    .setup-shell.ascii Input, .setup-shell.ascii Input:focus,
    .setup-shell.ascii SelectCurrent, .setup-shell.ascii SelectOverlay {
        border: ascii $accent;
    }
    .setup-shell.ascii .arrow {
        display: none;
    }
    .setup-shell.ascii VerticalScroll, .setup-shell.ascii SelectOverlay {
        scrollbar-size: 0 0;
    }
    .setup-body {
        height: 1fr;
    }
    .setup-title {
        height: auto;
        text-style: bold;
    }
    .setup-tip, .setup-status {
        height: auto;
        color: $text-muted;
    }
    .setup-actions {
        height: auto;
    }
    .setup-actions Button {
        margin-right: 1;
    }
    """
    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, *, document=None, ascii_only=False):
        super().__init__()
        self.document = document
        self.ascii_only = ascii_only

    @property
    def shell_class(self):
        return "setup-shell ascii" if self.ascii_only else "setup-shell"

    def readable(self, value):
        clean = "".join(char if char.isprintable() or char == "\n" else "?" for char in str(value))
        return clean.encode("ascii", errors="replace").decode() if self.ascii_only else clean

    def action_cancel(self):
        self.dismiss(None)


class ProposalScreen(_SetupModal):
    """Display samples, diagnostics and the exact prospective TOML changes."""

    def __init__(self, proposal, *, document=None, ascii_only=False):
        super().__init__(document=document, ascii_only=ascii_only)
        self.proposal = proposal
        self.error = None
        self.diff = ""
        if proposal.can_apply:
            current = self.document if self.document is not None else {"dashboard": {"screens": []}}
            try:
                proposed = proposal.apply(current)
                self.diff = "\n".join(unified_diff(
                    tomlkit.dumps(current).splitlines(), tomlkit.dumps(proposed).splitlines(),
                    fromfile="Current TOML", tofile="Proposed TOML", lineterm="",
                ))
            except ValueError as exc:
                self.error = str(exc)

    def compose(self):
        with Vertical(classes=self.shell_class):
            yield Static(self.readable(f"Review {self.proposal.title}"), markup=False, classes="setup-title")
            with VerticalScroll(classes="setup-body"):
                if self.proposal.preview:
                    yield Static("Live sample", markup=False, classes="setup-title")
                    for sample in self.proposal.preview:
                        try:
                            stamp = datetime.fromtimestamp(sample.timestamp, timezone.utc).strftime("%H:%M:%S UTC")
                        except (ValueError, OSError, OverflowError):
                            stamp = "unknown time"
                        labels = ", ".join(f"{key}={value}" for key, value in sample.labels.items())
                        text = f"{sample.title} = {sample.value:g} at {stamp}"
                        if labels:
                            text += f" ({labels})"
                        yield Static(self.readable(text), markup=False)
                if self.proposal.warnings:
                    yield Static("Needs attention", markup=False, classes="setup-title")
                    for warning in self.proposal.warnings:
                        yield Static(self.readable(f"- {warning}"), markup=False)
                if self.error:
                    yield Static(self.readable(self.error), markup=False, classes="setup-status")
                elif self.diff:
                    yield Static("TOML changes", markup=False, classes="setup-title")
                    yield Static(self.readable(self.diff), markup=False)
                elif self.proposal.can_apply:
                    yield Static("This addition is already in the active configuration.", markup=False)
                else:
                    yield Static("There are no verified additions to save.", markup=False)
            with Horizontal(classes="setup-actions"):
                yield Button("Cancel", id="setup-review-cancel")
                yield Button("Save", variant="primary", id="setup-save",
                             disabled=bool(self.error or not self.proposal.can_apply))

    @on(Button.Pressed, "#setup-review-cancel")
    def cancel_button(self):
        self.action_cancel()

    @on(Button.Pressed, "#setup-save")
    def save_button(self):
        if self.proposal.can_apply and not self.error:
            self.dismiss(self.proposal)


class SetupScreen(_SetupModal):
    """Discover a Prometheus host or import Grafana definitions using chosen endpoints."""

    def __init__(
        self, kind="prometheus", *, endpoint="", token_env="", host_header="",
        grafana_endpoint="", grafana_token_env="", document=None, ascii_only=False,
    ):
        super().__init__(document=document, ascii_only=ascii_only)
        if kind not in ("prometheus", "grafana"):
            raise ValueError("Choose Prometheus host setup or Grafana panel import.")
        self.kind = kind
        self.initial = {
            "endpoint": endpoint,
            "token-env": token_env,
            "host-header": host_header,
            "grafana-endpoint": grafana_endpoint,
            "grafana-token-env": grafana_token_env,
        }
        self.targets = ()

    def _field(self, name, label, *, placeholder=""):
        yield Label(label)
        yield Input(self.initial.get(name, ""), id=f"setup-{name}", placeholder=placeholder)

    def compose(self):
        host_setup = self.kind == "prometheus"
        with Vertical(classes=self.shell_class):
            yield Static("Add Prometheus host" if host_setup else "Import Grafana panels",
                         classes="setup-title", markup=False)
            with VerticalScroll(classes="setup-body"):
                yield from self._field("endpoint", "Prometheus URL", placeholder="https://prometheus.example")
                yield from self._field("token-env", "Prometheus token environment variable (optional)")
                yield from self._field("host-header", "Prometheus Host header (optional)")
                if host_setup:
                    yield Label("Discovered targets")
                    yield Select([], prompt="Run Discover to list targets", id="setup-target")
                    yield from self._field("instance", "Instance label", placeholder="computer:9100")
                    yield from self._field("job", "Job label (optional when instance is unique)")
                    yield from self._field("name", "Dashboard display name (optional)")
                else:
                    yield from self._field("export", "Grafana JSON export path")
                    yield Static("For a viewer API import, leave the export path blank.",
                                 classes="setup-tip", markup=False)
                    yield from self._field("grafana-endpoint", "Grafana URL")
                    yield from self._field("grafana-uid", "Grafana dashboard UID")
                    yield from self._field("grafana-token-env", "Grafana viewer token environment variable")
                    yield from self._field("grafana-namespace", "Grafana resource namespace (optional)")
                    yield from self._field("datasource", "Prometheus data source UID (optional)")
                    yield from self._field("variables", "Variable values as JSON (optional)",
                                           placeholder='{"host":"computer:9100"}')
            yield Static("", id="setup-status", classes="setup-status", markup=False)
            with Horizontal(classes="setup-actions"):
                yield Button("Cancel", id="setup-cancel")
                if host_setup:
                    yield Button("Discover", id="setup-discover")
                yield Button("Preview", variant="primary", id="setup-preview")

    def _value(self, field):
        return self.query_one(f"#setup-{field}", Input).value.strip()

    def _source(self):
        options = {
            key: self._value(key.replace("_", "-")) for key in ("token_env", "host_header")
        }
        return Prometheus(self._value("endpoint"), **options), options

    def _set_busy(self, busy, status):
        self.query_one("#setup-preview", Button).disabled = busy
        if self.kind == "prometheus":
            self.query_one("#setup-discover", Button).disabled = busy
        self.query_one("#setup-status", Static).update(self.readable(status))

    @on(Button.Pressed, "#setup-cancel")
    def cancel_button(self):
        self.action_cancel()

    @on(Button.Pressed, "#setup-discover")
    @work(group="setup", exclusive=True)
    async def discover(self):
        self._set_busy(True, "Checking scrape targets...")
        try:
            source, _ = self._source()
            self.targets = await asyncio.to_thread(source.targets)
        except (ValueError, OSError, SourceError) as exc:
            self._set_busy(False, str(exc))
            return
        options = [(self.readable(f"{target.job} / {target.instance} [{target.health}]"), index)
                   for index, target in enumerate(self.targets)]
        select = self.query_one("#setup-target", Select)
        select.set_options([(Text(label), index) for label, index in options])
        self._set_busy(False, f"Found {len(options)} active targets." if options
                       else "No active scrape targets. Check your exporter and scrape config.")
        if options:
            select.focus()

    @on(Select.Changed, "#setup-target")
    def target_selected(self, event: Select.Changed):
        if isinstance(event.value, int) and 0 <= event.value < len(self.targets):
            target = self.targets[event.value]
            self.query_one("#setup-instance", Input).value = target.instance
            self.query_one("#setup-job", Input).value = target.job

    def _host_preview(self, source, options):
        instance = self._value("instance")
        if not instance:
            raise ValueError("Select a discovered target or enter its instance label.")
        return asyncio.to_thread(
            self._preview_host, source, options, instance,
            self._value("job") or None, self._value("name") or None,
        )

    @staticmethod
    def _preview_host(source, options, instance, job, name):
        return prometheus_proposal(source.endpoint, source.targets(), instance,
                                   query=source.query, job=job, name=name, source_options=options)

    def _panel_preview(self, source, options):
        export = self._value("export")
        endpoint = self._value("grafana-endpoint")
        uid = self._value("grafana-uid")
        if not export and not (endpoint and uid):
            raise ValueError("Provide a Grafana export path or a Grafana viewer URL and dashboard UID.")
        raw_values = self._value("variables")
        try:
            variables = json.loads(raw_values) if raw_values else {}
        except ValueError as exc:
            raise ValueError("Variable values must be a JSON object of strings.") from exc
        if not isinstance(variables, dict) or any(not isinstance(v, str) for v in variables.values()):
            raise ValueError("Variable values must be a JSON object of strings.")
        grafana = JsonEndpoint(endpoint, token_env=self._value("grafana-token-env")) if not export else None
        return asyncio.to_thread(
            self._preview_panels, source, options, export, grafana, uid,
            self._value("grafana-namespace") or None, self._value("datasource") or None, variables,
        )

    @staticmethod
    def _preview_panels(source, options, export, grafana, uid, namespace, datasource, variables):
        body = (read_grafana_export(Path(export).expanduser()) if export else
                fetch_grafana_dashboard(grafana, uid, namespace=namespace))
        return grafana_proposal(body, endpoint=source.endpoint, query=source.query,
                                datasource=datasource, variables=variables, source_options=options)

    @on(Button.Pressed, "#setup-preview")
    @work(group="setup", exclusive=True)
    async def open_preview(self):
        self._set_busy(True, "Checking live samples...")
        try:
            source, options = self._source()
            create = self._host_preview if self.kind == "prometheus" else self._panel_preview
            proposal = await create(source, options)
        except (ValueError, OSError, SourceError) as exc:
            self._set_busy(False, str(exc))
            return
        self._set_busy(False, "")
        self.app.push_screen(
            ProposalScreen(proposal, document=self.document, ascii_only=self.ascii_only),
            self._reviewed,
        )

    def _reviewed(self, proposal):
        if proposal is not None:
            self.dismiss(proposal)
