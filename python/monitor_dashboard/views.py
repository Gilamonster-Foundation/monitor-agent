"""Terminal-sized metric views shared by Local and Metrics."""

from itertools import groupby
from math import isfinite

from rich.cells import cell_len
from rich.style import Style
from rich.text import Text

from .model import Host, Workload


_STATE_STYLE = {
    "LIVE": "bright_green",
    "REPLAY": "green",
    "WAITING": "dim",
    "UNAVAILABLE": "yellow",
    "STALE": "yellow",
    "DOWN": "bright_red",
}
_CPU = "bright_cyan"
_MEMORY = "yellow"
_NETWORK = "bright_green"
_GPU = "magenta"
_WORKLOADS = "white"
DEFAULT_NETWORK_CAPACITY = 125_000_000


def portrait_view(state, *, art, attention, ascii_only, height):
    """Keep the original 16-column character frame in either glyph set."""
    fallback = [r" ( •ᴗ• )", " /|   |\\", "\\ |   | \\", "   d   b"]
    face = art.splitlines() if ascii_only else fallback
    inner_height = height - 2
    if attention and inner_height > 4:
        face.append("")
        face.append(f"Hmm? {attention}")
    while len(face) < inner_height:
        face.append("")
    color = "yellow" if state == "think" else "cyan" if state == "listen" else "green"
    return _lines(_box(f"Monty {state}", [Text(line) for line in face[:inner_height]], 14, ascii_only, color))


def _display(value: str, ascii_only: bool) -> str:
    """Only print visible text, even when an exporter supplied the label."""
    text = "".join(char if char.isprintable() else " " for char in value)
    return text.encode("ascii", errors="replace").decode("ascii") if ascii_only else text


def _fit(text: str | Text, width: int, ascii_only: bool, *, pad: bool = True) -> Text:
    width = max(0, width)
    row = text.copy() if isinstance(text, Text) else Text(_display(text, ascii_only))
    row.truncate(width, overflow="crop", pad=pad)
    return row


def _box(title: str, lines: list[Text], width: int, ascii_only: bool, style: str) -> list[Text]:
    if width < 4:
        return [_fit(title, width, ascii_only)]
    left, upper_right, lower_left, lower_right, horizontal, vertical = (
        "++++-|" if ascii_only else "┌┐└┘─│"
    )
    label = _fit(f" {title} ", width - 2, ascii_only, pad=False)
    label.stylize(Style.parse(style) + Style(bold=True))
    top = Text(left, style)
    top.append(label)
    top.append(horizontal * (width - cell_len(label.plain) - 2) + upper_right, style)
    framed = [top]
    for line in lines:
        body = Text(vertical, style)
        body.append(_fit(line, width - 2, ascii_only))
        body.append(vertical, style)
        framed.append(body)
    framed.append(Text(lower_left + horizontal * (width - 2) + lower_right, style))
    return framed


def _lines(rendered: list[Text]) -> Text:
    return Text("\n", no_wrap=True, overflow="crop").join(rendered)


def _number(value) -> bool:
    return value is not None and isfinite(value)


def _percent(value, *, digits=0) -> str:
    return f"{value:.{digits}f}%" if _number(value) else "--"


def _bytes(value, *, rate=False, compact=False) -> str:
    if not _number(value):
        return "--"
    unit, magnitude = "B", value
    scale = 1000 if rate else 1024
    if compact:
        units = ("K", "M", "G", "T")
    else:
        units = ("kB", "MB", "GB", "TB") if rate else ("KiB", "MiB", "GiB", "TiB")
    for unit_label in units:
        if abs(magnitude) < scale:
            break
        unit, magnitude = unit_label, magnitude / scale
    digits = 1 if abs(magnitude) < 100 and magnitude != round(magnitude) else 0
    return f"{magnitude:.{digits}f}{unit}" + ("/s" if rate else "")


def _heat_color(fraction: float) -> str:
    if fraction >= 0.90:
        return "bright_red"
    if fraction >= 0.70:
        return "yellow"
    return "bright_green"


