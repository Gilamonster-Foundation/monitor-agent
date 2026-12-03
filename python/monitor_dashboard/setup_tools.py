"""Read-only discovery and reviewed configuration proposals for dashboard setup."""

import json
import math
import os
import re
import socket
import socketserver
import stat
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Thread
from typing import Any, Protocol
from urllib.parse import quote, urlsplit

_MAX_JSON_BYTES = 2 * 1024 * 1024
_MAX_PANELS = 24
_PANEL_KINDS = {
    "timeseries": "graph", "graph": "graph",
    "gauge": "gauge", "bargauge": "gauge",
    "stat": "number", "singlestat": "number", "table": "table",
}
_VARIABLE = re.compile(r"\$\{([^}]+)\}|\$([a-zA-Z_][a-zA-Z_0-9]*)|\[\[([^\]]+)\]\]")
_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


class Discovery(Protocol):
    job: str
    instance: str
    health: str
    last_scrape: float | None
    error: str | None


class Measurement(Protocol):
    labels: Mapping[str, str]
    timestamp: float
    value: float


class PrometheusSetupSource(Protocol):
    endpoint: str

    def targets(self) -> Sequence[Discovery]: ...

    def query(self, expression: str) -> Sequence[Measurement]: ...


class GrafanaSetupSource(Protocol):
    def get(self, path: str) -> object: ...


@dataclass(frozen=True)
class PreviewSample:
    title: str
    value: float
    timestamp: float
    labels: dict[str, str]


@dataclass(frozen=True)
class SetupProposal:
    kind: str
    title: str
    targets: tuple[dict[str, Any], ...] = ()
    panels: tuple[dict[str, Any], ...] = ()
    warnings: tuple[str, ...] = ()
    preview: tuple[PreviewSample, ...] = ()
    custom_id: str | None = None

    @property
    def can_apply(self) -> bool:
        return bool(self.targets or self.panels)

    def apply(self, document: dict) -> dict:
        """Stage additions in a copy. Only Settings may validate and save the result."""
        if not self.can_apply:
            raise ValueError("This preview has no verified targets or supported panels to save.")
        updated = deepcopy(document)
        dashboard = updated.setdefault("dashboard", {})
        screens = dashboard.setdefault("screens", ["local", "settings"])
        if self.targets:
            targets = updated.setdefault("targets", [])
            for target in self.targets:
                _add_unique(targets, target, "name")
            if "metrics" not in screens:
                screens.append("metrics")
        if self.panels:
            custom = dashboard.setdefault("custom", [])
            _add_unique(custom, {
                "id": self.custom_id, "title": self.title, "panels": list(self.panels),
            }, "id")
            if self.custom_id not in screens:
                screens.append(self.custom_id)
        return updated


def _add_unique(rows: list[dict], new: dict, key: str) -> None:
    for existing in rows:
        if existing[key] == new[key]:
            if existing != new:
                raise ValueError(f"{new[key]!r} is already configured with different settings.")
            return
    rows.append(deepcopy(new))


def _source_fields(endpoint: str, options: Mapping[str, str] | None) -> dict[str, str]:
    try:
        url = urlsplit(endpoint)
        port = url.port
    except ValueError as exc:
        raise ValueError("Enter a valid HTTP or HTTPS endpoint.") from exc
    if (url.scheme not in {"http", "https"} or not url.hostname
            or url.username is not None or url.password is not None
            or url.query or url.fragment or port == 0 or any(char.isspace() for char in endpoint)):
        raise ValueError("Enter an HTTP or HTTPS endpoint without credentials, query or fragment.")
    fields = {"endpoint": endpoint.rstrip("/")}
    for key in ("token_env", "host_header", "ca_file"):
        if options and options.get(key):
            fields[key] = options[key]
    return fields


def _preview(title: str, samples: Sequence[Measurement]) -> tuple[PreviewSample, ...]:
    return tuple(
        PreviewSample(title, float(sample.value), float(sample.timestamp), dict(sample.labels))
        for sample in samples[:8]
        if math.isfinite(sample.value) and math.isfinite(sample.timestamp)
    )


