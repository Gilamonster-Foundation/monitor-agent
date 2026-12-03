"""Read-only clients for explicitly configured monitoring endpoints."""

import asyncio
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import ipaddress
import json
import math
import os
import re
import ssl
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener


class SourceError(RuntimeError):
    """An endpoint could not provide usable monitoring data."""


class _NoRedirect(HTTPRedirectHandler):
    # A configured token must only be sent to the configured server.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _object(value):
    return value if isinstance(value, dict) else {}


def _objects(value):
    return (item for item in value if isinstance(item, dict)) if isinstance(value, list) else ()


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        result = float(value)
    except (ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _iso_time(value):
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value).timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    return None


def _loopback(host):
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class JsonEndpoint:
    """Bound JSON GETs and form POSTs to one configured HTTP(S) origin."""

    MAX_BODY = 4 * 1024 * 1024

    def __init__(self, endpoint, *, timeout=4, token_env=None, host_header=None,
                 ca_file=None, headers=None):
        try:
            url = urlsplit(endpoint)
            host, _port = url.hostname, url.port
        except ValueError as exc:
            raise ValueError("Invalid endpoint URL") from exc
        if (url.scheme not in {"http", "https"} or not host or url.username is not None
                or url.query or url.fragment or any(char.isspace() for char in endpoint)):
            raise ValueError("Endpoint must be an HTTP(S) base URL without credentials, query or fragment")
        if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Endpoint timeout must be a positive finite number")
        if token_env and url.scheme != "https" and not _loopback(host):
            raise ValueError("Bearer authentication requires HTTPS outside loopback")
        self.endpoint = endpoint.rstrip("/")
        self.timeout = timeout
        self.token_env = token_env
        self.ca_file = ca_file
        self.headers = {"Accept": "application/json", "User-Agent": "monitor-agent/0.0.1"}
        self.headers.update(headers or {})
        if host_header:
            self.headers["Host"] = host_header
        context = ssl.create_default_context(cafile=ca_file)
        self._opener = build_opener(_NoRedirect(), HTTPSHandler(context=context))

    def get(self, path, params=None):
        return self._request(path, params=params)

    def post_form(self, path, fields):
        return self._request(path, body=urlencode(fields).encode())

    def _request(self, path, *, params=None, body=None):
        if not path.startswith("/") or path.startswith("//") or any(c in path for c in "?#"):
            raise ValueError("Expected an endpoint-relative API path")
        url = self.endpoint + path
        if params:
            url += "?" + urlencode(params)
        headers = self.headers.copy()
        if self.token_env:
            token = os.environ.get(self.token_env)
            if not token:
                raise SourceError(f"Authentication requires {self.token_env}")
            headers["Authorization"] = "Bearer " + token
        try:
            with self._opener.open(Request(url, data=body, headers=headers), timeout=self.timeout) as res:
                data = res.read(self.MAX_BODY + 1)
        except HTTPError as exc:
            exc.close()
            raise SourceError(f"Endpoint returned HTTP {exc.code}") from None
        except (URLError, TimeoutError, OSError, ValueError):
            raise SourceError("Unable to connect to endpoint") from None
        if len(data) > self.MAX_BODY:
            raise SourceError("Endpoint response exceeded the size limit")
        try:
            return json.loads(data)
        except (UnicodeError, ValueError):
            raise SourceError("Endpoint returned invalid JSON") from None


@dataclass(frozen=True)
class Series:
    labels: dict[str, str]
    timestamp: float
    value: float


@dataclass(frozen=True)
class ScrapeTarget:
    job: str
    instance: str
    health: str
    last_scrape: float | None
    error: str | None
    labels: dict[str, str]


@dataclass(frozen=True)
class DiskSample:
    mount: str
    used_pct: float | None = None
    total_bytes: float | None = None
    free_bytes: float | None = None


@dataclass(frozen=True)
class GpuSample:
    id: str
    label: str
    util_pct: float | None = None
    memory_util_pct: float | None = None
    memory_used_bytes: float | None = None
    memory_total_bytes: float | None = None
    temperature_c: float | None = None


@dataclass(frozen=True)
class PodSample:
    namespace: str
    name: str
    cpu_requested_cores: float | None = None
    memory_requested_bytes: float | None = None
    phase: str | None = None


