"""Load the effective TOML profile and preserve edits to shared Rust settings."""

from dataclasses import dataclass
import fcntl
from importlib.resources import files
import math
import os
from pathlib import Path
import re
import stat
import tempfile

import tomlkit
from tomlkit.exceptions import ParseError

from .audio import validate_voice


SCREENS = {
    "local": "Local",
    "settings": "Settings",
    "metrics": "Metrics",
    "swarm": "Swarm",
    "github": "GitHub",
    "infra": "Infra",
}
PANELS = ("cpu", "memory", "disks", "network", "processes", "gpu")
TABLES = ("local", "metrics", "terminal", "voice", "prometheus", "nats", "github", "kubernetes", "grafana")
KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def package_profile(name):
    return files("monitor_dashboard").joinpath("profiles", f"{name}.toml").read_text(encoding="utf-8")


def user_config_path(home=None, env=None):
    home = Path.home() if home is None else home
    env = os.environ if env is None else env
    root = Path(env["XDG_CONFIG_HOME"]).expanduser() if env.get("XDG_CONFIG_HOME") else home / ".config"
    return root / "monitor-agent" / "config.toml"


@dataclass(frozen=True)
class Target:
    name: str
    kind: str
    display_name: str | None = None
    endpoint: str | None = None
    instance: str | None = None
    job: str | None = None
    instance_matcher: str | None = None
    host_header: str | None = None
    token_env: str | None = None
    ca_file: str | None = None
    node: str | None = None
    gpu: bool = False
    interval_secs: float = 2


@dataclass(frozen=True)
class Profile:
    document: tomlkit.TOMLDocument
    source: Path | None
    write_path: Path | None
    original_text: str | None
    screens: tuple[str, ...]
    titles: dict[str, str]
    start_screen: str
    targets: tuple[Target, ...]
    panels: tuple[str, ...]
    history_samples: int
    glyphs: str
    mouse: str

    @property
    def label(self):
        return str(self.source) if self.source else "Packaged replay" if self.write_path is None else "Packaged local profile"

    @property
    def dashboard(self):
        return self.document.get("dashboard", {})

    @property
    def local_target(self):
        return next(target for target in self.targets if target.kind == "local")


def load_profile(explicit=None, *, replay=False, env=None, cwd=None, home=None, system=None):
    env = os.environ if env is None else env
    cwd = Path.cwd() if cwd is None else cwd
    user_path = user_config_path(home, env)
    system = Path("/etc/monitor-agent/config.toml") if system is None else system
    if replay:
        if explicit:
            raise ValueError("--replay and --config cannot be combined")
        return parse_profile(package_profile("replay"), write_path=None)
    explicit = explicit or env.get("MONITOR_CONFIG")
    if explicit:
        source = Path(explicit).expanduser().absolute()
        return parse_profile(source.read_text(encoding="utf-8"), source=source, write_path=source)
    for candidate in (cwd / "monitor-agent.toml", user_path, system):
        if candidate.exists():
            return parse_profile(candidate.read_text(encoding="utf-8"), source=candidate, write_path=candidate)
    return parse_profile(package_profile("local"), write_path=user_path)


def choice(value, field, choices):
    if value not in choices:
        raise ValueError(f"{field} must be one of {', '.join(choices)}")
    return value


def number(value, field, lower, upper, *, integer=False):
    kind = int if integer else (int, float)
    if isinstance(value, bool) or not isinstance(value, kind) or not math.isfinite(value) or not lower <= value <= upper:
        raise ValueError(f"{field} must be {'an integer' if integer else 'a number'} between {lower} and {upper}")
    return value


def table(parent, name):
    value = parent.get(name, {})
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a TOML table")
    return value


def string_list(value, field):
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"{field} must be a list of strings")
    if len(set(value)) != len(value):
        raise ValueError(f"{field} entries must be unique")
    return value


def target_from_entry(entry):
    if not isinstance(entry, dict):
        raise ValueError("each target must be a TOML table")
    name = entry.get("name")
    if not isinstance(name, str) or not KEY.fullmatch(name):
        raise ValueError("target names must use letters, digits, '.', '_' or '-'")
    kind = choice(entry.get("kind", "local"), f"{name}.kind", ("local", "prometheus", "ssh"))
    if name in ("local", "summary") and not (name == "local" and kind == "local"):
        raise ValueError(f"{name} is reserved for a built-in Metrics view")
    fields = ("display_name", "endpoint", "instance", "job", "instance_matcher", "host_header", "token_env", "ca_file", "node")
    values = {field: entry.get(field) for field in fields}
    for field, value in values.items():
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{name}.{field} must be a nonempty string")
    if kind == "prometheus" and not values["endpoint"]:
        raise ValueError(f"{name}.endpoint is required for Prometheus")
    gpu = entry.get("gpu", False)
    if not isinstance(gpu, bool):
        raise ValueError(f"{name}.gpu must be true or false")
    interval = number(entry.get("interval_secs", 2 if kind == "local" else 15), f"{name}.interval_secs", 0.2, 3600)
    return Target(name, kind, **values, gpu=gpu, interval_secs=interval)