def prometheus_proposal(
    endpoint: str,
    targets: Sequence[Discovery],
    instance: str,
    *,
    query: Callable[[str], Sequence[Measurement]],
    name: str | None = None,
    job: str | None = None,
    source_options: Mapping[str, str] | None = None,
) -> SetupProposal:
    """Verify an exact scrape target before offering an addition to Settings."""
    settings = _source_fields(endpoint, source_options)
    matches = [item for item in targets if item.instance == instance and (job is None or job == item.job)]
    if len(matches) != 1:
        raise ValueError("Choose one active scrape target by its job and instance labels.")
    target = matches[0]
    title = name.strip() if name is not None else instance
    if not title or not title.isprintable():
        raise ValueError("Enter a printable name for the proposed machine.")
    target_name = re.sub(r"[^a-zA-Z0-9_.-]+", "-", title).strip("_.-")
    if not target_name or target_name in ("local", "summary"):
        raise ValueError("Choose a distinct name using a letter or digit for the proposed machine.")
    description = f"{target.job}/{target.instance}"
    if target.health != "up":
        return SetupProposal("prometheus", title, warnings=(
            f"{description}: scrape health is {target.health}. Resolve it before saving.",
        ))
    matcher = f"job={json.dumps(target.job, ensure_ascii=False)},instance={json.dumps(instance, ensure_ascii=False)}"
    observed = _preview("up", query(f"up{{{matcher}}}"))
    if not observed or observed[0].value != 1:
        return SetupProposal("prometheus", title, preview=observed, warnings=(
            f"{description}: Prometheus has no successful up sample. Check the exporter and scrape labels.",
        ))
    row = {
        "name": target_name, "kind": "prometheus", **settings,
        "instance": instance, "job": target.job, "interval_secs": 15,
    }
    if target_name != title:
        row["display_name"] = title
    return SetupProposal("prometheus", title, targets=(row,), preview=observed)


def read_grafana_export(path: Path) -> Mapping[str, Any]:
    """Open a dashboard definition from a path selected by the operator."""
    with path.open("rb") as stream:
        data = stream.read(_MAX_JSON_BYTES + 1)
    if len(data) > _MAX_JSON_BYTES:
        raise ValueError("The Grafana dashboard definition exceeds 2 MiB.")
    body = json.loads(data)
    if not isinstance(body, dict):
        raise ValueError("Expected a Grafana JSON dashboard object.")
    return body


def fetch_grafana_dashboard(
    source: GrafanaSetupSource, uid: str, *, namespace: str | None = None,
) -> Mapping[str, Any]:
    """Fetch a dashboard definition with viewer credentials on the selected Grafana."""
    if not uid or len(uid) > 128 or not re.fullmatch(r"[a-zA-Z0-9_-]+", uid):
        raise ValueError("Enter a Grafana dashboard UID.")
    if namespace is None:
        path = f"/api/dashboards/uid/{quote(uid, safe='')}"
    else:
        if not namespace or not re.fullmatch(r"[a-zA-Z0-9_-]+", namespace):
            raise ValueError("Enter a Grafana namespace name.")
        path = f"/apis/dashboard.grafana.app/v1/namespaces/{quote(namespace, safe='')}/dashboards/{quote(uid, safe='')}"
    body = source.get(path)
    if not isinstance(body, Mapping):
        raise ValueError("Grafana did not return a dashboard object.")
    return body


def _map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _array(value: Any) -> list:
    return value if isinstance(value, list) else []


def _classic_panels(body: Mapping[str, Any], depth: int = 0):
    if depth >= 8:
        raise ValueError("The Grafana dashboard nests panels more than eight levels deep.")
    for raw in _array(body.get("panels")):
        panel = _map(raw)
        if panel.get("type") == "row":
            yield from _classic_panels(panel, depth + 1)
        else:
            yield panel