@dataclass(frozen=True)
class HostSample:
    name: str
    timestamp: float | None = None
    metrics: dict[str, float] = field(default_factory=dict)
    cores: dict[str, float] = field(default_factory=dict)
    disks: tuple[DiskSample, ...] = ()
    gpus: tuple[GpuSample, ...] = ()
    pods: tuple[PodSample, ...] | None = None
    warnings: tuple[str, ...] = ()
    error: str | None = None

    def health(self, stale_after=90, *, now=None):
        if self.error:
            return "down"
        if not self.metrics or self.timestamp is None:
            return "unavailable"
        if (time.time() if now is None else now) - self.timestamp > stale_after:
            return "stale"
        return "live"


def _labels(value):
    return {k: v for k, v in _object(value).items() if isinstance(v, str)}


def _literal(value):
    # PromQL's double-quoted strings use Go-compatible escapes.
    return json.dumps(value, ensure_ascii=False)


def _max(rows):
    return max((row.value for row in rows), default=None)


def _tagged_query(expressions):
    # Stamp a destination label before the OR so equal label sets stay distinct.
    return " or ".join(
        f'label_replace(({expression}), "monitor_metric", "{key}", "monitor_metric", ".*")'
        for key, expression in expressions.items()
    )


class Prometheus(JsonEndpoint):
    """Collect monitor-core metrics from a Prometheus HTTP endpoint."""

    @staticmethod
    def _response_data(response):
        if not isinstance(response, dict) or response.get("status") != "success":
            raise SourceError("Prometheus could not evaluate the request")
        return _object(response.get("data"))

    def targets(self):
        data = self._response_data(self.get("/api/v1/targets", {"state": "active"}))
        targets = []
        for row in _objects(data.get("activeTargets")):
            labels = _labels(row.get("labels"))
            if labels.get("instance") and labels.get("job"):
                targets.append(ScrapeTarget(
                    labels["job"], labels["instance"], row.get("health") or "unknown",
                    _iso_time(row.get("lastScrape")),
                    "Last scrape failed" if row.get("lastError") else None, labels,
                ))
        return tuple(sorted(targets, key=lambda item: (item.job, item.instance)))

    def query(self, expression):
        params = {"query": expression}
        path = "/api/v1/query"
        data = self._response_data(
            self.post_form(path, params) if len(urlencode(params)) > 1800 else self.get(path, params)
        )
        kind = data.get("resultType")
        if kind == "scalar":
            rows = [{"value": data.get("result")}]
        elif kind == "vector":
            rows = _objects(data.get("result"))
        else:
            raise SourceError("Prometheus returned an unsupported query result")
        samples = []
        for row in rows:
            value = row.get("value")
            if not isinstance(value, list) or len(value) != 2:
                continue
            timestamp, number = map(_number, value)
            if timestamp is not None and number is not None:
                samples.append(Series(_labels(row.get("metric")), timestamp, number))
        return tuple(samples)

    def _batch(self, expressions):
        groups = defaultdict(list)
        for row in self.query(_tagged_query(expressions)):
            key = row.labels.get("monitor_metric")
            if key in expressions:
                groups[key].append(row)
        return groups

    def sample(self, name, *, instance=None, job=None, instance_matcher=None,
               gpu=False, node=None, gpu_instance=None, gpu_job=None):
        filters = [instance_matcher] if instance_matcher and not instance else []
        if instance:
            filters.append(f"instance={_literal(instance)}")
        elif not filters:
            filters.append(f"instance=~{_literal(re.escape(name) + '(:[0-9]+)?')}")
        if job:
            filters.append(f"job={_literal(job)}")
        selector = ",".join(filters)
        try:
            groups = self._batch(_node_queries(selector))
        except SourceError as exc:
            return HostSample(name, error=str(exc))

        # Evaluation time is current even when the underlying exporter stopped.
        # timestamp() exposes the timestamp stored on those underlying series.
        timestamp = _max(groups.pop("source.timestamp", ()))
        cores = {row.labels["cpu"]: row.value for row in groups.pop("cpu.core", ())
                 if "cpu" in row.labels}
        disks = _disk_samples(groups)
        metrics = {key: _max(rows) for key, rows in groups.items()}
        warnings = []
        gpus = ()
        pods = None
        if gpu:
            try:
                gpus = _gpu_samples(self._batch(
                    _gpu_queries(name, node=node, instance=gpu_instance, job=gpu_job)
                ))
            except SourceError as exc:
                warnings.append(f"GPU: {exc}")
        if gpus:
            for attr, key in (
                ("util_pct", "gpu.util_pct"), ("memory_util_pct", "gpu.memory.percent"),
                ("memory_used_bytes", "gpu.memory.used_bytes"),
                ("memory_total_bytes", "gpu.memory.total_bytes"),
                ("temperature_c", "gpu.temp_c"),
            ):
                values = [value for device in gpus if (value := getattr(device, attr)) is not None]
                if values:
                    metrics[key] = max(values)
        if node:
            try:
                pods = _pod_samples(self._batch(_pod_queries(node)))
            except SourceError as exc:
                warnings.append(f"Pods: {exc}")
        return HostSample(
            name, timestamp, metrics, cores, disks, gpus, pods, tuple(warnings),
        )

    def kubernetes(self):
        groups = self._batch({
            "source.timestamp": "max(timestamp(kube_node_status_condition{condition=\"Ready\"}))",
            "ready": 'max by(node) (kube_node_status_condition{condition="Ready",status="true"})',
            "namespace.pods": "count by(namespace) (max by(namespace,pod) (kube_pod_info))",
            "pod.restarts": "sum by(namespace,pod) (kube_pod_container_status_restarts_total) > 0",
        })
        nodes = tuple(sorted(
            (ClusterNode(row.labels["node"], row.value == 1) for row in groups["ready"]
             if row.labels.get("node")),
            key=lambda item: item.name,
        ))
        namespaces = tuple(sorted(
            (NamespacePods(row.labels["namespace"], int(row.value)) for row in groups["namespace.pods"]
             if row.labels.get("namespace")),
            key=lambda item: (-item.pods, item.name),
        ))
        restarts = tuple(sorted(
            (PodRestart(row.labels["namespace"], row.labels["pod"], int(row.value))
             for row in groups["pod.restarts"] if row.labels.get("namespace") and row.labels.get("pod")),
            key=lambda item: (-item.restarts, item.namespace, item.name),
        ))
        return KubernetesSnapshot(_max(groups["source.timestamp"]), nodes, namespaces, restarts)


