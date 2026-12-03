"""Terminal views for Swarm, GitHub, Infra and imported Grafana panels."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from fnmatch import fnmatchcase
import time

from rich.style import Style
from rich.text import Text

from .sources import (
    ClusterNode, Commit, KubernetesSnapshot, NamespacePods, NatsSnapshot,
    Notification, PodRestart, Repository, ScrapeTarget, WorkflowRun,
)
from .views import _box, _bytes, _display, _fit, _heat, _host_name, _is_proc, _lines, _meter, _number, _percent


@dataclass(frozen=True)
class RepoActivity:
    commits: tuple[Commit, ...] = ()
    workflows: tuple[WorkflowRun, ...] = ()


_WIDTH_GAP = 1
_REPLAY_TIME = datetime(2026, 12, 3, 13, 26, 28, tzinfo=timezone.utc).timestamp()
_PIPELINE_FAILED = {"action_required", "failure", "startup_failure", "timed_out"}


def _row(text, ascii_only, style=""):
    return Text(_display(str(text), ascii_only), style=style)


def _state_label(state, ascii_only):
    state = str(state).upper()
    style = {
        "LIVE": "bright_green", "REPLAY": "green", "UP": "green", "READY": "green",
        "STALE": "yellow", "DOWN": "bright_red", "NOT READY": "bright_red",
    }.get(state, "dim")
    return _row(state, ascii_only, style)


def _stamp(value, *, date=False):
    if not _number(value):
        return "--"
    try:
        pattern = "%Y-%m-%d %H:%M" if date else "%H:%M"
        return datetime.fromtimestamp(value, tz=timezone.utc).strftime(pattern)
    except (ValueError, OverflowError, OSError):
        return "--"


def _count(value):
    return "--" if value is None else f"{value:,}"


def _columns(width, count, minimum=29):
    if width < minimum * count + _WIDTH_GAP * (count - 1):
        return (width,) * count, False
    each, remainder = divmod(width - _WIDTH_GAP * (count - 1), count)
    return tuple(each + int(index < remainder) for index in range(count)), True


def _grid(boxes, widths, horizontal, ascii_only):
    if not horizontal:
        return [line for box in boxes for line in [*box, Text()]]
    height = max(map(len, boxes))
    vertical = "|" if ascii_only else "│"
    expanded = []
    for box, width in zip(boxes, widths, strict=True):
        gap = Text(vertical + " " * (width - 2) + vertical, box[-1].style)
        expanded.append([*box[:-1], *[gap] * (height - len(box)), box[-1]])
    out = []
    for row in zip(*expanded, strict=True):
        joined = Text()
        for index, (text, width) in enumerate(zip(row, widths, strict=True)):
            if index:
                joined.append(" " * _WIDTH_GAP)
            joined.append(_fit(text, width, ascii_only))
        out.append(joined)
    return out


def _report(error, data, ascii_only, empty):
    if error:
        label = "STALE" if data is not None else "DOWN"
        return [_row(f"{label}  {error}", ascii_only, "yellow" if data is not None else "bright_red")]
    if data is None:
        return [_row("Source awaiting a sample", ascii_only, "dim")]
    if not data:
        return [_row(empty, ascii_only, "dim")]
    return []


def _repo_heat(activity, width, ascii_only, now):
    if activity is None:
        return [_row("Repository activity awaiting a sample", ascii_only, "dim")]
    first = int(now // 3600) - 23
    buckets = Counter(int(row.timestamp // 3600) for row in activity.commits if _number(row.timestamp))
    values = [buckets[first + hour] for hour in range(24)]
    prefix = min(12, max(7, width // 3))
    slots = min(24, max(1, width - prefix))
    heat = Text(f"{'Commits':<{prefix}}")
    heat.append(_heat(values, slots, 1, ascii_only, peak=max(1, *values))[0])
    heat.append(f"  {sum(values)}", "dim")
    rows = [heat]

    grouped = defaultdict(dict)
    names = set()
    for run in activity.workflows:
        if not _number(run.started_at):
            continue
        names.add(run.name)
        hour = int(run.started_at // 3600)
        previous = grouped[run.name].get(hour)
        if previous is None or previous.started_at < run.started_at:
            grouped[run.name][hour] = run
    for name in sorted(names):
        row = _fit(name, prefix, ascii_only)
        for hour in range(first + 24 - slots, first + 24):
            run = grouped[name].get(hour)
            glyph, style = _workflow_glyph(run, ascii_only)
            row.append(glyph, style)
        rows.append(row)
    if not names:
        rows.append(_row("No workflow runs in the last 24 hours", ascii_only, "dim"))
    return rows


def _workflow_glyph(run, ascii_only):
    if run is None:
        return ("." if ascii_only else "·"), "dim"
    if run.conclusion in _PIPELINE_FAILED:
        return ("x" if ascii_only else "■"), "bright_red"
    if run.conclusion == "success":
        return ("+" if ascii_only else "■"), "bright_green"
    if run.status in ("queued", "in_progress", "waiting", "requested", "pending"):
        return ("~" if ascii_only else "■"), "yellow"
    return ("-" if ascii_only else "■"), "dim"


def _failures(activities, patterns):
    latest = {}
    for repo, activity in activities.items():
        if patterns and not any(fnmatchcase(repo, pattern) for pattern in patterns):
            continue
        for run in activity.workflows:
            key = repo, run.name, run.branch
            if key not in latest or (latest[key].started_at or 0) < (run.started_at or 0):
                latest[key] = run
    return [
        f"{repo}  {name}  {branch or '--'}  {run.conclusion}"
        for (repo, name, branch), run in sorted(latest.items(), key=lambda item: item[0][:2])
        if run.conclusion in _PIPELINE_FAILED
    ]


def _budget_lines(budget, width, ascii_only):
    if budget is None:
        return [_row("No budget data", ascii_only, "dim")]
    out = []
    for title, used_key, limit_key in (
        ("Daily", "spent_today_usd", "daily_limit_usd"),
        ("Weekly", "spent_this_week_usd", "weekly_limit_usd"),
        ("Monthly", "spent_this_month_usd", "monthly_limit_usd"),
    ):
        spent, limit = budget.get(used_key), budget.get(limit_key)
        spent = spent if isinstance(spent, (int, float)) and not isinstance(spent, bool) else None
        limit = limit if isinstance(limit, (int, float)) and not isinstance(limit, bool) else None
        spent_label = f"${spent:.2f}" if _number(spent) else "--"
        limit_label = f"${limit:.2f}" if _number(limit) else "--"
        pct = 100 * spent / limit if _number(spent) and _number(limit) and limit > 0 else None
        out.append(_row(f"{title:<7} {spent_label} / {limit_label}", ascii_only))
        out.append(_meter(pct, max(0, width - 1), ascii_only))
    return out


def _machine_meters(hosts, inner_width, ascii_only, condensed):
    if not hosts:
        return [_row("No machines configured", ascii_only, "dim")]
    out = []
    for host in hosts:
        title = _row(_host_name(host) + "  ", ascii_only, "bold")
        title.append(_state_label(host.status(), ascii_only))
        out.append(title)
        cpu, memory = host.value("cpu.percent"), host.value("memory.percent")
        line = _row(f"CPU {_percent(cpu):>4} ", ascii_only, "bright_cyan")
        left = max(0, inner_width // 2 - line.cell_len - 1)
        line.append(_meter(cpu, left, ascii_only))
        line.append(_row(f"  MEM {_percent(memory):>4} ", ascii_only, "yellow"))
        line.append(_meter(memory, inner_width - line.cell_len, ascii_only))
        out.append(line)
        if not condensed:
            out.append(_row(
                f"TX {_bytes(host.value('net.tx_bytes_sec'), rate=True, compact=True)}   "
                f"RX {_bytes(host.value('net.rx_bytes_sec'), rate=True, compact=True)}",
                ascii_only, "bright_green",
            ))
    return out


def _workload_panel(host, width, ascii_only, limit):
    workloads = host.sample.workloads if host.sample else None
    processes = _is_proc(workloads, host.source)
    name = "PROC" if processes else "POD"
    rows = []
    if workloads is None:
        rows.append(_row("Workload metrics unavailable", ascii_only, "dim"))
    elif not workloads:
        rows.append(_row("No workloads", ascii_only, "dim"))
    else:
        for item in workloads[:limit]:
            if processes:
                text = f"{str(item.pid if item.pid is not None else '--'):>6} {_percent(item.cpu):>4} {item.name}"
            else:
                text = f"{item.group:<9.9} {item.name}"
            rows.append(_row(text, ascii_only))
        if len(workloads) > limit:
            rows.append(_row(f"+{len(workloads) - limit} more", ascii_only, "dim"))
    size = "--" if workloads is None else str(len(workloads))
    return _box(f"{host.title} {name} ({size})", rows, width, ascii_only, "cyan")


def swarm_view(hosts, *, width, height, ascii_only, activities=None, budget=None,
               repo_index=0, replay=False, now=None, errors=None, watch_patterns=()):
    if replay:
        activities = activities or _REPLAY_ACTIVITY
        budget = _REPLAY_BUDGET if budget is None else budget
        now = _REPLAY_TIME
    now = time.time() if now is None else now
    source = activities
    activities = activities or {}
    errors = errors or {}
    out = [_row("Swarm   REPLAY", ascii_only, "green")] if replay else []
    failures = _failures(activities, watch_patterns)
    if failures:
        out.extend(_box("Pipeline failures", [_row(line, ascii_only, "bright_red") for line in failures[:4]],
                        width, ascii_only, "bright_red"))

    widths, horizontal = _columns(width, 3)
    names = tuple(activities)
    repo = names[repo_index % len(names)] if names else None
    repo_lines = _report(errors.get("github"), source, ascii_only, "No monitored repositories")
    if repo:
        repo_lines.append(_row(repo, ascii_only, "bold"))
        repo_lines.extend(_repo_heat(activities[repo], widths[1] - 2, ascii_only, now))
    budget_lines = _report(errors.get("budget"), budget, ascii_only, "No budget data") if errors.get("budget") else []
    budget_lines.extend(_budget_lines(budget, widths[2] - 2, ascii_only))
    top = (
        _box("Machines", _machine_meters(hosts, widths[0] - 2, ascii_only, height < 28),
             widths[0], ascii_only, "bright_green"),
        _box("Repo Status", repo_lines, widths[1], ascii_only, "cyan"),
        _box("Budget", budget_lines, widths[2], ascii_only, "yellow"),
    )
    out.extend(_grid(top, widths, horizontal, ascii_only))

    limit = min(12, max(2, height // 2 - 5))
    for start in range(0, len(hosts), 3):
        group = hosts[start:start + 3]
        panels = tuple(_workload_panel(host, widths[index], ascii_only, limit) for index, host in enumerate(group))
        out.extend(_grid(panels, widths[:len(group)], horizontal, ascii_only))
    return _lines(out)


def filtered_repositories(repositories, search, *, replay=False):
    if replay and repositories is None:
        repositories = _REPLAY_REPOS
    words = search.casefold().split()
    return tuple(
        repo for repo in repositories or ()
        if all(word in f"{repo.name} {repo.description or ''}".casefold() for word in words)
    )


def _github_repos(repositories, activities, repo_index, search, errors, width, ascii_only, now, show_detail):
    filtered = filtered_repositories(repositories, search)
    repo = filtered[repo_index % len(filtered)] if filtered else None
    lines = _report(errors.get("repositories"), repositories, ascii_only, "No repositories")
    if search:
        lines.append(_row(f"Filter  {search}", ascii_only, "yellow"))
    if repo:
        current = repo_index % len(filtered)
        first = max(0, min(current - 1, len(filtered) - 3))
        for index, candidate in enumerate(filtered[first:first + 3], first):
            row = _row(
                f"{'>' if index == current else ' '} {candidate.name}   {_count(candidate.open_issues)} open",
                ascii_only, "bold green" if index == current else "",
            )
            row.stylize(Style.from_meta({"@click": f"app.select_repo({index})"}))
            lines.append(row)
        if len(filtered) > 3:
            lines.append(_row(f"{current + 1}/{len(filtered)}  Up/Down select", ascii_only, "dim"))
    elif repositories and search:
        lines.append(_row("No repositories match the filter", ascii_only, "dim"))
    out = _box("Repositories  / search", lines, width, ascii_only, "cyan")
    if repo is None or not show_detail:
        return out
    widths, horizontal = _columns(width, 2)
    detail = [_row(repo.name, ascii_only, "bold")]
    if repo.description:
        detail.append(_row(repo.description, ascii_only))
    detail.extend((
        _row(f"Branch  {repo.default_branch or '--'}", ascii_only),
        _row(f"Issues  {_count(repo.open_issues)} open", ascii_only),
        _row(f"Updated {_stamp(repo.updated_at, date=True)}", ascii_only, "dim"),
    ))
    if repo.url:
        detail.append(_row(repo.url, ascii_only, "cyan"))
    error = errors.get(f"activity:{repo.name}") or errors.get(f"repo:{repo.name}")
    status = _report(error, activities.get(repo.name), ascii_only, "") if error else []
    status.extend(_repo_heat(activities.get(repo.name), widths[1] - 2, ascii_only, now))
    out.extend(_grid((
        _box("Detail", detail, widths[0], ascii_only, "white"),
        _box("Repo Status", status, widths[1], ascii_only, "cyan"),
    ), widths, horizontal, ascii_only))
    return out


def _github_dashboard(activities, width, ascii_only, errors):
    lines = _report(errors.get("dashboard"), activities, ascii_only, "No monitored activity")
    entries = []
    for repo, activity in (activities or {}).items():
        entries.extend((row.started_at, repo, row.name, row.conclusion or row.status or "--", row)
                       for row in activity.workflows)
        entries.extend((row.timestamp, repo, row.title, "", None) for row in activity.commits)
    for stamp, repo, name, detail, run in sorted(entries, key=lambda item: item[0] or 0, reverse=True)[:50]:
        glyph, color = _workflow_glyph(run, ascii_only) if run else (">", "bright_green")
        line = _row(f"[{glyph}] {_stamp(stamp)}  ", ascii_only, color)
        display_repo = repo.rsplit("/", 1)[-1] if width < 60 else repo
        line.append(_row(display_repo + "  ", ascii_only, "bold"))
        line.append(_row(name + (f"  {detail}" if detail else ""), ascii_only))
        lines.append(line)
    if not lines:
        lines.append(_row("No recent commits or workflow runs", ascii_only, "dim"))
    return lines


def _github_notifications(notifications, ascii_only, error):
    lines = _report(error, notifications, ascii_only, "No unread notifications")
    for note in notifications or ():
        mark = ("*" if ascii_only else "●") if note.unread else " "
        line = _row(f"{mark} {_stamp(note.updated_at)}  ", ascii_only, "cyan" if note.unread else "dim")
        line.append(_row(note.title, ascii_only, "bold"))
        line.append(_row(f"  {note.repository}", ascii_only))
        if note.reason:
            line.append(_row(f"  [{note.reason}]", ascii_only, "dim"))
        lines.append(line)
    return lines


def github_view(group, *, width, height, ascii_only, repositories=None, notifications=None,
                activities=None, repo_index=0, search="", replay=False, now=None, errors=None,
                repo_detail=True):
    if replay:
        repositories = _REPLAY_REPOS if repositories is None else repositories
        notifications = _REPLAY_NOTIFICATIONS if notifications is None else notifications
        activities = activities or _REPLAY_ACTIVITY
        now = _REPLAY_TIME
    errors = errors or {}
    now = time.time() if now is None else now
    present = [_row("GitHub   REPLAY", ascii_only, "green")] if replay else []
    if group == "Repos":
        present.extend(_github_repos(repositories, activities or {}, repo_index, search, errors,
                                     width, ascii_only, now, repo_detail))
    elif group == "Notifs":
        rows = _github_notifications(notifications, ascii_only, errors.get("notifications"))
        present.extend(_box("Notifications", rows, width, ascii_only, "cyan"))
    else:
        present.extend(_box("Dashboard", _github_dashboard(activities, width, ascii_only, errors),
                            width, ascii_only, "cyan"))
    return _lines(present)


def _infra_nats(snapshot, protocol_state, error, width, ascii_only, now, stale_after):
    rows = _report(error, snapshot, ascii_only, "No NATS stats")
    if protocol_state:
        row = _row("Events  ", ascii_only)
        row.append(_state_label("live" if protocol_state == "message" else protocol_state, ascii_only))
        rows.append(row)
    if snapshot is not None:
        if not error and now - snapshot.timestamp > stale_after:
            rows.append(_row("STALE  Last NATS HTTP sample " + _stamp(snapshot.timestamp), ascii_only, "yellow"))
        rows.extend((
            _row(f"Version  {snapshot.version or '--'}    Connections  {_count(snapshot.connections)}"
                 f"    Subscriptions  {_count(snapshot.subscriptions)}", ascii_only),
            _row(f"Messages in  {_count(snapshot.in_msgs)}    out  {_count(snapshot.out_msgs)}", ascii_only),
            _row(f"JetStream  {_count(snapshot.streams)} streams    {_count(snapshot.consumers)} consumers"
                 f"    {_count(snapshot.messages)} messages", ascii_only),
        ))
        rows.extend(_row(warning, ascii_only, "yellow") for warning in snapshot.warnings)
    return _box("NATS", rows, width, ascii_only, "cyan")


def _infra_cluster(cluster, error, namespaces, ascii_only, now, stale_after):
    rows = _report(error, cluster, ascii_only, "No Kubernetes metrics")
    if cluster is None:
        return rows
    if not error and cluster.timestamp is None:
        rows.append(_row("Kubernetes scrape timestamp unavailable", ascii_only, "dim"))
    elif not error and now - cluster.timestamp > stale_after:
        rows.append(_row("STALE  Last Kubernetes scrape " + _stamp(cluster.timestamp), ascii_only, "yellow"))
    if namespaces:
        for namespace in cluster.namespaces:
            rows.append(_row(f"{namespace.name:<24} {_count(namespace.pods)} pods", ascii_only))
        if not cluster.namespaces:
            rows.append(_row("No namespace pod counts", ascii_only, "dim"))
        if cluster.restarts:
            rows.extend((Text(), _row("Pod restarts", ascii_only, "yellow")))
            for pod in cluster.restarts:
                rows.append(_row(f"{pod.namespace}/{pod.name}   {_count(pod.restarts)}", ascii_only, "yellow"))
    else:
        for node in cluster.nodes:
            row = _row(f"{node.name:<24} ", ascii_only)
            row.append(_state_label("READY" if node.ready else "NOT READY", ascii_only))
            rows.append(row)
        if not cluster.nodes:
            rows.append(_row("No node readiness series", ascii_only, "dim"))
    return rows


def infra_view(*, width, height, ascii_only, nats=None, cluster=None, targets=None, nats_state=None,
               errors=None, replay=False, now=None, stale_after=120):
    if replay:
        nats = _REPLAY_NATS if nats is None else nats
        cluster = _REPLAY_CLUSTER if cluster is None else cluster
        targets = _REPLAY_TARGETS if targets is None else targets
        nats_state = "replay"
        now = _REPLAY_TIME
    now = time.time() if now is None else now
    errors = errors or {}
    out = [_row("Infra   REPLAY", ascii_only, "green")] if replay else []
    out.extend(_infra_nats(nats, nats_state, errors.get("nats"), width, ascii_only, now, stale_after))
    widths, horizontal = _columns(width, 2)
    nodes = _infra_cluster(cluster, errors.get("kubernetes"), False, ascii_only, now, stale_after)
    namespaces = _infra_cluster(cluster, errors.get("kubernetes"), True, ascii_only, now, stale_after)
    nodes.extend((Text(), _row("Prometheus targets", ascii_only, "bold cyan")))
    nodes.extend(_report(errors.get("prometheus"), targets, ascii_only, "No active scrape targets"))
    for target in targets or ():
        state = target.health
        if str(state).lower() == "up" and _number(target.last_scrape) and now - target.last_scrape > stale_after:
            state = "stale"
        row = _row(f"{target.job}  {target.instance}  ", ascii_only)
        row.append(_state_label(state, ascii_only))
        if target.error:
            row.append(_row(f"  {target.error}", ascii_only, "yellow"))
        nodes.append(row)
    out.extend(_grid((
        _box("Kubernetes Cluster", nodes, widths[0], ascii_only, "blue"),
        _box("Namespaces", namespaces, widths[1], ascii_only, "blue"),
    ), widths, horizontal, ascii_only))
    return _lines(out)


def _panel_number(value, unit):
    if not _number(value):
        return "--"
    if unit == "percentunit":
        return _percent(100 * value, digits=1)
    if unit in ("percent", "%"):
        return _percent(value, digits=1)
    if unit in ("bytes", "decbytes", "binbytes"):
        return _bytes(value)
    if unit in ("Bps", "bytes/sec"):
        return _bytes(value, rate=True)
    return f"{value:,.4g}" + (f" {unit}" if unit and unit not in ("none", "short") else "")


def _panel_label(labels):
    if "instance" in labels:
        return labels["instance"]
    if not labels:
        return "Value"
    return "  ".join(f"{key}={value}" for key, value in sorted(labels.items()) if key != "__name__") or labels["__name__"]


def _panel_rows(panel, values, history, error, width, ascii_only):
    rows = _report(error, values, ascii_only, "No current series")
    unit = panel.get("unit")
    kind = panel.get("kind", "number")
    if values is None:
        return rows
    if kind in ("sparkline", "timeseries", "graph") and history:
        # The panel's first series supplies the compact history under its value.
        peak = max(1, max((abs(value) for value in history if _number(value)), default=0))
        rows.extend(_heat(history, width, 2, ascii_only, peak=peak))
    for row in values[:8]:
        label = _panel_label(row.labels)
        value = _panel_number(row.value, unit)
        line = _row(f"{label}  {value}", ascii_only, "bold")
        if kind == "gauge":
            bound = panel.get("max", 1 if unit == "percentunit" else 100)
            if isinstance(bound, (int, float)) and _number(bound) and bound > 0:
                line.append("  ")
                line.append(_meter(100 * row.value / bound, width - line.cell_len, ascii_only))
        rows.append(line)
    if len(values) > 8:
        rows.append(_row(f"+{len(values) - 8} more series", ascii_only, "dim"))
    return rows


def grafana_view(tab, *, width, height, ascii_only, series=None, histories=None, errors=None):
    panels = tab.get("panels", ())
    series, histories, errors = series or {}, histories or {}, errors or {}
    widths, horizontal = _columns(width, 2, minimum=33)
    out = [_row(tab.get("title", "Grafana"), ascii_only, "bold cyan")]
    if not panels:
        return _lines([*out, _row("No Prometheus panels configured", ascii_only, "dim")])
    for start in range(0, len(panels), 2):
        boxes = []
        for offset, panel in enumerate(panels[start:start + 2]):
            index = start + offset
            rows = _panel_rows(panel, series.get(index), histories.get(index), errors.get(index),
                               widths[offset] - 2, ascii_only)
            boxes.append(_box(panel["title"], rows, widths[offset], ascii_only, "cyan"))
        out.extend(_grid(tuple(boxes), widths[:len(boxes)], horizontal, ascii_only))
    return _lines(out)


_REPLAY_REPOS = (
    Repository("hartsock/gilabot", "Swarm agents and the original console", "main",
               _REPLAY_TIME - 600, "https://github.com/hartsock/gilabot", 3),
    Repository("Gilamonster-Foundation/monitor-agent", "Local-first systems monitoring", "main",
               _REPLAY_TIME - 1500, "https://github.com/Gilamonster-Foundation/monitor-agent", 1),
)
_REPLAY_ACTIVITY = {
    repo.name: RepoActivity(
        tuple(Commit(title, None, _REPLAY_TIME - (index * 1799 + offset * 1500)) for index, title in enumerate((
            "Refresh host metrics", "Add dashboard fixtures", "Update terminal snapshots", "Validate local setup",
            "Pin the Python build", "Refresh collector configuration", "Keep stable target labels",
        ))),
        tuple(WorkflowRun(
            title, "main", "completed", result, _REPLAY_TIME - (index * 22000 + offset * 1500), None,
        ) for index, (title, result) in enumerate((
            ("Python", "failure" if not offset else "success"),
            ("Rust", "success"), ("Python", "success"), ("Rust", "success"),
            ("Packaging", "success"),
        ))),
    )
    for offset, repo in enumerate(_REPLAY_REPOS)
}
_REPLAY_NOTIFICATIONS = (
    Notification("Python workflow needs attention", _REPLAY_REPOS[0].name, "ci_activity", True, _REPLAY_TIME - 400),
    Notification("Dashboard parity review", _REPLAY_REPOS[1].name, "review_requested", True, _REPLAY_TIME - 900),
)
_REPLAY_BUDGET = {
    "spent_today_usd": 4.54, "daily_limit_usd": 10,
    "spent_this_week_usd": 27.11, "weekly_limit_usd": 50,
    "spent_this_month_usd": 74.32, "monthly_limit_usd": 200,
}
_REPLAY_NATS = NatsSnapshot(_REPLAY_TIME, "2.10", 14, 27, 97032, 120300, 3, 6, 219)
_REPLAY_CLUSTER = KubernetesSnapshot(
    _REPLAY_TIME,
    tuple(ClusterNode(name, True) for name in ("nuc", "nuc2", "dgx1", "macmini-vm")),
    (NamespacePods("agentic", 58), NamespacePods("arc-runners", 36),
     NamespacePods("audio-ai", 5), NamespacePods("kube-system", 4)),
    (PodRestart("agentic", "ctx-codex-001-0", 1),),
)
_REPLAY_TARGETS = tuple(
    ScrapeTarget("node-exporter", name + ":9100", "up", _REPLAY_TIME, None, {})
    for name in ("gnuc", "nuc", "nuc2", "dgx1", "macmini-vm")
)