def _meter(value, width: int, ascii_only: bool) -> Text:
    width = max(0, width)
    if not _number(value):
        return Text(" " * width)
    full, remaining = "#." if ascii_only else "█░"
    fraction = min(1.0, max(0.0, value / 100))
    filled = round(width * fraction)
    meter = Text(full * filled, _heat_color(fraction))
    meter.append(remaining * (width - filled), "dim")
    return meter


def _heat(values, width, height, ascii_only, *, peak=100, color_peak=None, inverted=False) -> list[Text]:
    if width <= 0 or height <= 0:
        return [Text() for _ in range(height)]
    recent = list(values)[-width:]
    samples = [None] * (width - len(recent)) + recent
    scale = ".+#" if ascii_only else "░▒█"
    all_rows = []
    levels = range(height) if inverted else range(height - 1, -1, -1)
    for level in levels:
        glyphs = []
        for value in samples:
            if not _number(value):
                glyphs.append((" ", ""))
                continue
            fraction = min(1.0, max(0.0, value / peak))
            layer = fraction * height - level
            if layer <= 0:
                glyphs.append((" ", ""))
            else:
                utilization = value / color_peak if color_peak is not None else fraction
                glyphs.append((scale[min(2, int(layer * 3))], _heat_color(utilization)))
        row = Text()
        for style, group in groupby(glyphs, key=lambda item: item[1]):
            row.append("".join(glyph for glyph, _ in group), style)
        all_rows.append(row)
    return all_rows


def _net_peak(host: Host) -> float:
    values = (
        value
        for key in ("net.tx_bytes_sec", "net.rx_bytes_sec")
        for value in host.histories.get(key, ())
        if _number(value)
    )
    return max(1, max(values, default=1))


def _host_name(host: Host) -> str:
    return f"Local ({host.title})" if host.source == "local" else host.title


def _is_proc(workloads: tuple[Workload, ...] | None, source: str) -> bool:
    return source == "local" or bool(workloads and workloads[0].pid is not None)


def _sort_workloads(workloads, sort_by, process_filter, username):
    if process_filter == "mine" and username:
        workloads = (item for item in workloads if item.group == username)
    field = "memory" if sort_by == "memory" else "cpu"

    def order(item):
        metric = getattr(item, field)
        return (-metric if _number(metric) else float("inf"), item.name.casefold())

    return sorted(workloads, key=order)


def _workload_title(host: Host, workloads, *, summary=False) -> str:
    is_proc = _is_proc(host.sample.workloads if host.sample else None, host.source)
    if summary:
        label = "PROC" if is_proc else "POD"
    else:
        label = "Processes" if is_proc else "Pods"
    return f"{label} ({len(workloads) if workloads is not None else '--'})"


def _usage_line(label, value, width, ascii_only):
    line = Text(f"{label:>8} {_percent(value, digits=1):>6} ")
    line.append(_meter(value, width - line.cell_len, ascii_only))
    return line


def _rate_lines(host: Host, width: int, ascii_only: bool, network_capacity) -> list[Text]:
    out = []
    peak = _net_peak(host)
    for label, key in (("TX", "net.tx_bytes_sec"), ("RX", "net.rx_bytes_sec")):
        line = Text(f"{label} {_bytes(host.value(key), rate=True):>12} ", _NETWORK)
        line.append(_heat(host.histories.get(key, ()), width - line.cell_len, 1, ascii_only,
                          peak=peak, color_peak=network_capacity)[0])
        out.append(line)
    return out