def _node_queries(selector):
    # Match the Rust collector's dotted names and counter/rate units.
    cpu_idle = f'node_cpu_seconds_total{{mode="idle",{selector}}}'
    avail = f"node_memory_MemAvailable_bytes{{{selector}}}"
    total = f"node_memory_MemTotal_bytes{{{selector}}}"
    filesystem = selector + ',fstype!~"tmpfs|overlay|squashfs|proc|sysfs"'
    free_disk = f"node_filesystem_avail_bytes{{{filesystem}}}"
    disk_total = f"node_filesystem_size_bytes{{{filesystem}}}"
    network = selector + ',device!="lo"'
    return {
        "source.timestamp": f"max(timestamp({cpu_idle}) or timestamp({avail}))",
        "cpu.percent": f"100 - avg(rate({cpu_idle}[2m])) * 100",
        "cpu.core": f"100 - avg by(cpu) (rate({cpu_idle}[2m])) * 100",
        "memory.percent": f"100 * (1 - {avail} / {total})",
        "memory.used_bytes": f"{total} - {avail}",
        "memory.total_bytes": total,
        "swap.total_bytes": f"node_memory_SwapTotal_bytes{{{selector}}}",
        "swap.used_bytes": f"node_memory_SwapTotal_bytes{{{selector}}} - node_memory_SwapFree_bytes{{{selector}}}",
        "disk.used_pct": f"max(100 * (1 - {free_disk} / {disk_total}))",
        "disk.mount.used_pct": f"max by(mountpoint) (100 * (1 - {free_disk} / {disk_total}))",
        "disk.mount.total_bytes": f"max by(mountpoint) ({disk_total})",
        "disk.mount.free_bytes": f"max by(mountpoint) ({free_disk})",
        "disk.read_bytes_sec": f"sum(rate(node_disk_read_bytes_total{{{selector}}}[2m]))",
        "disk.write_bytes_sec": f"sum(rate(node_disk_written_bytes_total{{{selector}}}[2m]))",
        "net.rx_bytes_sec": f"sum(rate(node_network_receive_bytes_total{{{network}}}[2m]))",
        "net.tx_bytes_sec": f"sum(rate(node_network_transmit_bytes_total{{{network}}}[2m]))",
    }