def _resource_panels(elements: Mapping[str, Any]):
    """Normalize Grafana v2 elements into the classic fields used by the importer."""
    for element in elements.values():
        panel = _map(_map(element).get("spec"))
        viz = _map(panel.get("vizConfig"))
        data = _map(_map(panel.get("data")).get("spec"))
        targets = []
        for raw in _array(data.get("queries")):
            series = _map(_map(raw).get("spec"))
            definition = _map(series.get("query"))
            targets.append({
                "expr": _map(definition.get("spec")).get("expr"),
                "hide": series.get("hidden"), "refId": series.get("refId"),
                "datasource": {
                    "type": definition.get("group"),
                    "uid": _map(definition.get("datasource")).get("name"),
                },
            })
        yield {
            "title": panel.get("title"), "type": viz.get("group"),
            "targets": targets, "transformations": data.get("transformations"),
            "fieldConfig": _map(viz.get("spec")).get("fieldConfig"),
        }


def _datasource(panel: Mapping[str, Any], target: Mapping[str, Any]) -> tuple[str, str]:
    source = target.get("datasource") or panel.get("datasource")
    if isinstance(source, str):
        return "", source
    entry = _map(source)
    return str(entry.get("type") or ""), str(entry.get("uid") or "")


def _visible_targets(panel: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [target for target in map(_map, _array(panel.get("targets"))) if not target.get("hide")]


def _possible_datasources(panels: Sequence[Mapping[str, Any]]) -> set[str]:
    candidates = set()
    for panel in panels:
        if str(panel.get("type")) not in _PANEL_KINDS or panel.get("transformations"):
            continue
        for target in _visible_targets(panel):
            kind, uid = _datasource(panel, target)
            if target.get("expr") and uid and kind in ("", "prometheus"):
                candidates.add(uid)
    return candidates


def _substitute(expression: str, supplied: Mapping[str, str]) -> tuple[str, tuple[str, ...]]:
    missing: set[str] = set()

    def replace(match: re.Match) -> str:
        name = next(group for group in match.groups() if group is not None)
        value = supplied.get(name)
        if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_.:/-]+", value):
            missing.add(name)
            return match.group()
        return value

    expanded = _VARIABLE.sub(replace, expression)
    return expanded, tuple(sorted(missing))