def parse_profile(text, *, source=None, write_path=None):
    try:
        parsed = tomlkit.parse(text)
        document = parsed.unwrap()
    except ParseError as error:
        raise ValueError(f"Invalid TOML in {source or 'dashboard profile'}: {error}") from error
    dashboard = table(document, "dashboard")
    for field in TABLES:
        table(dashboard, field)
    table(document, "chat")
    table(document, "nats")
    github = table(dashboard, "github")
    string_list(github.get("repos", []), "dashboard.github.repos")
    number(github.get("history_hours", 24), "dashboard.github.history_hours", 1, 168, integer=True)
    for parent in (table(document, "nats"), table(dashboard, "nats")):
        string_list(parent.get("servers", []), "nats.servers")
        string_list(parent.get("subjects", []), "nats.subjects")
    custom = dashboard.get("custom", [])
    if not isinstance(custom, list):
        raise ValueError("dashboard.custom must be an array of tables")
    titles = SCREENS.copy()
    for tab in custom:
        if not isinstance(tab, dict):
            raise ValueError("each custom tab must be a TOML table")
        key, title = tab.get("id"), tab.get("title")
        if not isinstance(key, str) or not KEY.fullmatch(key) or key in titles or not isinstance(title, str) or not title.strip():
            raise ValueError("custom tabs require a unique ID and title")
        if not isinstance(tab.get("panels", []), list):
            raise ValueError(f"{key}.panels must be an array of tables")
        for panel in tab.get("panels", []):
            if not isinstance(panel, dict) or any(
                not isinstance(panel.get(key), str) or not panel[key].strip()
                for key in ("title", "query", "endpoint")
            ):
                raise ValueError(f"{key} panel entries require a title, query and endpoint")
        titles[key] = title
    screens = string_list(dashboard.get("screens", ["local", "settings"]), "dashboard.screens")
    if not 1 <= len(screens) <= 9 or any(screen not in titles for screen in screens):
        raise ValueError("dashboard.screens must name one to nine known tabs")
    start = dashboard.get("start_screen", screens[0])
    choice(start, "dashboard.start_screen", screens)
    terminal = table(dashboard, "terminal")
    glyphs = choice(terminal.get("glyphs", "auto"), "dashboard.terminal.glyphs", ("auto", "ascii", "utf8"))
    mouse = choice(terminal.get("mouse", "auto"), "dashboard.terminal.mouse", ("auto", "off"))
    local = table(dashboard, "local")
    panels = string_list(local.get("panels", list(PANELS)), "dashboard.local.panels")
    if any(panel not in PANELS for panel in panels):
        raise ValueError("dashboard.local.panels contains an unknown panel")
    choice(local.get("process_filter", "all"), "dashboard.local.process_filter", ("all", "mine"))
    history = number(local.get("history_samples", 120), "dashboard.local.history_samples", 8, 2000, integer=True)
    metrics = table(dashboard, "metrics")
    number(metrics.get("graph_rows", 4), "dashboard.metrics.graph_rows", 3, 12, integer=True)
    number(metrics.get("disk_warning_pct", 80), "dashboard.metrics.disk_warning_pct", 0, 100)
    number(metrics.get("network_capacity_bytes_sec", 125_000_000),
           "dashboard.metrics.network_capacity_bytes_sec", 1, 10 ** 14)
    voice = table(dashboard, "voice")
    validate_voice(voice)
    entries = document.get("targets", [])
    if not isinstance(entries, list):
        raise ValueError("targets must be an array of tables")
    targets = tuple(map(target_from_entry, entries))
    if len({target.name for target in targets}) != len(targets):
        raise ValueError("target names must be unique")
    local_count = sum(target.kind == "local" for target in targets)
    if local_count > 1:
        raise ValueError("configure only one local target")
    if not local_count:
        targets = (Target("local", "local"), *targets)
    views = ("summary", "local", *(target.name for target in targets if target.kind != "local"))
    choice(metrics.get("start_view", "summary"), "dashboard.metrics.start_view", views)
    return Profile(parsed, source, write_path, text if source else None,
                   tuple(screens), titles, start, targets, tuple(panels), history, glyphs, mouse)


def edit_profile(profile, change):
    """Apply a draft edit to a document copy, preserving unrelated fields and comments."""
    document = tomlkit.parse(profile.document.as_string())
    change(document)
    return parse_profile(document.as_string(), source=profile.source, write_path=profile.write_path)


def save_profile(profile, document):
    """Validate then atomically replace the active file if it has not changed."""
    path = profile.write_path
    if path is None:
        raise ValueError("Choose a file with --config to save changes from replay")
    text = document.as_string()
    updated = parse_profile(text, source=path, write_path=path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.lock")
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = path.read_text(encoding="utf-8") if path.exists() else None
        if current != profile.original_text:
            raise ValueError(f"{path} changed on disk. Reload it before saving.")
        mode = stat.S_IMODE(path.stat().st_mode) if current is not None else 0o600
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as stream:
            temporary = Path(stream.name)
            try:
                os.fchmod(stream.fileno(), mode)
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
    return updated
