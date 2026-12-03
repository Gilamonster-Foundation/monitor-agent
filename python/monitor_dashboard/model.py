"""Local samples and bounded histories shared by every dashboard view."""

from collections import defaultdict, deque
import csv
from dataclasses import dataclass, field
from datetime import datetime, timezone
import getpass
import math
import os
import shutil
import socket
import subprocess
import threading
import time

import psutil


@dataclass(frozen=True)
class Disk:
    mount: str
    used_pct: float | None
    total_bytes: float | None
    free_bytes: float | None


@dataclass(frozen=True)
class GPU:
    name: str
    util_pct: float | None
    memory_used_bytes: float | None = None
    memory_total_bytes: float | None = None
    temperature_c: float | None = None

    @property
    def memory_pct(self):
        if self.memory_used_bytes is not None and self.memory_total_bytes:
            return 100 * self.memory_used_bytes / self.memory_total_bytes
        return None


@dataclass(frozen=True)
class Workload:
    name: str
    group: str = ""
    cpu: float | None = None
    memory: float | None = None
    pid: int | None = None
    status: str | None = None


@dataclass(frozen=True)
class Sample:
    metrics: dict[str, float | None]
    timestamp: float | None
    cores: dict[str, float] = field(default_factory=dict)
    disks: tuple[Disk, ...] = ()
    gpus: tuple[GPU, ...] = ()
    workloads: tuple[Workload, ...] | None = None
    warnings: tuple[str, ...] = ()


@dataclass
class Host:
    key: str
    title: str
    source: str
    max_history: int
    stale_after: float
    sample: Sample | None = None
    error: str | None = None
    histories: dict[str, deque] = field(init=False)

    def __post_init__(self):
        self.histories = defaultdict(lambda: deque(maxlen=self.max_history))

    def update(self, sample):
        self.error = None
        if self.sample is not None and sample.timestamp == self.sample.timestamp:
            self.sample = sample
            return
        for key, value in chart_values(sample).items():
            self.histories[key].append(value)
        self.sample = sample

    def fail(self, error):
        self.error = str(error)

    def value(self, key):
        return self.sample.metrics.get(key) if self.sample else None

    def status(self, now=None):
        if self.source == "replay":
            return "REPLAY"
        if self.error:
            return "STALE" if self.sample and self.sample.timestamp is not None else "DOWN"
        now = time.time() if now is None else now
        timestamp = self.sample.timestamp if self.sample else None
        if timestamp is None:
            return "UNAVAILABLE" if self.sample else "WAITING"
        if now - timestamp > self.stale_after:
            return "STALE"
        return "LIVE"

    def clock(self):
        timestamp = self.sample.timestamp if self.sample else None
        if timestamp is None:
            return "--:--:--"
        clock = datetime.fromtimestamp(timestamp, timezone.utc if self.source == "replay" else None)
        return clock.strftime("%H:%M:%S")


def chart_values(sample):
    return {
        "cpu.percent": sample.metrics.get("cpu.percent"),
        "memory.percent": sample.metrics.get("memory.percent"),
        "net.rx_bytes_sec": sample.metrics.get("net.rx_bytes_sec"),
        "net.tx_bytes_sec": sample.metrics.get("net.tx_bytes_sec"),
        "gpu.util_pct": sample.gpus[0].util_pct if sample.gpus else None,
        "gpu.memory_pct": sample.gpus[0].memory_pct if sample.gpus else None,
        **{f"cpu.core.{key}.percent": value for key, value in sample.cores.items()},
    }


class Rates:
    def __init__(self):
        self.previous = {}

    def sample(self, key, current, now):
        prior = self.previous.get(key)
        self.previous[key] = (current, now)
        if prior is None or current < prior[0] or now <= prior[1]:
            return None
        return (current - prior[0]) / (now - prior[1])

    def forget(self, key):
        self.previous.pop(key, None)


class LocalCollector:
    """Collect the metrics visible to the current user and OS."""

    def __init__(self):
        self.hostname = socket.gethostname()
        self.rates = Rates()
        self.gpu_command = shutil.which("nvidia-smi")
        self.last_gpus = ()
        self.gpu_sample_time = -10.0
        self.cpu_thread = None
        self.user = getpass.getuser()

    def sample(self):
        now = time.monotonic()
        cpu_thread = threading.get_ident()
        first = self.cpu_thread != cpu_thread
        self.cpu_thread = cpu_thread
        per_core = psutil.cpu_percent(percpu=True)
        cores = {str(index): value for index, value in enumerate(per_core)} if not first else {}
        memory, swap = psutil.virtual_memory(), psutil.swap_memory()
        network = psutil.net_io_counters()
        disks = tuple(local_disks())
        disk_io = optional_disk_io()
        metrics = {
            "cpu.percent": sum(cores.values()) / len(cores) if cores else None,
            "cpu.temperature_c": temperature(),
            "memory.percent": memory.percent,
            "memory.used_bytes": memory.total - memory.available,
            "memory.total_bytes": memory.total,
            "swap.used_bytes": swap.used,
            "swap.total_bytes": swap.total,
            "disk.used_pct": max((disk.used_pct for disk in disks), default=None),
        }
        for key, counter in (
            ("net.rx_bytes_sec", network.bytes_recv if network else None),
            ("net.tx_bytes_sec", network.bytes_sent if network else None),
            ("disk.read_bytes_sec", disk_io.read_bytes if disk_io else None),
            ("disk.write_bytes_sec", disk_io.write_bytes if disk_io else None),
        ):
            if counter is None:
                self.rates.forget(key)
                metrics[key] = None
            else:
                metrics[key] = self.rates.sample(key, counter, now)
        if self.gpu_command and now - self.gpu_sample_time >= 10:
            self.last_gpus = gpu_samples(self.gpu_command)
            self.gpu_sample_time = now
        return Sample(metrics, time.time(), cores, disks, self.last_gpus, tuple(processes(first)))