def grafana_proposal(
    dashboard: Mapping[str, Any],
    *,
    endpoint: str,
    query: Callable[[str], Sequence[Measurement]],
    datasource: str | None = None,
    variables: Mapping[str, str] | None = None,
    source_options: Mapping[str, str] | None = None,
) -> SetupProposal:
    """Translate PromQL panels and show a bounded instant sample from the selected source."""
    settings = _source_fields(endpoint, source_options)
    model = _map(dashboard.get("dashboard")) or _map(dashboard.get("spec")) or dashboard
    if not isinstance(model.get("panels"), list) and not isinstance(model.get("elements"), Mapping):
        raise ValueError("Expected a Grafana dashboard with panels or v2 elements.")
    title = model.get("title") or "Grafana dashboard"
    if not isinstance(title, str) or not title.isprintable():
        raise ValueError("Grafana dashboard title must be printable text.")
    custom_id = "grafana-" + (re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:36] or "dashboard")
    elements = model.get("elements")
    panels = list(_resource_panels(elements) if isinstance(elements, Mapping) else _classic_panels(model))
    candidates = _possible_datasources(panels)
    selected = datasource or (next(iter(candidates)) if len(candidates) == 1 else None)
    notes = []
    if len(candidates) > 1 and not selected:
        notes.append("Select one Prometheus data source before importing: " + ", ".join(sorted(candidates)))
    imported = []
    samples = []
    for panel in panels:
        if len(imported) >= _MAX_PANELS:
            notes.append(f"Import is limited to {_MAX_PANELS} panels per tab.")
            break
        name = str(panel.get("title") or "Untitled panel")
        kind = _PANEL_KINDS.get(str(panel.get("type")))
        if not kind:
            notes.append(f"{name}: unsupported panel type {panel.get('type') or 'unknown'}.")
            continue
        if panel.get("transformations"):
            notes.append(f"{name}: Grafana transformations need extra configuration.")
            continue
        defaults = _map(_map(panel.get("fieldConfig")).get("defaults"))
        unit = defaults.get("unit")
        visible = _visible_targets(panel)
        if not visible:
            notes.append(f"{name}: no visible queries.")
        for index, item in enumerate(visible, 1):
            if len(imported) >= _MAX_PANELS:
                notes.append(f"Import is limited to {_MAX_PANELS} panels per tab.")
                break
            label = f"{name} ({item.get('refId') or index})" if len(visible) > 1 else name
            type_name, uid = _datasource(panel, item)
            ambiguous_default = not uid and len(candidates) > 1
            if type_name not in ("", "prometheus") or (uid and uid != selected) or ambiguous_default:
                notes.append(f"{label}: data source {uid or type_name} needs an explicit mapping.")
                continue
            expression = item.get("expr")
            if not isinstance(expression, str) or not expression.strip():
                notes.append(f"{label}: no PromQL expression.")
                continue
            expression, missing = _substitute(expression, variables or {})
            if missing:
                notes.append(f"{label}: configure variables {', '.join(missing)}.")
                continue
            try:
                observed = _preview(label, query(expression))
            except (ValueError, OSError, RuntimeError) as exc:
                notes.append(f"{label}: preview query failed ({exc}).")
                continue
            row = {"title": label, "query": expression, **settings, "kind": kind}
            if isinstance(unit, str) and unit:
                row["unit"] = unit
            if not observed:
                notes.append(f"{label}: no current series; the panel will show unavailable.")
            else:
                samples.extend(observed)
            imported.append(row)
    if not panels:
        notes.append("The Grafana dashboard has no panels.")
    return SetupProposal(
        "grafana", title, panels=tuple(imported), warnings=tuple(dict.fromkeys(notes)),
        preview=tuple(samples), custom_id=custom_id,
    )


class SetupTools:
    """MCP tools restricted to sources and UI callbacks nominated by the operator."""

    def __init__(
        self,
        *,
        prometheus: PrometheusSetupSource | None,
        navigate: Callable[[str, str | None], Any],
        preview: Callable[[SetupProposal], Any],
        grafana: GrafanaSetupSource | None = None,
        source_options: Mapping[str, str] | None = None,
    ):
        self.prometheus = prometheus
        self.grafana = grafana
        self.source_options = source_options
        self.navigate = navigate
        self.preview = preview

    def call(self, tool: str, arguments: Mapping[str, Any]) -> dict:
        if tool == "navigate":
            self.navigate(arguments["tab"], arguments.get("target"))
            return {"tab": arguments["tab"], "target": arguments.get("target")}
        source = self.prometheus
        if source is None:
            raise ValueError("Select a Prometheus source in Settings before requesting discovery.")
        if tool == "list_prometheus_targets":
            return {"targets": [
                {
                    "job": item.job, "instance": item.instance,
                    "health": item.health, "last_scrape": item.last_scrape,
                }
                for item in source.targets()
            ]}
        if tool == "preview_prometheus_target":
            proposal = prometheus_proposal(
                source.endpoint, source.targets(), arguments["instance"],
                query=source.query, name=arguments.get("name"), job=arguments.get("job"),
                source_options=self.source_options,
            )
        elif tool == "preview_grafana_dashboard":
            body = arguments.get("dashboard")
            if body is None:
                if self.grafana is None or not arguments.get("uid"):
                    raise ValueError("Supply a Grafana export or select a Grafana source and dashboard UID.")
                body = fetch_grafana_dashboard(
                    self.grafana, arguments["uid"], namespace=arguments.get("namespace"),
                )
            if not isinstance(body, Mapping):
                raise ValueError("Expected a Grafana dashboard object.")
            proposal = grafana_proposal(
                body, endpoint=source.endpoint, query=source.query,
                datasource=arguments.get("datasource"), variables=arguments.get("variables"),
                source_options=self.source_options,
            )
        else:
            raise ValueError(f"Unknown tool {tool!r}.")
        self.preview(proposal)
        return {**asdict(proposal), "can_apply": proposal.can_apply}