def _local_metric(host: Host, panel: str, width: int, ascii_only: bool, network_capacity):
    sample = host.sample
    if panel == "cpu":
        label = f"CPU {_percent(host.value('cpu.percent'), digits=1)}"
        temperature = host.value("cpu.temperature_c")
        if _number(temperature):
            label += f"  {temperature:.0f}C"
        graph = _heat(host.histories.get("cpu.percent", ()), width, 2, ascii_only)
        cores = [
            _usage_line(f"Core {core}", value, width, ascii_only)
            for core, value in sample.cores.items()
        ]
        return label, graph + cores, _CPU
    if panel == "memory":
        used = _bytes(host.value("memory.used_bytes"))
        total = _bytes(host.value("memory.total_bytes"))
        swap_used = _bytes(host.value("swap.used_bytes"))
        swap_total = _bytes(host.value("swap.total_bytes"))
        return "Memory / swap", [
            _usage_line("RAM", host.value("memory.percent"), width, ascii_only),
            Text(f" RAM  {used} / {total}"),
            Text(f" Swap {swap_used} / {swap_total}"),
        ], _MEMORY
    if panel == "disks":
        disks = [
            Text(_display(f"{disk.mount}  {_percent(disk.used_pct, digits=1)} used   "
                          f"{_bytes(disk.free_bytes)} / {_bytes(disk.total_bytes)} free", ascii_only))
            for disk in sample.disks
        ]
        read = _bytes(host.value("disk.read_bytes_sec"), rate=True)
        write = _bytes(host.value("disk.write_bytes_sec"), rate=True)
        disks.append(Text(f"IO read {read}  write {write}"))
        return "Disks", disks, _MEMORY
    if panel == "network":
        return "Network", _rate_lines(host, width, ascii_only, network_capacity), _NETWORK
    if panel == "gpu":
        gpus = [
            Text(_display(f"{gpu.name}  {_percent(gpu.util_pct)}   "
                          f"VRAM {_bytes(gpu.memory_used_bytes)} / {_bytes(gpu.memory_total_bytes)}"
                          + (f"   {gpu.temperature_c:.0f}C" if _number(gpu.temperature_c) else ""), ascii_only))
            for gpu in sample.gpus
        ]
        return "GPU", gpus or [Text("GPU metrics unavailable", "dim")], _GPU
    return None


def _detail_workloads(host: Host, width, ascii_only, sort_by, process_filter, username):
    workloads = host.sample.workloads
    if workloads is None:
        return _box(_workload_title(host, None), [Text("Workload data unavailable", "dim")],
                    width, ascii_only, _WORKLOADS)
    visible = _sort_workloads(workloads, sort_by, process_filter, username)
    if _is_proc(workloads, host.source):
        header = Text(f"{'PID':>6} {'CPU':>7} {'MEM':>7} NAME", "bold")
        lines = [
            Text(_display(f"{str(item.pid) if item.pid is not None else '--':>6} "
                          f"{_percent(item.cpu, digits=1):>7} {_percent(item.memory, digits=1):>7} {item.name}",
                          ascii_only))
            for item in visible
        ]
    else:
        header = Text("NAMESPACE    STATUS        NAME", "bold")
        lines = [
            Text(_display(f"{item.group:<12.12} {item.status or '--':<13.13} {item.name}", ascii_only))
            for item in visible
        ]
    return _box(_workload_title(host, visible), [header, *lines], width, ascii_only, _WORKLOADS)


def local_view(
    host: Host, *, panels, width: int, height: int, ascii_only: bool,
    sort_by: str = "cpu", process_filter: str = "all", username: str | None = None,
    network_capacity: float = DEFAULT_NETWORK_CAPACITY,
) -> Text:
    """Render a scrollable live or replay host detail using the same panel set."""
    panels = tuple(panels)
    status = host.status()
    heading = Text(_display(f"{_host_name(host)}  {status}  {host.clock()}", ascii_only),
                   _STATE_STYLE[status] + " bold")
    page = [_fit(heading, width, ascii_only, pad=False)]
    detail = (
        host.error
        or ("; ".join(host.sample.warnings) if host.sample else "Waiting for the first sample")
    )
    if detail:
        page.append(_fit(Text(_display(detail, ascii_only), "yellow"), width, ascii_only, pad=False))
    if host.sample is None:
        return _lines(page)

    side_by_side = (
        width >= 72 and height >= 8 and "processes" in panels
        and any(panel != "processes" for panel in panels)
    )
    left_width = width // 2 if side_by_side else width
    left, right = [], []
    for panel in panels:
        if panel == "processes":
            workload_width = width - left_width if side_by_side else width
            workload = _detail_workloads(host, workload_width, ascii_only, sort_by, process_filter, username)
            (right if side_by_side else left).extend(workload)
        else:
            metric = _local_metric(host, panel, left_width - 2, ascii_only, network_capacity)
            if metric is not None:
                title, data, tint = metric
                left.extend(_box(title, data, left_width, ascii_only, tint))
    if side_by_side:
        for index in range(max(len(left), len(right))):
            row = left[index].copy() if index < len(left) else Text(" " * left_width)
            if index < len(right):
                row.append(right[index])
            page.append(row)
    else:
        page.extend(left)
    return _lines(page)