def local_disks():
    mounts = dict.fromkeys(partition.mountpoint for partition in psutil.disk_partitions())
    root = os.path.abspath(os.sep)
    for mount in dict.fromkeys((root, *mounts)):
        try:
            usage = psutil.disk_usage(mount)
        except OSError:
            continue
        yield Disk(mount, usage.percent, usage.total, usage.free)


def optional_disk_io():
    try:
        return psutil.disk_io_counters()
    except (OSError, RuntimeError, NotImplementedError):
        return None


def temperature():
    measure = getattr(psutil, "sensors_temperatures", None)
    if measure is None:
        return None
    try:
        groups = measure()
    except (OSError, RuntimeError, NotImplementedError):
        return None
    readings = [item.current for group in ("coretemp", "k10temp", "cpu_thermal", "zenpower")
                for item in groups.get(group, ()) if item.current is not None]
    return max(readings, default=None)


def gpu_samples(command):
    try:
        result = subprocess.run([
            command,
            "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
            "--format=csv,noheader,nounits",
        ], capture_output=True, text=True, check=True, timeout=1.5)
    except (OSError, subprocess.SubprocessError):
        return ()
    gpus = []
    for row in csv.reader(result.stdout.splitlines(), skipinitialspace=True):
        if len(row) != 5:
            continue
        name, *fields = row
        values = [nvidia_value(value) for value in fields]
        used, total = (None if value is None else value * 1024 ** 2 for value in values[1:3])
        gpus.append(GPU(name, values[0], used, total, values[3]))
    return tuple(gpus)


def nvidia_value(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except ValueError:
        return None


def processes(warm_up):
    for proc in psutil.process_iter(["pid", "name", "username", "cpu_percent", "memory_percent", "status"]):
        data = proc.info
        yield Workload(
            data["name"] or "?", data["username"] or "",
            None if warm_up else data["cpu_percent"], data["memory_percent"], data["pid"], data["status"],
        )


def replay_hosts(history_samples=120):
    names = ("gnuc", "nuc", "nuc2", "dgx1", "macmini-vm")
    levels = ((16, 27, 31, 5000, 2000, 76), (11, 44, 63, 6600000, 6600000, 45),
              (10, 18, 31, 8800000, 7200000, 53), (0, 65, 122, 2000, 3000, 81),
              (4, 13, 6, 12200000, 12100000, 48))
    counts = (30, 58, 36, 5, 4)
    groups = ("monitor", "agentic", "arc-runners", "audio-ai", "kube-system")
    workload_names = (
        ("gila-monitor-tui", "prometheus", "newt", "tmux"),
        ("ctx-claude-001-0", "ctx-codex-001-0", "ctx-gemma4-aider-001-0", "ctx-gemma4-opencode-001-0"),
        ("flexclone-cleanup", "snapmirror-sync", "node-exporter", "promtail"),
        ("faster-whisper", "kokoro-tts", "node-exporter", "promtail"),
        ("svclb-traefik", "node-exporter", "promtail", "traefik"),
    )
    # The photographed screen shows five machines at 13:26:28.
    clock = 13 * 3600 + 26 * 60 + 28
    hosts = []
    for index, (name, (cpu, mem, total, tx, rx, disk_pct), count) in enumerate(zip(names, levels, counts, strict=True)):
        host = Host(name, name, "replay", history_samples, 0)
        gpu = (GPU("NVIDIA", 0, 0, 24 * 1024 ** 3, 46 if index == 0 else 38),) if index in (0, 3) else ()
        rows = tuple(Workload(workload_names[index][i % 4], groups[index], float(i % 3), 0.3,
                              i + 100 if index == 0 else None, "Running") for i in range(count))
        for tick in range(60):
            wave = ((tick * 7 + index * 3) % 11 - 5) / 4
            host.update(Sample(
                {"cpu.percent": max(0, cpu if tick == 59 else cpu + wave), "cpu.temperature_c": 60 if index == 0 else None,
                 "memory.percent": mem, "memory.total_bytes": total * 1024 ** 3,
                 "memory.used_bytes": total * mem / 100 * 1024 ** 3,
                 "net.rx_bytes_sec": rx if tick == 59 else rx * (1 + wave / 20),
                 "net.tx_bytes_sec": tx if tick == 59 else tx * (1 - wave / 20), "disk.used_pct": disk_pct},
                clock - 59 + tick, {str(core): max(0, cpu + wave + core / 3) for core in range(8)},
                (Disk("/", disk_pct, 1024 ** 4, (100 - disk_pct) * 1024 ** 4 / 100),), gpu, rows,
            ))
        hosts.append(host)
    return tuple(hosts)