def _tool(name: str, description: str, properties: dict, *required: str) -> dict:
    return {
        "name": name, "description": description,
        "inputSchema": {
            "type": "object", "properties": properties,
            "required": list(required), "additionalProperties": False,
        },
    }


_TEXT = {"type": "string", "minLength": 1}
_TOOLS = {
    definition["name"]: definition for definition in (
        _tool("navigate", "Open a dashboard tab or machine.",
              {"tab": _TEXT, "target": _TEXT}, "tab"),
        _tool("list_prometheus_targets", "Show scrape health on the selected Prometheus source.", {}),
        _tool("preview_prometheus_target", "Preview one scrape target for operator review.",
              {"instance": _TEXT, "job": _TEXT, "name": _TEXT}, "instance"),
        _tool("preview_grafana_dashboard", "Preview panels from a Grafana export or selected Grafana UID.",
              {"dashboard": {"type": "object"}, "uid": _TEXT, "namespace": _TEXT,
               "datasource": _TEXT, "variables": {"type": "object", "additionalProperties": _TEXT}}),
    )
}


def _arguments(params: Mapping[str, Any]) -> tuple[str, Mapping[str, Any]]:
    name = params.get("name")
    if not isinstance(name, str) or name not in _TOOLS:
        raise ValueError("Unknown setup tool.")
    schema = _TOOLS[name]["inputSchema"]
    arguments = params.get("arguments", {})
    if not isinstance(arguments, Mapping):
        raise ValueError("Tool arguments must be an object.")
    if arguments.keys() - schema["properties"].keys() or set(schema["required"]) - arguments.keys():
        raise ValueError("Tool arguments do not match its input schema.")
    for field, value in arguments.items():
        expected = schema["properties"][field]["type"]
        if expected == "string" and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{field} must be a non-empty string.")
        if expected == "object" and not isinstance(value, Mapping):
            raise ValueError(f"{field} must be an object.")
    return name, arguments


def _rpc_error(identifier: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": identifier, "error": {"code": code, "message": message}}


class SetupConnection:
    def __init__(self, tools: SetupTools):
        self.tools = tools
        self.version: str | None = None

    def dispatch(self, message: Any) -> dict | None:
        """Handle an MCP JSON-RPC message without taking ownership of the TUI."""
        if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                or not isinstance(message.get("method"), str)):
            return _rpc_error(None, -32600, "Invalid JSON-RPC request.")
        if "id" not in message:
            return None  # Notifications have no response.
        identifier = message["id"]
        if not isinstance(identifier, (str, int)) or isinstance(identifier, bool):
            return _rpc_error(None, -32600, "Request id must be a string or integer.")
        params = message.get("params", {})
        if not isinstance(params, Mapping):
            return _rpc_error(identifier, -32602, "Params must be an object.")
        method = message["method"]
        if method == "initialize":
            if self.version is not None:
                return _rpc_error(identifier, -32600, "This client is already initialized.")
            requested = params.get("protocolVersion")
            self.version = requested if requested in _VERSIONS else _VERSIONS[0]
            result = {
                "protocolVersion": self.version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "monitor-agent", "version": "0.0.1"},
            }
        elif method == "ping":
            result = {}
        elif self.version is None:
            return _rpc_error(identifier, -32002, "Initialize the MCP connection first.")
        elif method == "tools/list":
            result = {"tools": list(_TOOLS.values())}
        elif method == "tools/call":
            try:
                name, arguments = _arguments(params)
            except ValueError as exc:
                return _rpc_error(identifier, -32602, str(exc))
            try:
                output = self.tools.call(name, arguments)
            except (OSError, ValueError, RuntimeError) as exc:
                result = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
            else:
                result = {
                    "content": [{"type": "text", "text": json.dumps(output, ensure_ascii=False)}],
                }
                if self.version >= "2025-06-18":
                    result["structuredContent"] = output
        else:
            return _rpc_error(identifier, -32601, "Method not found.")
        return {"jsonrpc": "2.0", "id": identifier, "result": result}