def _summary_header(hosts, width, ascii_only, volume, disk_warning):
    row = Text(f"Vol {volume if volume is not None else '--'}" + ("%" if volume is not None else ""))
    disks = [(host, host.value("disk.used_pct")) for host in hosts]
    measured = [(host, value) for host, value in disks if _number(value)]
    if measured:
        host, percent = max(measured, key=lambda item: item[1])
        warning = percent >= disk_warning
        style = _heat_color(percent / 100) if not warning else "bold bright_red"
        row.append(_display(f"   disk {host.title} {_percent(percent)}", ascii_only), style)
    return _fit(row, width, ascii_only, pad=False)


def _summary_workloads(host, height, ascii_only):
    workloads = host.sample.workloads if host.sample else None
    rows = []
    if workloads:
        items = _sort_workloads(workloads, "cpu", "all", None) if _is_proc(workloads, host.source) else workloads
        for item in items[:height]:
            prefix = (
                f"{_percent(item.cpu, digits=1):>5} {_percent(item.memory, digits=1):>5} "
                if item.pid is not None else f"{item.group:<9.9} "
            )
            rows.append(Text(_display(prefix + item.name, ascii_only)))
    rows.extend(Text() for _ in range(height - len(rows)))
    return _workload_title(host, workloads, summary=True), rows


