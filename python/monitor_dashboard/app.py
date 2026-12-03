"""Textual host for the live dashboard, replay and Newt chat."""

import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from importlib.resources import files
import locale
import os
from pathlib import Path
import time

from rich.text import Text
from textual import events, on
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.scrollbar import ScrollBarRender
from textual.widgets import Button, Input, RichLog, Static

from .audio import SPEAKERS, Voice, VoiceError
from .chat_transport import NewtChat
from .config import edit_profile, save_profile
from .model import Disk, GPU, Host, LocalCollector, Sample, Workload, replay_hosts
from .newt import ChoiceSetting, SettingsPanel, SettingsResult, Transcript


class PlainSettings:
    """Settings controls for installations without the optional native bindings."""

    def __init__(self, settings):
        self.settings = settings
        self.selected = 0
        self.changes = {}

    @property
    def rows(self):
        from .newt import SettingRow

        return [
            SettingRow(row.label, self.changes.get(row.key, row.value), "",
                       index == self.selected, len(row.options) > 1)
            for index, row in enumerate(self.settings)
        ]

    def handle(self, key):
        if key in ("up", "down"):
            step = -1 if key == "up" else 1
            self.selected = (self.selected + step) % len(self.settings)
        elif key in ("left", "right"):
            step = -1 if key == "left" else 1
            row = self.settings[self.selected]
            value = self.changes.get(row.key, row.value)
            self.changes[row.key] = row.options[(row.options.index(value) + step) % len(row.options)]
        elif key == "enter":
            return SettingsResult("apply", self.changes)
        elif key == "escape":
            return SettingsResult("cancel", {})
        return None


class DashboardScroll(VerticalScroll):
    def on_resize(self, event):
        self.app.call_after_refresh(self.app.render_body)


class AsciiScrollBar(ScrollBarRender):
    VERTICAL_BARS = ["#", " "]
    HORIZONTAL_BARS = ["#", " "]


class DashboardBody(Static):
    """Route row clicks without replacing the charts' individual colors."""

    auto_links = False

    def on_mouse_move(self, event):
        key = event.style.meta.get("monitor_host")
        if key is None:
            self.tooltip = None
            return
        host = next((host for host in self.app.metric_hosts if host.key == key), None)
        if host is not None:
            self.tooltip = self.app.clean(f"{host.title}  |  {host.status()}  |  {host.clock()}")


def set_field(document, key, value):
    *path, field = key.split(".")
    for part in path:
        document = document.setdefault(part, {})
    document[field] = value


def transcript_for(profile, config):
    settings = config.get("chat", {})
    if profile.dashboard.get("replay") or not settings.get("persist", True):
        return Transcript(None), None
    data_root = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    if settings.get("transcript_dir"):
        path = Path(settings["transcript_dir"]).expanduser()
    else:
        import hashlib

        identity = os.fspath(profile.write_path) if profile.write_path else profile.label
        key = hashlib.sha256(identity.encode()).hexdigest()[:16]
        path = data_root / "monitor-agent" / "chat" / key
    try:
        return Transcript(path), None
    except ImportError:
        return Transcript(None), "Install the newt extra to restore chat across launches."
    except (OSError, ValueError, RuntimeError) as error:
        return Transcript(None), f"Chat history unavailable: {error}"


def remote_sample(sample):
    return Sample(
        sample.metrics, sample.timestamp, sample.cores,
        tuple(Disk(disk.mount, disk.used_pct, disk.total_bytes, disk.free_bytes) for disk in sample.disks),
        tuple(GPU(gpu.label, gpu.util_pct, gpu.memory_used_bytes, gpu.memory_total_bytes, gpu.temperature_c)
              for gpu in sample.gpus),
        None if sample.pods is None else tuple(
            Workload(pod.name, pod.namespace, pod.cpu_requested_cores, pod.memory_requested_bytes, status=pod.phase)
            for pod in sample.pods
        ),
        sample.warnings,
    )