def _disk_samples(groups):
    fields = defaultdict(dict)
    for attr in ("used_pct", "total_bytes", "free_bytes"):
        for row in groups.pop(f"disk.mount.{attr}", ()):
            if mount := row.labels.get("mountpoint"):
                fields[mount][attr] = row.value
    return tuple(DiskSample(mount, **values) for mount, values in sorted(fields.items()))


def _gpu_queries(name, *, node, instance, job):
    filters = [f"job={_literal(job)}"] if job else []
    selectors = [f"instance={_literal(instance)}"] if instance else [
        f"Hostname={_literal(node or name)}",
        f"instance=~{_literal(re.escape(name) + '(:[0-9]+)?')}",
    ]

    def series(metric):
        return "(" + " or ".join(
            metric + "{" + ",".join([selector, *filters]) + "}" for selector in selectors
        ) + ")"

    framebuffer_used = series("DCGM_FI_DEV_FB_USED")
    framebuffer_total = series("DCGM_FI_DEV_FB_TOTAL")
    # DCGM framebuffer counters are MiB. The legacy memory percentage is
    # already a percent, and DCGM's memory controller utilization is a fallback.
    return {
        "util_pct": f"{series('DCGM_FI_DEV_GPU_UTIL')} or {series('nvidia_gpu_utilization')}",
        "memory_util_pct": f"(({framebuffer_used} / {framebuffer_total}) * 100) "
                           f"or {series('nvidia_gpu_memory_utilization')} or {series('DCGM_FI_DEV_MEM_COPY_UTIL')}",
        "memory_used_bytes": f"{framebuffer_used} * 1048576",
        "memory_total_bytes": f"{framebuffer_total} * 1048576",
        "temperature_c": f"{series('DCGM_FI_DEV_GPU_TEMP')} or {series('nvidia_gpu_temperature_celsius')}",
    }


def _gpu_samples(groups):
    devices = {}
    for key, rows in groups.items():
        for row in rows:
            labels = row.labels
            ident = labels.get("UUID") or labels.get("uuid") or labels.get("gpu") or labels.get("instance")
            if not ident:
                continue
            label = labels.get("modelName") or labels.get("name") or f"GPU {labels.get('gpu', ident)}"
            values = devices.setdefault(ident, {"label": label})
            values.setdefault(key, row.value)
    return tuple(GpuSample(ident, **values) for ident, values in sorted(devices.items()))


def _pod_queries(node):
    node_selector = f"node={_literal(node)}"
    membership = f"max by(namespace,pod) (kube_pod_info{{{node_selector}}})"
    return {
        "node": f"count(kube_node_info{{{node_selector}}})",
        "pod": membership,
        "cpu_requested_cores": 'sum by(namespace,pod) (kube_pod_container_resource_requests{resource="cpu"})'
                               f" and on(namespace,pod) {membership}",
        "memory_requested_bytes": 'sum by(namespace,pod) (kube_pod_container_resource_requests{resource="memory"})'
                                  f" and on(namespace,pod) {membership}",
        "phase": f"(kube_pod_status_phase == 1) and on(namespace,pod) {membership}",
    }


def _pod_samples(groups):
    pods = {
        (row.labels["namespace"], row.labels["pod"]): {} for row in groups.get("pod", ())
        if row.labels.get("namespace") and row.labels.get("pod")
    }
    if not pods and not groups.get("node"):
        return None
    for key in ("cpu_requested_cores", "memory_requested_bytes", "phase"):
        for row in groups.get(key, ()):
            pair = row.labels.get("namespace"), row.labels.get("pod")
            if pair in pods:
                pods[pair][key] = row.labels.get("phase") if key == "phase" else row.value
    return tuple(PodSample(*pair, **fields) for pair, fields in sorted(pods.items()))


@dataclass(frozen=True)
class ClusterNode:
    name: str
    ready: bool


@dataclass(frozen=True)
class NamespacePods:
    name: str
    pods: int


@dataclass(frozen=True)
class PodRestart:
    namespace: str
    name: str
    restarts: int


@dataclass(frozen=True)
class KubernetesSnapshot:
    timestamp: float | None
    nodes: tuple[ClusterNode, ...]
    namespaces: tuple[NamespacePods, ...]
    restarts: tuple[PodRestart, ...]