def _write_message(stream, message: dict) -> None:
    stream.write((json.dumps(message, ensure_ascii=False) + "\n").encode())
    stream.flush()


def serve_stdio(tools: SetupTools, *, stdin=None, stdout=None) -> None:
    """Serve newline-delimited UTF-8 messages on stdio or an existing socket."""
    source = sys.stdin.buffer if stdin is None else stdin
    sink = sys.stdout.buffer if stdout is None else stdout
    connection = SetupConnection(tools)
    while line := source.readline(_MAX_JSON_BYTES + 1):
        if len(line) > _MAX_JSON_BYTES:
            _write_message(sink, _rpc_error(None, -32600, "Message exceeds 2 MiB."))
            break
        try:
            request = json.loads(line)
        except (ValueError, RecursionError):
            _write_message(sink, _rpc_error(None, -32700, "Invalid JSON."))
            continue
        response = connection.dispatch(request)
        if response is not None:
            _write_message(sink, response)


class _SocketServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


def _same_user_directory(path: Path) -> None:
    status = path.parent.stat()
    if status.st_uid != os.getuid() or status.st_mode & 0o077:
        raise PermissionError("Choose a private MCP socket directory owned by your user (mode 0700).")


@contextmanager
def setup_socket(path: Path, tools: SetupTools):
    """Expose opt-in dashboard tools on a same-user Unix socket for the stdio bridge."""
    path = Path(path).expanduser()
    _same_user_directory(path)

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(120)
            try:
                serve_stdio(tools, stdin=self.rfile, stdout=self.wfile)
            except OSError:
                pass  # Disconnected clients own their own requests.

    with _SocketServer(str(path), Handler) as server:
        identity = path.lstat()
        try:
            path.chmod(0o600)
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield
            finally:
                server.shutdown()
                thread.join()
        finally:
            try:
                current = path.lstat()
                if (identity.st_dev, identity.st_ino) == (current.st_dev, current.st_ino):
                    path.unlink()
            except FileNotFoundError:
                pass


def bridge_stdio(path: Path, *, stdin=None, stdout=None) -> None:
    """Connect an MCP stdio client to a running dashboard's selected socket."""
    path = Path(path).expanduser()
    _same_user_directory(path)
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("The dashboard MCP socket must be private and owned by your user.")
    source = sys.stdin.buffer if stdin is None else stdin
    sink = sys.stdout.buffer if stdout is None else stdout
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(120)
        connection.connect(str(path))
        with connection.makefile("rb") as responses:
            while line := source.readline(_MAX_JSON_BYTES + 1):
                if len(line) > _MAX_JSON_BYTES:
                    _write_message(sink, _rpc_error(None, -32600, "Message exceeds 2 MiB."))
                    break
                try:
                    message = json.loads(line)
                except (ValueError, RecursionError):
                    _write_message(sink, _rpc_error(None, -32700, "Invalid JSON."))
                    continue
                connection.sendall(line if line.endswith(b"\n") else line + b"\n")
                if (isinstance(message, dict) and message.get("jsonrpc") == "2.0"
                        and isinstance(message.get("method"), str) and "id" not in message):
                    continue
                reply = responses.readline(_MAX_JSON_BYTES + 1)
                if not reply or len(reply) > _MAX_JSON_BYTES:
                    raise ConnectionError("The dashboard closed the MCP connection or exceeded the response limit.")
                sink.write(reply)
                sink.flush()