class Dashboard(App):
    AUTO_FOCUS = None
    CSS = """
    Screen { background: #10151b; color: #dbe4eb; }
    #stage { height: 10; background: #141d25; }
    .compact #stage { height: 6; }
    #monty { width: 16; height: 1fr; padding: 0 1; color: #74db9b; }
    #speech { width: 1fr; }
    #messages { height: 1fr; padding: 0 1; scrollbar-size: 1 1; }
    #chat-status { height: 1; padding: 0 1; color: #b2c1cb; }
    #prompt { height: 1; border: none; padding: 0 1; background: #1d2a35; }
    #tabs, #subtabs { height: 1; background: #19232c; }
    .tab { min-width: 0; width: auto; height: 1; border: none; padding: 0 1;
           background: transparent; color: #b7c6ce; }
    .tab:hover, .tab:focus { color: white; background: #283a48; }
    .selected { color: #74db9b; text-style: bold; background: #24353a; }
    #scroll { height: 1fr; scrollbar-size: 1 1; }
    #body { width: 1fr; height: auto; padding: 0 1; }
    #footer { height: 1; padding: 0 1; color: #b2c1cb; background: #18232d; }
    """

    SETTINGS = ("Voice", "Display", "Connections", "Machines")
    GITHUB = ("Dashboard", "Repos", "Notifs")

    def __init__(self, profile, *, force_ascii=False, force_no_mouse=False, summary=False):
        super().__init__()
        self.profile = profile
        self.force_ascii = force_ascii
        self.mouse_enabled = not force_no_mouse and profile.mouse != "off"
        self.utf8 = locale.getencoding().lower().replace("-", "") == "utf8"
        self.ascii = force_ascii or profile.glyphs == "ascii" or not self.utf8
        self.replay = bool(profile.dashboard.get("replay"))
        self.tab = "metrics" if summary else profile.start_screen
        self.metric = "summary" if summary else profile.dashboard.get("metrics", {}).get("start_view", "summary")
        self.settings_group = "Display"
        self.github_group = "Dashboard"
        self.settings = None
        self.draft = None
        self.help_active = False
        self.sort_by = "cpu"
        self.repo_index = 0
        self.repo_filter = ""
        self.repo_detail = False
        self.collector = LocalCollector()
        self.local_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="local-metrics")
        self.remote_slots = asyncio.Semaphore(5)
        self.hosts = {}
        self.target_specs = {}
        self.next_poll = {}
        self.running = {}
        self.results = {}
        self.services = {}
        self.budget = None
        self.nats_state = None
        self.nats_task = None
        self.custom_histories = {}
        self.setup_tools = None
        self.generation = 0
        self.saved_notices = []
        self.home_screen = None
        self.chat_log = None
        self.chat_lines = deque(maxlen=120)
        self.status_line = None
        self.monty_panel = None
        self.chat = NewtChat(profile.document)
        self.transcript, warning = transcript_for(profile, profile.document)
        self.chat.history_provider = self.transcript.context
        if warning:
            self.saved_notices.append(warning)
        if not self.chat.select(profile.document.get("chat", {}).get("backend", "default")):
            self.saved_notices.append("Selected Newt backend is unavailable. Using the default.")
        self.chat_speaker = None
        self.chat_volume = profile.dashboard.get("voice", {}).get("volume", 50)
        self.voice_override = None
        self.voice = self.create_voice()
        self.last_backend = self.chat.active
        self.replay_data = replay_hosts(profile.history_samples) if self.replay else ()
        self.monty_art = files("monitor_dashboard").joinpath("assets", "monty-ascii-10.txt").read_text().rstrip()
        self.rebuild_hosts()
        self.rebuild_sources()

    def compose(self) -> ComposeResult:
        with Horizontal(id="stage"):
            yield Static(id="monty", markup=False)
            with Vertical(id="speech"):
                yield RichLog(id="messages", min_width=1, wrap=True, max_lines=200)
                yield Static(id="chat-status", markup=False)
                yield Input(placeholder="Enter to chat", id="prompt", max_length=8000,
                            restrict=r"[ -~]*" if self.ascii else None)
        yield Horizontal(id="tabs")
        yield Horizontal(id="subtabs")
        with DashboardScroll(id="scroll", can_focus=False):
            yield DashboardBody(id="body", markup=False)
        yield Static(id="footer", markup=False)

    async def on_mount(self):
        self.home_screen = self.screen
        self.chat_log = self.query_one("#messages", RichLog)
        self.status_line = self.query_one("#chat-status", Static)
        self.monty_panel = self.query_one("#monty", Static)
        self.home_screen.set_class(self.size.height < 32, "compact")
        self.set_scrollbar_glyphs()
        self.write_chat("Monty", "Systems online. All eyes open.")
        for who, text in self.transcript.messages:
            self.write_chat(who, text)
        for notice in self.saved_notices:
            self.write_chat("Status", notice)
        await self.render_navigation()
        self.set_interval(0.2, self.tick)
        self.set_interval(1, self.render_body)
        self.tick()

    async def on_unmount(self):
        self.home_screen = None
        self.chat.close()
        self.transcript.close()
        await self.voice.close()
        self.local_pool.shutdown(wait=False, cancel_futures=True)

    def create_voice(self):
        settings = dict(self.profile.dashboard.get("voice", {}))
        settings["volume"] = self.chat_volume
        if self.voice_override is not None:
            settings["enabled"] = self.voice_override
        if self.replay:
            settings.update(enabled=False, push_to_talk=False)
        return Voice(settings)

    def on_resize(self, event):
        if self.home_screen is not None:
            self.home_screen.set_class(event.size.height < 32, "compact")
            self.call_after_refresh(self.render_body)

    def set_scrollbar_glyphs(self):
        renderer = AsciiScrollBar if self.ascii else ScrollBarRender
        for node in (self.chat_log, self.query_one("#scroll", VerticalScroll)):
            for scrollbar in (node.vertical_scrollbar, node.horizontal_scrollbar):
                scrollbar.renderer = renderer
                scrollbar.refresh()

    def rebuild_hosts(self):
        self.target_specs = {target.name: target for target in self.profile.targets}
        old_hosts = self.hosts
        self.hosts = {}
        for spec in self.profile.targets:
            title = spec.display_name or (self.collector.hostname if spec.kind == "local" else spec.name)
            existing = old_hosts.get(spec.name)
            if (existing is not None and existing.title == title and existing.max_history == self.profile.history_samples
                    and existing.source == spec.kind and existing.stale_after == spec.interval_secs * 3):
                self.hosts[spec.name] = existing
            else:
                self.hosts[spec.name] = Host(spec.name, title, spec.kind, self.profile.history_samples, spec.interval_secs * 3)

    def rebuild_sources(self):
        self.sources = {}
        self.services = {}
        self.next_poll = {}
        self.results.clear()
        self.custom_histories.clear()
        self.budget = None
        self.nats_state = None
        if self.nats_task:
            self.nats_task.cancel()
            self.nats_task = None
        self.generation += 1
        if self.replay:
            return
        from .sources import GitHub, JsonEndpoint, NatsMonitor, Prometheus

        for spec in self.profile.targets:
            if spec.kind == "prometheus":
                try:
                    self.sources[spec.name] = Prometheus(
                        spec.endpoint, timeout=4, token_env=spec.token_env, host_header=spec.host_header,
                        ca_file=spec.ca_file,
                    )
                except (OSError, ValueError) as error:
                    self.hosts[spec.name].fail(error)
            elif spec.kind != "local":
                self.hosts[spec.name].fail("This dashboard accepts Prometheus metrics for remote targets.")
        dashboard = self.profile.dashboard
        prom = dashboard.get("prometheus", {})
        self.enroll("prometheus", Prometheus, prom)
        self.enroll("grafana", JsonEndpoint, dashboard.get("grafana", {}))
        cluster = dashboard.get("kubernetes", {})
        self.enroll("cluster", Prometheus, cluster)
        nats = dashboard.get("nats", {})
        if nats.get("monitor_url"):
            self.enroll("nats", NatsMonitor, {**nats, "endpoint": nats["monitor_url"]})
        github = dashboard.get("github", {})
        if github.get("enabled") or github.get("endpoint"):
            self.enroll("github", GitHub, {"endpoint": "https://api.github.com", **github})
        for tab in dashboard.get("custom", []):
            for index, panel in enumerate(tab.get("panels", [])):
                self.enroll(f"panel:{tab['id']}:{index}", Prometheus, panel)
        if self.setup_tools:
            self.setup_tools.prometheus = self.prometheus_setup_source
            self.setup_tools.grafana = self.services.get("grafana")
            self.setup_tools.source_options = self.prometheus_setup_options

    @staticmethod
    def source_options(settings):
        return {key: settings[key] for key in ("token_env", "host_header", "ca_file") if settings.get(key)}

    def enroll(self, name, constructor, settings):
        if settings.get("endpoint"):
            try:
                self.services[name] = constructor(settings["endpoint"], **self.source_options(settings))
            except (OSError, ValueError) as error:
                self.results[name] = (None, None, str(error))

    @property
    def prometheus_setup_source(self):
        return self.services.get("prometheus") or next(iter(self.sources.values()), None)

    @property
    def prometheus_setup_options(self):
        client = self.prometheus_setup_source
        return self.source_options({
            "token_env": client.token_env,
            "host_header": client.headers.get("Host"),
            "ca_file": client.ca_file,
        }) if client else {}

    def start_nats(self):
        nats = self.profile.dashboard.get("nats", {})
        base = self.profile.document.get("nats", {})
        if not self.replay and not self.nats_task and (nats.get("servers") or base.get("servers")):
            self.nats_task = self.run_worker(self.listen_nats({**base, **nats}), exit_on_error=False)

    async def listen_nats(self, settings):
        from .sources import nats_events

        generation = self.generation
        try:
            async for event in nats_events(settings["servers"], settings.get("subjects", ()),
                                           token_env=settings.get("token_env"),
                                           credentials_file=settings.get("credentials_file"),
                                           ca_file=settings.get("ca_file")):
                if generation != self.generation:
                    return
                self.nats_state = event.state
                if event.error:
                    self.results["nats-stream"] = (None, None, event.error)
                else:
                    self.results["nats-stream"] = (event, event.timestamp, None)
                budget = event.payload.get("budget", event.payload)
                if isinstance(budget, dict) and ("spent_today_usd" in budget or "daily_limit_usd" in budget):
                    self.budget = budget
                self.render_body()
        except (OSError, RuntimeError, ValueError) as error:
            if generation == self.generation:
                self.nats_state = "down"
                self.results["nats-stream"] = (None, None, str(error))
                self.render_body()

    def poll_services(self):
        self.start_nats()
        prom = self.services.get("prometheus")
        if prom:
            self.poll("targets", 15, prom.targets, None)
        nats, cluster, github = (self.services.get(key) for key in ("nats", "cluster", "github"))
        if nats:
            self.poll("nats", 15, nats.sample, None)
        if cluster:
            self.poll("cluster", 30, cluster.kubernetes, None)
        if github:
            settings = self.profile.dashboard.get("github", {})
            self.poll("repositories", 60, github.repositories, None, tuple(settings.get("repos", ())))
            if settings.get("token_env") and settings.get("notifications", True):
                self.poll("notifications", 60, github.notifications, None)
            for repo in self.activity_names():
                self.poll(f"repo:{repo}", 60, self.repo_activity, None, github, repo, settings.get("history_hours", 24))
        for tab in self.profile.dashboard.get("custom", []):
            for index, panel in enumerate(tab.get("panels", [])):
                key = f"panel:{tab['id']}:{index}"
                client = self.services.get(key)
                if client:
                    self.poll(key, 15, client.query, None, panel["query"])

    def activity_names(self):
        settings = self.profile.dashboard.get("github", {})
        names = tuple(settings.get("repos", ()))[:8]
        repositories = self.result("repositories")
        if not names and repositories:
            names = tuple(repository.name for repository in repositories[:3])
        if self.tab == "github" and self.repo_detail:
            filtered = self.filtered_repos()
            if filtered:
                names = (*names, filtered[min(self.repo_index, len(filtered) - 1)].name)
        return tuple(dict.fromkeys(names))

    @staticmethod
    def repo_activity(client, repo, hours):
        from .service_views import RepoActivity

        return RepoActivity(client.commits(repo, hours=hours), client.workflows(repo, hours=hours))

    def tick(self):
        if self.status_line is None or not self.status_line.is_attached:
            return
        reply = self.chat.poll()
        if reply:
            who, text = reply
            self.write_chat(who, text)
            if who == "Monty":
                self.persist(who, text, self.last_backend)
                if self.voice.can_speak:
                    self.run_worker(self.speak_reply(text), group="voice", exclusive=True, exit_on_error=False)
        if not self.replay or self.tab == "local" or (self.tab == "metrics" and self.metric == "local"):
            spec = self.profile.local_target
            self.poll(f"host:{spec.name}", spec.interval_secs, self.collector.sample, spec.name, local=True)
        for key, service in self.sources.items():
            spec = self.target_specs[key]
            self.poll(f"host:{key}", spec.interval_secs, self.pull_host, key, service, spec)
        if not self.replay:
            self.poll_services()
        self.refresh_chat_status()

    def poll(self, key, interval, operation, host, *args, local=False):
        now = time.monotonic()
        if key in self.running or now < self.next_poll.get(key, 0):
            return
        generation = self.generation
        self.running[key] = generation
        self.run_worker(self.pull(key, generation, interval, operation, host, args, local),
                        group="monitor-samples", exit_on_error=False)

    async def pull(self, key, generation, interval, operation, host, args, local):
        try:
            if local:
                result = await asyncio.get_running_loop().run_in_executor(self.local_pool, operation, *args)
            else:
                async with self.remote_slots:
                    result = await asyncio.to_thread(operation, *args)
            if generation != self.generation:
                return
            if host:
                previous = self.hosts[host].sample
                if isinstance(result, Sample):
                    self.hosts[host].update(result)
                elif result.error:
                    self.hosts[host].fail(result.error)
                elif result.timestamp is None and previous is not None and previous.timestamp is not None:
                    self.hosts[host].fail("Prometheus returned no samples for the selected instance.")
                else:
                    self.hosts[host].update(remote_sample(result))
            else:
                self.results[key] = (result, time.time(), None)
                if key.startswith("panel:"):
                    history = self.custom_histories.setdefault(key, deque(maxlen=self.profile.history_samples))
                    history.append(result[0].value if result else None)
        except (OSError, ValueError, RuntimeError) as error:
            if generation == self.generation:
                if host:
                    self.hosts[host].fail(error)
                else:
                    previous = self.results.get(key, (None, None, None))
                    self.results[key] = (previous[0], previous[1], str(error))
        finally:
            if self.running.get(key) == generation:
                self.running.pop(key)
            if generation == self.generation:
                self.next_poll[key] = time.monotonic() + interval
                self.render_body()

    @staticmethod
    def pull_host(service, spec):
        return service.sample(spec.name, instance=spec.instance, job=spec.job,
                              instance_matcher=spec.instance_matcher, gpu=spec.gpu, node=spec.node)

    @property
    def metric_hosts(self):
        if self.replay:
            return self.replay_data
        current = self.hosts[self.profile.local_target.name]
        return (current, *(host for host in self.hosts.values() if host is not current))

    def subviews(self):
        if self.tab == "metrics":
            return [("summary", "Summary"), ("local", "Local"),
                    *((host.key, host.title) for host in self.metric_hosts if host.source != "local")]
        if self.tab == "settings":
            return [(label, label) for label in self.SETTINGS]
        if self.tab == "github":
            return [(label, label) for label in self.GITHUB]
        return []

    async def render_navigation(self):
        tabs = self.query_one("#tabs", Horizontal)
        await tabs.remove_children()
        await tabs.mount(*(Button(f"{index}:{self.clean(self.profile.titles[key])}", classes="tab selected" if key == self.tab else "tab",
                                  name=key) for index, key in enumerate(self.profile.screens, 1)))
        subtabs = self.query_one("#subtabs", Horizontal)
        await subtabs.remove_children()
        active = self.metric if self.tab == "metrics" else self.settings_group if self.tab == "settings" else self.github_group
        children = [Button(self.clean(title), classes="tab selected" if key == active else "tab", name=key)
                    for key, title in self.subviews()]
        subtabs.display = bool(children)
        if children:
            await subtabs.mount(*children)
        self.query_one("#scroll", VerticalScroll).scroll_home(animate=False)
        self.call_after_refresh(self.render_body)

    @on(Button.Pressed, ".tab")
    async def navigation_click(self, event):
        key = event.button.name
        parent = event.button.parent
        if parent is None:
            return
        if parent.id == "tabs":
            await self.open_tab(key)
        elif parent.id == "subtabs":
            await self.open_subtab(key)

    async def open_tab(self, key):
        if key not in self.profile.screens:
            return False
        self.tab = key
        self.help_active = False
        if self.tab == "settings":
            self.reset_settings()
        self.set_focus(None)
        await self.render_navigation()
        return True

    async def open_subtab(self, key):
        if key not in dict(self.subviews()):
            return False
        if self.tab == "metrics":
            self.metric = key
        elif self.tab == "settings":
            self.settings_group = key
            self.reset_settings()
        elif self.tab == "github":
            self.github_group = key
            self.repo_detail = False
        self.set_focus(None)
        await self.render_navigation()
        return True

    async def action_select_host(self, key):
        if "metrics" in self.profile.screens and key in ("local", *(host.key for host in self.metric_hosts)):
            self.metric = key
            await self.open_tab("metrics")

    def clean(self, value):
        text = "".join(char if char.isprintable() else " " for char in str(value))
        return text.encode("ascii", "replace").decode("ascii") if self.ascii else text

    def write_chat(self, who, message):
        self.chat_lines.append((who, message))
        self.render_chat_line(who, message)

    def render_chat_line(self, who, message):
        log = self.chat_log
        if log is None or not log.is_attached:
            return
        color = "cyan" if who == "You" else "yellow" if who in ("Chat", "Status") else "green"
        message = "\n".join(self.clean(line) for line in message.split("\n"))
        log.write(Text(f"{who}: {message}", style=color))

    def persist(self, who, text, backend):
        try:
            self.transcript.append(who, text, backend=backend)
        except (OSError, ValueError, RuntimeError) as error:
            self.write_chat("Status", f"Session could not be saved: {error}")

    def refresh_chat_status(self):
        from .views import portrait_view

        hint = "S Setup inference" if len(self.chat.choices) == 1 else "b Backend"
        activity = f"Waiting for {self.chat.active}  |  " if self.chat.busy else ""
        self.status_line.update(self.clean(f"{activity}Newt {self.chat.active}  |  {hint}"))
        if self.voice.listening:
            voice_state = "listen"
        elif self.voice.speaking:
            voice_state = "talk"
        else:
            voice_state = "think" if self.chat.busy else "chat" if isinstance(self.focused, Input) else "idle"
        metrics = self.profile.dashboard.get("metrics", {})
        warning = max(((host.value("disk.used_pct") or 0, host.title) for host in self.metric_hosts),
                      default=(0, ""))
        attention = warning[1] if warning[0] >= metrics.get("disk_warning_pct", 80) else ""
        self.monty_panel.update(portrait_view(
            voice_state, art=self.monty_art, attention=attention,
            ascii_only=self.ascii, height=6 if self.home_screen.has_class("compact") else 10,
        ))

    @on(Input.Submitted, "#prompt")
    def submit_chat(self, event):
        text = event.value.strip()
        if not text:
            return
        command, _, rest = text.partition(" ")
        if command == "/backend":
            selection = rest.strip()
            if not selection:
                self.write_chat("Status", "Backends: " + ", ".join(self.chat.choices))
            elif self.chat.select(selection):
                self.write_chat("Status", f"Newt backend: {self.chat.active}")
            else:
                self.write_chat("Status", "Backend is unavailable or a reply is still in progress.")
        elif command == "/clear":
            try:
                self.transcript.clear()
                self.chat_lines.clear()
                self.chat_log.clear()
                self.chat.clear_history()
            except (OSError, RuntimeError, ValueError) as error:
                self.write_chat("Status", f"Session could not be cleared: {error}")
        elif command == "/host":
            self.open_setup("prometheus")
        elif command == "/grafana":
            self.open_setup("grafana")
        elif command == "/repo":
            self.repo_filter = rest.strip()
            self.repo_index = 0
            self.repo_detail = False
            self.set_focus(None)
            self.render_body()
        elif not self.chat.submit(text):
            return
        else:
            self.last_backend = self.chat.active
            self.write_chat("You", text)
            self.persist("You", text, self.last_backend)
        event.input.value = ""
        self.refresh_chat_status()

    def setup_inference(self):
        if self.chat.busy:
            self.write_chat("Status", "Wait for the current reply before setup.")
            return
        try:
            with self.suspend():
                result = self.chat.run_setup()
        except (OSError, RuntimeError) as error:
            self.write_chat("Status", f"Newt setup could not start: {error}")
        except KeyboardInterrupt:
            self.write_chat("Status", "Newt setup closed.")
        else:
            self.write_chat("Status", "Newt setup finished." if result == 0 else f"Newt setup exited ({result}).")
        self.chat.refresh_backends()
        self.reset_settings()
        self.refresh_chat_status()
        self.render_body()

    async def speak_reply(self, message):
        try:
            await self.voice.speak(message)
        except VoiceError as error:
            self.write_chat("Status", f"Audio playback unavailable: {error}")

    async def listen(self):
        try:
            message = await self.voice.listen()
        except VoiceError as error:
            self.write_chat("Status", f"Voice input unavailable: {error}")
            return
        prompt = self.query_one("#prompt", Input)
        prompt.value = self.clean(message)
        prompt.focus()

    async def change_volume(self, step):
        self.chat_volume = min(100, max(0, self.chat_volume + step))
        await self.voice.close()
        self.voice = self.create_voice()
        self.render_body()

    async def toggle_voice(self):
        if self.replay:
            self.write_chat("Status", "Replay audio is muted.")
            return
        self.voice_override = not self.voice.enabled
        await self.voice.close()
        self.voice = self.create_voice()
        self.write_chat("Status", "Voice enabled." if self.voice_override else "Voice muted.")

    def settings_choices(self):
        dashboard = self.profile.dashboard
        local, display, voice = (dashboard.get(section, {}) for section in ("local", "terminal", "voice"))
        if self.settings_group == "Display":
            return [
                ChoiceSetting("dashboard.terminal.glyphs", "Terminal glyphs", display.get("glyphs", "auto"), ("auto", "ascii", "utf8")),
                ChoiceSetting("dashboard.terminal.mouse", "Mouse reporting", display.get("mouse", "auto"), ("auto", "off")),
                ChoiceSetting("dashboard.start_screen", "Startup screen", self.profile.start_screen, self.profile.screens),
                ChoiceSetting("dashboard.local.process_filter", "Process filter", local.get("process_filter", "all"), ("all", "mine")),
            ]
        if self.settings_group == "Voice":
            return [
                ChoiceSetting("dashboard.voice.enabled", "Speak chat replies", str(voice.get("enabled", False)).lower(), ("false", "true")),
                ChoiceSetting("dashboard.voice.speaker", "Speech engine", voice.get("speaker", "auto"), tuple(SPEAKERS)),
                ChoiceSetting("dashboard.voice.volume", "Volume", str(voice.get("volume", 50)),
                              tuple(str(value) for value in sorted({*range(0, 101, 5), voice.get("volume", 50)}))),
            ]
        if self.settings_group == "Connections":
            return [ChoiceSetting("chat.backend", "Newt inference backend", self.chat.active, self.chat.choices)]
        return [ChoiceSetting("dashboard.metrics.start_view", "Metrics startup view",
                              dashboard.get("metrics", {}).get("start_view", "summary"), tuple(dict(self.subviews_for_metrics())))]

    def subviews_for_metrics(self):
        return [("summary", "Summary"), ("local", "Local"),
                *((host.key, host.title) for host in self.metric_hosts if host.source != "local")]

    def reset_settings(self):
        choices = self.settings_choices()
        try:
            self.settings = SettingsPanel(choices)
        except ImportError:
            self.settings = PlainSettings(choices)

    def settings_key(self, key):
        if self.settings is None:
            self.reset_settings()
        result = self.settings.handle(key)
        if result is None:
            self.render_body()
            return
        if result.kind == "apply":
            if result.changes:
                self.draft = result.changes
                self.write_chat("Status", "Settings preview ready. Press Ctrl+S to save or Esc to discard.")
            self.reset_settings()
        elif result.kind == "cancel":
            self.draft = None
            self.reset_settings()
        self.render_body()

    async def apply_document(self, document):
        self.profile = save_profile(self.profile, document)
        ascii_only = self.force_ascii or self.profile.glyphs == "ascii" or not self.utf8
        if self.ascii != ascii_only:
            self.ascii = ascii_only
            prompt = self.query_one("#prompt", Input)
            prompt.restrict = r"[ -~]*" if self.ascii else None
            prompt.value = self.clean(prompt.value)
            self.chat_log.clear()
            for who, message in self.chat_lines:
                self.render_chat_line(who, message)
            self.set_scrollbar_glyphs()
        self.chat.select(self.profile.document.get("chat", {}).get("backend", "default"))
        self.chat_volume = self.profile.dashboard.get("voice", {}).get("volume", 50)
        self.voice_override = None
        await self.voice.close()
        self.voice = self.create_voice()
        self.rebuild_hosts()
        self.rebuild_sources()
        self.reset_settings()
        await self.render_navigation()
        self.write_chat("Status", f"Saved {self.profile.source}.")

    async def save_settings(self):
        if not self.draft:
            return

        def change(document):
            for key, value in self.draft.items():
                if key == "dashboard.voice.enabled":
                    value = value == "true"
                if key == "dashboard.voice.volume":
                    value = int(value)
                set_field(document, key, value)

        try:
            draft = edit_profile(self.profile, change)
            await self.apply_document(draft.document)
        except (OSError, ValueError) as error:
            self.write_chat("Status", f"Unable to save: {error}")
        else:
            self.draft = None
        self.render_body()

    def open_setup(self, kind):
        if self.profile.write_path is None:
            self.write_chat("Status", "Open an editable TOML profile before saving setup changes.")
            return
        from .setup_ui import SetupScreen

        prometheus = self.prometheus_setup_source
        grafana = self.services.get("grafana")
        self.push_screen(SetupScreen(
            kind, endpoint=prometheus.endpoint if prometheus else "",
            token_env=prometheus.token_env if prometheus and prometheus.token_env else "",
            host_header=prometheus.headers.get("Host", "") if prometheus else "",
            grafana_endpoint=grafana.endpoint if grafana else "",
            grafana_token_env=grafana.token_env if grafana and grafana.token_env else "",
            document=self.profile.document, ascii_only=self.ascii,
        ), self.save_proposal)

    def preview_proposal(self, proposal):
        if self.screen is not self.home_screen:
            raise ValueError("Close the current dialog before opening a setup preview.")
        from .setup_ui import ProposalScreen

        self.push_screen(ProposalScreen(
            proposal, document=self.profile.document, ascii_only=self.ascii,
        ), self.save_proposal)

    async def save_proposal(self, proposal):
        if proposal is not None:
            try:
                await self.apply_document(proposal.apply(self.profile.document))
            except (OSError, KeyError, ValueError) as error:
                self.write_chat("Status", f"Unable to save setup: {error}")

    async def mcp_navigate(self, tab, target):
        if self.screen is not self.home_screen:
            raise ValueError("Close the current dialog before navigating.")
        if not await self.open_tab(tab):
            raise ValueError(f"Unavailable tab {tab!r}")
        if target is not None and not await self.open_subtab(target):
            raise ValueError(f"Unavailable view {target!r}")

    def make_setup_tools(self):
        from .setup_tools import SetupTools

        self.setup_tools = SetupTools(
            prometheus=self.prometheus_setup_source,
            grafana=self.services.get("grafana"),
            source_options=self.prometheus_setup_options,
            navigate=lambda tab, target: self.call_from_thread(self.mcp_navigate, tab, target),
            preview=lambda proposal: self.call_from_thread(self.preview_proposal, proposal),
        )
        return self.setup_tools

    async def on_key(self, event: events.Key):
        key = event.key
        if key in ("pageup", "pagedown"):
            log = self.query_one("#messages", RichLog)
            (log.scroll_page_up if key == "pageup" else log.scroll_page_down)(animate=False)
            event.stop()
            return
        if isinstance(self.focused, Input):
            if key == "escape":
                self.set_focus(None)
                event.stop()
            return
        if key == "escape" and self.help_active:
            self.help_active = False
            self.render_body()
            return
        if key in ("q", "ctrl+c"):
            self.exit()
        elif key.isdigit() and 1 <= int(key) <= len(self.profile.screens):
            await self.open_tab(self.profile.screens[int(key) - 1])
        elif key == "S":
            self.setup_inference()
        elif key == "b":
            choice = self.chat.choices[(self.chat.choices.index(self.chat.active) + 1) % len(self.chat.choices)]
            if self.chat.select(choice):
                self.write_chat("Status", f"Newt backend: {self.chat.active}")
        elif key == "space" and self.voice.can_listen and not self.voice.listening:
            self.run_worker(self.listen(), group="dictation", exclusive=True, exit_on_error=False)
        elif key in ("minus", "equals", "-", "="):
            await self.change_volume(-5 if key in ("minus", "-") else 5)
        elif key == "v":
            await self.toggle_voice()
        elif self.tab == "settings" and key in ("up", "down", "left", "right", "escape", "enter"):
            self.settings_key(key)
        elif self.tab == "settings" and key == "ctrl+s":
            await self.save_settings()
        elif self.tab == "settings" and key in ("A", "G"):
            self.open_setup("prometheus" if key == "A" else "grafana")
        elif self.tab == "github" and self.github_group == "Repos" and key == "slash":
            self.query_one("#prompt", Input).value = "/repo "
            self.query_one("#prompt", Input).focus()
        elif self.tab == "github" and self.github_group == "Repos" and key in ("down", "j", "up", "k", "home", "end", "enter", "escape"):
            self.github_key(key)
        elif key == "enter":
            self.query_one("#prompt", Input).focus()
        elif key in ("left", "right", "h", "l") and self.subviews():
            nav = [value for value, _ in self.subviews()]
            current = self.metric if self.tab == "metrics" else self.settings_group if self.tab == "settings" else self.github_group
            direction = -1 if key in ("left", "h") else 1
            await self.open_subtab(nav[(nav.index(current) + direction) % len(nav)])
        elif key in ("down", "j", "up", "k"):
            scroll = self.query_one("#scroll", VerticalScroll)
            (scroll.scroll_down if key in ("down", "j") else scroll.scroll_up)(animate=False)
        elif key == "s" and self.tab in ("local", "metrics"):
            self.sort_by = "memory" if self.sort_by == "cpu" else "cpu"
            self.render_body()
        elif key == "question_mark":
            self.help_active = not self.help_active
            self.render_body()

    def render_settings(self):
        if self.settings is None:
            self.reset_settings()
        rows = [f"Settings / {self.settings_group}", f"Config: {self.profile.label}",
                "Up/Down select  Left/Right change  Enter preview  Ctrl+S save  Esc cancel",
                "Tab sections  Shift+S inference  Shift+A Add Host  Shift+G Grafana import", ""]
        for row in self.settings.rows:
            name = row.label[:28]
            rows.append(f"{'>' if row.selected else ' '} {name:<28} {row.value}")
        if self.draft:
            rows.extend(("", "Pending TOML changes:"))
            rows.extend(f"  {key} = {value}" for key, value in self.draft.items())
        return Text(self.clean_lines(rows))

    def clean_lines(self, lines):
        return "\n".join(self.clean(line) for line in lines)

    def render_body(self):
        if (self.home_screen is None or self.screen is not self.home_screen
                or self.status_line is None or not self.status_line.is_attached):
            return
        body = self.query_one("#body", Static)
        view = self.query_one("#scroll", VerticalScroll)
        width, height = max(10, view.content_size.width - 2), max(2, view.content_size.height)
        if self.help_active:
            rendered = Text(self.clean_lines([
                "Monitor Agent help", "", "1-9    Open a configured tab",
                "Enter  Chat (outside Settings)", "Esc    Leave chat, discard a draft or close help",
                "S      Newt inference setup", "b      Cycle Newt backend",
                "Left/Right or h/l  Switch host or subtab", "j/k or Up/Down    Scroll",
                "s      Sort processes", "PgUp/PgDn  Chat history", "Space  Dictate if configured",
                "v      Toggle speech     -/= Voice volume", "q      Quit",
            ]))
        elif self.tab == "settings":
            rendered = self.render_settings()
        elif self.tab in ("local", "metrics"):
            rendered = self.render_metrics(width, height)
        else:
            rendered = self.render_service(width, height)
        body.update(rendered)
        self.query_one("#footer", Static).update(self.clean(
            f"NATS:{self.source_status('nats', 'nats-stream')}  Prom:{self.prometheus_status()}  "
            "Enter:chat  Space:talk  v:voice  -/=:vol  1-9:tabs  j/k:scroll  ?:help  q:quit"
        ))

    def render_metrics(self, width, height):
        from .views import DEFAULT_NETWORK_CAPACITY, local_view, summary_view

        metrics = self.profile.dashboard.get("metrics", {})
        capacity = metrics.get("network_capacity_bytes_sec", DEFAULT_NETWORK_CAPACITY)
        if self.tab == "metrics" and self.metric == "summary":
            return summary_view(self.metric_hosts, width=width, height=height, ascii_only=self.ascii,
                                graph_rows=metrics.get("graph_rows", 4), volume=self.chat_volume,
                                disk_warning=metrics.get("disk_warning_pct", 80), network_capacity=capacity)
        local = self.hosts[self.profile.local_target.name]
        host = local if self.tab == "local" or self.metric == "local" else next(
            (host for host in self.metric_hosts if host.key == self.metric), local
        )
        return local_view(host, panels=self.profile.panels, width=width, height=height,
                          ascii_only=self.ascii, sort_by=self.sort_by, username=self.collector.user,
                          network_capacity=capacity,
                          process_filter=self.profile.dashboard.get("local", {}).get("process_filter", "all"))

    def render_service(self, width, height):
        from .service_views import grafana_view, github_view, infra_view, swarm_view

        errors = {key: error for key, (_, _, error) in self.results.items() if error}
        activities = {key[5:]: value for key, (value, _, _) in self.results.items() if key.startswith("repo:") and value is not None}
        common = {"width": width, "height": height, "ascii_only": self.ascii}
        if self.tab == "swarm":
            github = self.profile.dashboard.get("github", {})
            return swarm_view(self.metric_hosts, **common, activities=activities or None, budget=self.budget,
                              replay=self.replay, errors=errors, watch_patterns=github.get("pipeline_watch", ()))
        if self.tab == "github":
            return github_view(self.github_group, **common, repositories=self.result("repositories"),
                               notifications=self.result("notifications"), activities=activities or None, repo_index=self.repo_index,
                               search=self.repo_filter, replay=self.replay, errors=errors, repo_detail=self.repo_detail)
        if self.tab == "infra":
            errors.update({label: errors[key] for key, label in (("cluster", "kubernetes"), ("targets", "prometheus"))
                           if key in errors})
            return infra_view(**common, nats=self.result("nats"), cluster=self.result("cluster"),
                              targets=self.result("targets"), nats_state=self.nats_state, errors=errors, replay=self.replay)
        tab = next(tab for tab in self.profile.dashboard.get("custom", []) if tab["id"] == self.tab)
        panel_keys = {index: f"panel:{self.tab}:{index}" for index in range(len(tab.get("panels", [])))}
        return grafana_view(tab, **common, series={index: self.result(key) for index, key in panel_keys.items()},
                            histories={index: self.custom_histories.get(key, ()) for index, key in panel_keys.items()},
                            errors={index: errors[key] for index, key in panel_keys.items() if key in errors})

    def result(self, key):
        return self.results.get(key, (None, None, None))[0]

    def source_status(self, *keys):
        configured = [(stamp, error) for key, (_, stamp, error) in self.results.items() if key in keys]
        if self.replay:
            return "replay"
        if not configured:
            return "off"
        if all(error for _, error in configured):
            return "down"
        if any(stamp and time.time() - stamp < 120 for stamp, error in configured if not error):
            return "ok"
        return "stale"

    def prometheus_status(self):
        if self.replay or not self.sources:
            return self.source_status("targets")
        states = {self.hosts[key].status() for key in self.sources}
        return ("ok" if "LIVE" in states else "stale" if "STALE" in states
                else "wait" if "WAITING" in states else "n/a" if "UNAVAILABLE" in states else "down")

    def filtered_repos(self):
        from .service_views import filtered_repositories

        return filtered_repositories(self.result("repositories"), self.repo_filter, replay=self.replay)

    def github_key(self, key):
        if key in ("down", "j"):
            self.repo_index = min(max(0, len(self.filtered_repos()) - 1), self.repo_index + 1)
        elif key in ("up", "k"):
            self.repo_index = max(0, self.repo_index - 1)
        elif key == "home":
            self.repo_index = 0
        elif key == "end":
            self.repo_index = max(0, len(self.filtered_repos()) - 1)
        elif key == "enter":
            self.repo_detail = True
        elif key == "escape":
            self.repo_detail = False
        self.render_body()

    def action_select_repo(self, index):
        if 0 <= index < len(self.filtered_repos()):
            self.repo_index = index
            self.repo_detail = True
            self.render_body()