@dataclass(frozen=True)
class NatsSnapshot:
    timestamp: float
    version: str | None
    connections: int | None
    subscriptions: int | None
    in_msgs: int | None
    out_msgs: int | None
    streams: int | None
    consumers: int | None
    messages: int | None
    warnings: tuple[str, ...] = ()


def _count(value):
    # The server sends integer counts. Preserve large counters and explicit 0.
    return value if type(value) is int and value >= 0 else None


def _sum_counts(values):
    totals = [count for value in values if (count := _count(value)) is not None]
    return sum(totals) if totals else None


class NatsMonitor(JsonEndpoint):
    """Read the configured NATS server's /varz and optional JetStream stats."""

    def sample(self):
        varz = self.get("/varz")
        if not isinstance(varz, dict):
            raise SourceError("NATS /varz returned an invalid response")
        warnings = ()
        try:
            jsz = self.get("/jsz", {"accounts": "true", "streams": "true"})
            if not isinstance(jsz, dict):
                raise SourceError("NATS /jsz returned an invalid response")
        except SourceError as exc:
            warnings = (f"JetStream: {exc}",)
            jsz = {}
        accounts = tuple(_objects(jsz.get("account_details")))
        streams = jsz.get("streams", _sum_counts(row.get("stream_cnt") for row in accounts))
        consumers = jsz.get("consumers", _sum_counts(row.get("consumer_cnt") for row in accounts))
        messages = jsz.get("messages", _sum_counts(
            _object(stream.get("state")).get("messages") for row in accounts
            for stream in _objects(row.get("stream_detail"))
        ))
        return NatsSnapshot(
            time.time(), _text(varz.get("version")), _count(varz.get("connections")),
            _count(varz.get("subscriptions")), _count(varz.get("in_msgs")), _count(varz.get("out_msgs")),
            _count(streams), _count(consumers), _count(messages), warnings,
        )


@dataclass(frozen=True)
class NatsEvent:
    timestamp: float
    state: str
    subject: str = ""
    payload: dict = field(default_factory=dict)
    error: str | None = None


async def nats_events(servers, subjects, *, timeout=4, token_env=None,
                      credentials_file=None, ca_file=None, reconnect_delay=2):
    """Yield connection and bounded, JSON-object events from explicit subjects."""

    # Loading the optional client here keeps local monitoring usable without NATS.
    try:
        from nats.aio.client import Client
        from nats.errors import Error
    except ImportError as exc:
        raise SourceError("NATS subscriptions require the nats-py client") from exc
    servers, subjects = list(servers), tuple(subjects)
    if not servers or not subjects:
        raise ValueError("NATS requires explicit servers and subjects")
    if not math.isfinite(timeout) or timeout <= 0 or not math.isfinite(reconnect_delay) or reconnect_delay <= 0:
        raise ValueError("NATS timeouts must be positive finite numbers")
    token = os.environ.get(token_env) if token_env else None
    if token_env and not token:
        raise SourceError(f"Authentication requires {token_env}")
    for server in servers:
        address = urlsplit(server)
        if (address.scheme not in ("nats", "tls") or not address.hostname or address.username is not None
                or address.query or address.fragment or address.path not in ("", "/")):
            raise ValueError("Expected explicit nats:// or tls:// server URLs")
        if (token or credentials_file) and address.scheme != "tls" and not _loopback(address.hostname):
            raise ValueError("NATS credentials require TLS outside loopback")

    while True:
        queue = asyncio.Queue(maxsize=100)
        closed = asyncio.Event()

        def put(event):
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(event)

        async def on_close():
            closed.set()
            put(NatsEvent(time.time(), "down", error="NATS disconnected"))

        async def on_error(_error):
            put(NatsEvent(time.time(), "warning", error="NATS stream reported an error"))

        async def on_message(message):
            if len(message.data) > 64 * 1024:
                put(NatsEvent(time.time(), "warning", error="NATS event exceeded the size limit"))
                return
            try:
                data = json.loads(message.data)
            except (ValueError, UnicodeError):
                data = {}
            # Retain a heartbeat for non-JSON messages, as the Rust collector does.
            put(NatsEvent(time.time(), "message", message.subject, _object(data)))

        client = Client()
        try:
            await asyncio.wait_for(client.connect(
                servers=servers, name="monitor-agent", token=token, user_credentials=credentials_file,
                tls=ssl.create_default_context(cafile=ca_file) if ca_file else None,
                connect_timeout=timeout, allow_reconnect=False,
                closed_cb=on_close, error_cb=on_error,
            ), timeout=timeout)
            for subject in subjects:
                await client.subscribe(subject, cb=on_message)
            await client.flush(timeout=timeout)
            yield NatsEvent(time.time(), "live")
            while not closed.is_set() or not queue.empty():
                yield await queue.get()
        except (Error, OSError, TimeoutError):
            yield NatsEvent(time.time(), "down", error="NATS could not connect or subscribe")
        finally:
            if not client.is_closed:
                await client.close()
        # Reconnect only to the explicitly configured servers.
        await asyncio.sleep(reconnect_delay)