def _expanded(host: Host, width, graph_rows, ascii_only, network_capacity):
    has_gpu = bool(host.sample and host.sample.gpus)
    columns = 5 if has_gpu else 4
    widths = [(width - 2) // columns] * columns
    widths[-1] += width - 2 - sum(widths)
    chart_rows = graph_rows - 2
    cpu = host.value("cpu.percent")
    temperature = host.value("cpu.temperature_c")
    cpu_label = f"CPU {_percent(cpu)}" + (f" {temperature:.0f}C" if _number(temperature) else "")
    memory = host.value("memory.percent")
    used, total = host.value("memory.used_bytes"), host.value("memory.total_bytes")
    mem_label = f"MEM {_percent(memory)} {_bytes(used, compact=True)}/{_bytes(total, compact=True)}"
    peak = _net_peak(host)
    tx = _bytes(host.value("net.tx_bytes_sec"), rate=True, compact=True)
    rx = _bytes(host.value("net.rx_bytes_sec"), rate=True, compact=True)
    top = (chart_rows + 1) // 2
    bottom = chart_rows - top
    net_width = widths[2] - 2
    net = (
        _heat(host.histories.get("net.tx_bytes_sec", ()), net_width, top, ascii_only,
              peak=peak, color_peak=network_capacity)
        + _heat(host.histories.get("net.rx_bytes_sec", ()), net_width, bottom, ascii_only,
                peak=peak, color_peak=network_capacity, inverted=True)
    )
    tables = [
        _box(cpu_label, _heat(host.histories.get("cpu.percent", ()), widths[0] - 2, chart_rows, ascii_only),
             widths[0], ascii_only, _CPU),
        _box(mem_label, _heat(host.histories.get("memory.percent", ()), widths[1] - 2, chart_rows, ascii_only),
             widths[1], ascii_only, _MEMORY),
        _box(f"NET TX:{tx} RX:{rx}", net, widths[2], ascii_only, _NETWORK),
    ]
    if has_gpu:
        gpu = host.sample.gpus[0]
        gpu_temp = f" {gpu.temperature_c:.0f}C" if _number(gpu.temperature_c) else ""
        gpu_rows = (
            _heat(host.histories.get("gpu.util_pct", ()), widths[3] - 2, top, ascii_only)
            + _heat(host.histories.get("gpu.memory_pct", ()), widths[3] - 2, bottom, ascii_only, inverted=True)
        )
        tables.append(_box(f"GPU {_percent(gpu.util_pct)}{gpu_temp}", gpu_rows, widths[3], ascii_only, _GPU))
    jobs, job_rows = _summary_workloads(host, chart_rows, ascii_only)
    tables.append(_box(jobs, job_rows, widths[-1], ascii_only, _WORKLOADS))
    inside = [Text().join(line) for line in zip(*tables, strict=True)]
    state = host.status()
    title = f"{_host_name(host)} {host.clock()} {state} | CPU:{_percent(cpu)} | MEM:{_percent(memory)} | TX:{tx} RX:{rx}"
    return _box(title, inside, width, ascii_only, _STATE_STYLE[state])


def _compact(host: Host, width: int, ascii_only: bool, detailed: bool) -> list[Text]:
    state = host.status()
    cpu, memory = host.value("cpu.percent"), host.value("memory.percent")
    disk = host.value("disk.used_pct")
    row = Text(_display(f"{_host_name(host)}  {host.clock()}  {state}", ascii_only), _STATE_STYLE[state] + " bold")
    row.append(f"  CPU {_percent(cpu)}", _CPU)
    row.append(f"  MEM {_percent(memory)}", _MEMORY)
    row.append(f"  Disk {_percent(disk)}", _MEMORY)
    if not detailed:
        return [_fit(row, width, ascii_only, pad=False)]
    tx = _bytes(host.value("net.tx_bytes_sec"), rate=True, compact=True)
    rx = _bytes(host.value("net.rx_bytes_sec"), rate=True, compact=True)
    tail = Text(f"  TX {tx}  RX {rx}", _NETWORK)
    if host.sample and host.sample.gpus:
        tail.append(f"  GPU {_percent(host.sample.gpus[0].util_pct)}", _GPU)
    jobs = _workload_title(host, host.sample.workloads if host.sample else None, summary=True)
    tail.append(f"  {jobs}", _WORKLOADS)
    meter_width = max(0, min(16, (width - tail.cell_len - 12) // 2))
    data = Text("  CPU ")
    data.append(_meter(cpu, meter_width, ascii_only))
    data.append("  MEM ")
    data.append(_meter(memory, meter_width, ascii_only))
    data.append(tail)
    return [_fit(row, width, ascii_only, pad=False), _fit(data, width, ascii_only, pad=False)]


def summary_view(
    hosts, *, width: int, height: int, ascii_only: bool, graph_rows: int = 4,
    volume: int | None = None, disk_warning: float = 80,
    network_capacity: float = DEFAULT_NETWORK_CAPACITY,
) -> Text:
    """Choose the largest graph layout that fits, including after a resize."""
    hosts = tuple(hosts)
    page = [_summary_header(hosts, width, ascii_only, volume, disk_warning)]
    if not hosts:
        return _lines(page + [Text("No monitored machines", "dim")])
    available_graph_rows = (height - 1) // len(hosts) - 2
    graph_rows = min(available_graph_rows, graph_rows)
    for host in hosts:
        if graph_rows >= 3 and width >= 96:
            rows = _expanded(host, width, graph_rows, ascii_only, network_capacity)
        else:
            rows = _compact(host, width, ascii_only, detailed=width >= 58)
        click = Style.from_meta({"@click": f"app.select_host({host.key!r})", "monitor_host": host.key})
        for row in rows:
            row.stylize(click)
        page.extend(rows)
    return _lines(page)