def _text(value):
    return value if isinstance(value, str) else None


def _repo_path(name):
    parts = name.split("/")
    if len(parts) != 2 or any(
        not re.fullmatch(r"[a-zA-Z0-9_.-]+", part) or part in (".", "..") for part in parts
    ):
        raise ValueError("GitHub repository must be owner/name")
    return "/repos/" + "/".join(quote(part, safe="") for part in parts)


def _since(hours):
    return datetime.fromtimestamp(time.time() - hours * 3600, timezone.utc).isoformat()


@dataclass(frozen=True)
class Repository:
    name: str
    description: str | None
    default_branch: str | None
    updated_at: float | None
    url: str | None
    open_issues: int | None


@dataclass(frozen=True)
class Notification:
    title: str
    repository: str
    reason: str | None
    unread: bool
    updated_at: float | None


@dataclass(frozen=True)
class WorkflowRun:
    name: str
    branch: str | None
    status: str | None
    conclusion: str | None
    started_at: float | None
    url: str | None


@dataclass(frozen=True)
class Commit:
    title: str
    sha: str | None
    timestamp: float | None


class GitHub(JsonEndpoint):
    """Read the most recent page of personal or configured repository activity."""

    def __init__(self, endpoint="https://api.github.com", **options):
        super().__init__(endpoint, headers={"Accept": "application/vnd.github+json"}, **options)

    def repositories(self, names=()):
        if names:
            rows = [self.get(_repo_path(name)) for name in names]
        else:
            if not self.token_env:
                raise SourceError("Listing personal repositories requires a GitHub token reference")
            rows = self.get("/user/repos", {"sort": "updated", "per_page": 100})
        return tuple(
            Repository(
                name, _text(row.get("description")), _text(row.get("default_branch")),
                _iso_time(row.get("updated_at")), _text(row.get("html_url")), _count(row.get("open_issues_count")),
            )
            for row in _objects(rows) if (name := _text(row.get("full_name")))
        )

    def notifications(self):
        if not self.token_env:
            raise SourceError("GitHub notifications require a token reference")
        rows = self.get("/notifications", {"per_page": 100})
        return tuple(
            Notification(
                title, _text(_object(row.get("repository")).get("full_name")) or "",
                _text(row.get("reason")), row.get("unread") is True, _iso_time(row.get("updated_at")),
            )
            for row in _objects(rows) if (title := _text(_object(row.get("subject")).get("title")))
        )

    def workflows(self, repo, *, branch=None, hours=24):
        params = {"per_page": 100, "created": ">=" + _since(hours).replace("+00:00", "Z")}
        if branch:
            params["branch"] = branch
        result = self.get(_repo_path(repo) + "/actions/runs", params)
        return tuple(
            WorkflowRun(
                name, _text(row.get("head_branch")), _text(row.get("status")), _text(row.get("conclusion")),
                _iso_time(row.get("run_started_at") or row.get("created_at")), _text(row.get("html_url")),
            )
            for row in _objects(_object(result).get("workflow_runs")) if (name := _text(row.get("name")))
        )

    def commits(self, repo, *, branch=None, hours=24):
        params = {"per_page": 100, "since": _since(hours).replace("+00:00", "Z")}
        if branch:
            params["sha"] = branch
        rows = self.get(_repo_path(repo) + "/commits", params)
        commits = []
        for row in _objects(rows):
            commit = _object(row.get("commit"))
            if message := _text(commit.get("message")):
                stamp = _iso_time(_object(commit.get("committer")).get("date"))
                commits.append(Commit(message.splitlines()[0], _text(row.get("sha")), stamp))
        return tuple(commits)
