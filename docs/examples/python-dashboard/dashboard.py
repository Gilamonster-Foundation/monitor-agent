# /// script
# requires-python = ">=3.11"
# dependencies = ["psutil==7.2.2"]
# ///
"""Interactive preview of the Python monitor dashboard."""

import argparse
import curses
import locale
import socket
import textwrap
import time
import tomllib
import unicodedata
from collections import deque
from pathlib import Path

import psutil

from chat_transport import NewtChat


TAB_LABELS = {
    "settings": "Settings",
    "metrics": "Metrics",
    "swarm": "Swarm",
    "github": "GitHub",
    "infra": "Infra",
    "local": "Local",
}


def load_config(path):
    with path.open("rb") as config_file:
        config = tomllib.load(config_file)
    dashboard = config.get("dashboard")
    if not isinstance(dashboard, dict) or not isinstance(dashboard.get("screens"), list):
        raise ValueError("dashboard.screens must list the tabs to display")
    tabs = dashboard["screens"]
    if any(not isinstance(tab, str) or tab not in TAB_LABELS for tab in tabs):
        raise ValueError("dashboard.screens contains an unknown tab")
    if len(set(tabs)) != len(tabs) or dashboard.get("start_screen") not in tabs:
        raise ValueError("dashboard.screens must be unique and include dashboard.start_screen")
    if not isinstance(config.get("chat", {}), dict):
        raise ValueError("chat must be a TOML table")
    replay_hosts = config.get("replay_hosts", [])
    if not isinstance(replay_hosts, list):
        raise ValueError("replay_hosts must be an array of tables")
    for host in replay_hosts:
        if (
            not isinstance(host, dict)
            or any(not isinstance(host.get(key), str) for key in ("name", "rx", "tx", "workloads"))
            or any(not isinstance(host.get(key), (int, float)) or not 0 <= host[key] <= 100
                   for key in ("cpu", "mem"))
        ):
            raise ValueError("replay_hosts entries require name, cpu/mem percentages, rx, tx and workloads")
    return config


def size(value):
    for suffix in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or suffix == "TiB":
            return f"{value:.1f} {suffix}"
        value /= 1024


def open_inference_setup(screen, chat):
    if chat.busy:
        return "Wait for the current reply before opening inference setup."
    curses.def_prog_mode()
    curses.endwin()
    try:
        exit_code = chat.run_setup()
        if exit_code in (-2, 130):
            return "Newt setup canceled."
        if exit_code:
            return f"Newt setup exited with status {exit_code}."
        return "Newt setup closed. Backend choices refreshed."
    except FileNotFoundError:
        return "Newt executable unavailable. Set chat.newt or install Newt on PATH."
    except OSError:
        return "Could not start Newt setup."
    except KeyboardInterrupt:
        return "Newt setup canceled."
    finally:
        curses.reset_prog_mode()
        screen.clear()
        screen.refresh()
        chat.refresh_backends()


def draw_dashboard(screen, options, config, chat):
    colors = curses.has_colors()
    if colors:
        curses.use_default_colors()
        palette = (curses.COLOR_CYAN, curses.COLOR_GREEN, curses.COLOR_YELLOW, curses.COLOR_MAGENTA, curses.COLOR_WHITE)
        for index, hue in enumerate(palette, 1):
            curses.init_pair(index, hue, -1)
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    curses.set_escdelay(100)
    screen.keypad(True)
    screen.timeout(150)
    if not options.no_mouse:
        curses.mousemask(curses.ALL_MOUSE_EVENTS | curses.REPORT_MOUSE_POSITION)
    utf8 = locale.getencoding().lower().replace("-", "") == "utf8"
    ascii_only = options.ascii or not utf8
    transcript = deque([("Monty", "Systems online. All eyes open.")], maxlen=80)
    if not chat.select(config.get("chat", {}).get("backend", "default")):
        transcript.append(("Status", "Configured chat backend unavailable. Using Newt default."))
    chat_text = ""
    chat_focus = False
    chat_scroll = 0
    tabs = config["dashboard"]["screens"]
    host = socket.gethostname()
    local_names = {host.casefold(), host.split(".", 1)[0].casefold()}
    replay_hosts = [row for row in config.get("replay_hosts", []) if row["name"].casefold() not in local_names]
    main_tab = "metrics" if options.summary else config["dashboard"]["start_screen"]
    metric_tab = "summary"
    sort_by = "cpu_percent"
    offset = 0
    hovering = False
    help_visible = False
    cpu_chart = deque(maxlen=120)
    rx_chart = deque(maxlen=120)
    tx_chart = deque(maxlen=120)
    last = psutil.net_io_counters()
    last_time = time.monotonic()
    next_sample = last_time
    psutil.cpu_percent(percpu=True)

    while True:
        now = time.monotonic()
        if now >= next_sample:
            cores = psutil.cpu_percent(percpu=True)
            cpu = sum(cores) / max(1, len(cores))
            cpu_chart.append(cpu)
            memory = psutil.virtual_memory()
            swap = psutil.swap_memory()
            disk = psutil.disk_usage("/")
            network = psutil.net_io_counters()
            elapsed = now - last_time
            rx, tx = (0, 0) if elapsed < 0.1 or network is None or last is None else (
                max(0, network.bytes_recv - last.bytes_recv) / elapsed,
                max(0, network.bytes_sent - last.bytes_sent) / elapsed,
            )
            rx_chart.append(rx)
            tx_chart.append(tx)
            last, last_time = network, now
            processes = [p.info for p in psutil.process_iter(["pid", "name", "cpu_percent", "memory_percent"])]
            sampled_at = time.strftime('%H:%M:%S')
            next_sample = now + 0.65

        reply = chat.poll()
        if reply is not None:
            transcript.append(reply)
            chat_scroll = 0

        rows, width = screen.getmaxyx()
        height = rows
        origin = 0
        screen.erase()

        def put(y, x, value, color=5, bold=False, limit=None):
            y += origin
            if not (0 <= y < rows and 0 <= x < width - 1):
                return
            value = "".join(ch if ch.isprintable() else "?" for ch in value)
            if ascii_only:
                value = value.encode("ascii", "replace").decode()
            count = width - 1 - x
            if limit is not None:
                count = min(count, limit)
            cells = 0
            for index, char in enumerate(value):
                if not unicodedata.combining(char):
                    cells += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
                if cells > count:
                    value = value[:index]
                    break
            attrs = curses.color_pair(color) if colors else 0
            if bold:
                attrs |= curses.A_BOLD
            screen.addstr(y, x, value, attrs)

        def box(y, x, cols, rows, title, color):
            tl, tr, bl, br, horizontal, vertical = "+ + + + - |".split() if ascii_only else "┌ ┐ └ ┘ ─ │".split()
            put(y, x, tl + horizontal * (cols - 2) + tr, color)
            for line in range(y + 1, y + rows - 1):
                put(line, x, vertical, color)
                put(line, x + cols - 1, vertical, color)
            put(y + rows - 1, x, bl + horizontal * (cols - 2) + br, color)
            put(y, x + 2, f" {title} ", color, True, cols - 4)

        def gauge(percent, length):
            filled = round(length * min(100, max(0, percent)) / 100)
            solid, dim = ("#", ".") if ascii_only else ("█", "░")
            return solid * filled + dim * (length - filled)

        def history(samples, length, peak):
            glyphs = ".:-=+*#@" if ascii_only else "▁▂▃▄▅▆▇█"
            return "".join(glyphs[min(len(glyphs)-1, int(v / peak * len(glyphs)))] for v in list(samples)[-length:]).rjust(length)

        header = min(10, max(4, rows - 16))
        portrait_width = 16 if width >= 60 else 12
        chat_x = portrait_width + 1
        chat_width = max(1, width - chat_x - 2)
        mood = "think" if chat.busy else "chat" if chat_focus else "idle"
        box(0, 0, portrait_width, header, f"Monty {mood}", 3 if chat.busy else 2)
        face = "o.o" if ascii_only else "•ᴗ•"
        lines = (f" ( {face} )", " /|   |\\", "\\ |   | \\", "  d   b")
        for line_number, line in enumerate(lines[:max(0, header - 2)], max(1, (header - 4)//2)):
            put(line_number, 1, line, 2)
        visible = []
        for who, message in transcript:
            for line in textwrap.wrap(f"{who}: {message}", width=chat_width):
                visible.append((line, 1 if who == "You" else 3 if who == "Status" else 2))
        if chat.busy:
            visible.append((f"Waiting for {chat.active}...", 3))
        log_rows = header - 2
        last_line = max(0, len(visible) - chat_scroll)
        for y, (line, color) in enumerate(visible[max(0, last_line - log_rows):last_line]):
            put(y, chat_x, line, color)
        chat_hint = "S Setup inference" if len(chat.choices) == 1 else "b Backend"
        put(header - 2, chat_x, f"Newt: {chat.active}   |   {chat_hint}   |   PgUp/PgDn History", 5)
        input_line = "> " + chat_text[-max(1, chat_width - 9):] + "_" if chat_focus else "Enter to chat"
        put(header - 1, chat_x, "Chat: ", 2, True)
        put(header - 1, chat_x + 6, input_line, 1 if chat_focus else 5)
        tab_positions = []
        x = 1
        for number, name in enumerate(tabs, 1):
            label = f"{number}:{TAB_LABELS[name]}"
            if name == main_tab:
                label = f"[{label}]"
            put(header, x, label, 2 if name == main_tab else 5, True)
            tab_positions.append((x, x + len(label), name))
            x += len(label)
            if number < len(tabs):
                put(header, x, "  |  ", 5)
                x += 5
        summary = main_tab == "metrics" and metric_tab == "summary"
        visible_metrics = main_tab in ("local", "metrics")
        origin = header - 1
        height = rows - origin
        if main_tab == "metrics":
            put(2, 1, "[Summary]  |   Local" if summary else " Summary   |  [Local]", 2, True)
        encoding = "ASCII" if ascii_only else "UTF-8"
        mode = "Local live + lab replay" if summary and replay_hosts else "Live local metrics"
        if visible_metrics:
            put(3, 1, f"{mode}  |  {host}  |  {encoding}  |  {sampled_at}", 5)
        sort_label = "CPU" if sort_by == "cpu_percent" else "MEM"
        process_heading = f"{'PID':>6}  {'CPU %':>6}  {'MEM %':>6}  COMMAND"

        def process_lines(available_rows):
            nonlocal offset
            ordered = sorted(processes, key=lambda proc: proc.get(sort_by) or 0, reverse=True)
            offset = min(offset, max(0, len(ordered) - available_rows))
            for proc in ordered[offset:offset + available_rows]:
                yield (
                    f"{proc['pid']:6}  {proc['cpu_percent'] or 0:6.1f}"
                    f"  {proc['memory_percent'] or 0:6.1f}  {proc['name'] or '?'}"
                )

        right_x = width
        local_row_end = 0
        if summary:
            compact_label = width < 86
            label_width = 19 if compact_label else 25
            rate_width = 11 if compact_label else 13
            title = f"{'Machine':<{label_width}}  {'Source':<6}  {'CPU':>6}  {'RAM':>6}  {'RX':>{rate_width}}  {'TX':>{rate_width}}"
            if not compact_label:
                title += "  Workloads"
            width_of_box = width - 2
            use_cards = height >= 37 and width >= 94
            if use_cards:
                put(4, 2, "Machines", 1, True)
            else:
                put(4, 2, title, 1, True)
            summary_rows = [(f"Local ({host})", "LIVE", cpu, memory.percent, size(rx) + "/s", size(tx) + "/s", f"{len(processes)} procs")]
            summary_rows.extend((row["name"], "REPLAY", row["cpu"], row["mem"], row["rx"], row["tx"], row["workloads"]) for row in replay_hosts)
            step = 5 if use_cards else 2 if height >= 8 + 2 * len(summary_rows) else 1
            for index, (name, src, cpu_pct, mem_pct, recv, sent, work) in enumerate(summary_rows):
                y = 5 + index * step
                if y >= height - 3:
                    break
                style = 2 if index == 0 else 5
                if use_cards:
                    box(y, 1, width_of_box, 4, f"{name}  |  {src}", style)
                    inner_width = width_of_box - 4
                    net_width = 35
                    column = (inner_width - net_width) // 3
                    net_x = 3 + 2 * column
                    work_x = net_x + net_width
                    put(y + 1, 3, f"CPU {cpu_pct:.1f}%", 1, True, column)
                    put(y + 1, 3 + column, f"MEM {mem_pct:.1f}%", 3, True, column)
                    put(y + 1, net_x, f"RX {recv}  TX {sent}", 2, True, net_width - 2)
                    put(y + 1, work_x, work, 4, True, column)
                    put(y + 2, 3, gauge(cpu_pct, column - 3), 1)
                    put(y + 2, 3 + column, gauge(mem_pct, column - 3), 3)
                    if index == 0:
                        plot = history(rx_chart, net_width - 3, max(1, *rx_chart))
                        put(y + 2, net_x, plot, 2)
                        put(y + 2, work_x, "Right: Local detail", 2, limit=column)
                else:
                    common = f"{name:<{label_width}.{label_width}}  {src:<6}  {cpu_pct:5.1f}%  {mem_pct:5.1f}%"
                    spans = f"  {recv:>{rate_width}}  {sent:>{rate_width}}"
                    if not compact_label:
                        spans += f"  {work}"
                    put(y, 2, common + spans, style, index == 0)
                    if index == 0 and step > 1:
                        put(y + 1, 2, "Right: Local detail", 2)
                if index == 0:
                    local_row_end = y + (3 if use_cards else step - 1)
        elif visible_metrics and width >= 64 and height >= 19:
            left = (width - 5) * 47 // 100
            right_x = left + 3
            right = width - right_x - 2
            cpu_rows = min(max(4, height - 16), len(cores) + 4)
            box(4, 1, left, cpu_rows, f"CPU  {cpu:.1f}%", 1)
            put(5, 3, history(cpu_chart, left - 6, 100), 1)
            for index, percent in enumerate(cores[:cpu_rows - 3]):
                put(6 + index, 3, f"Core {index:02d}  {gauge(percent, left - 21)}  {percent:5.1f}%", 1)
            resource_y = 4 + cpu_rows
            box(resource_y, 1, left, 5, "Memory and disk", 3)
            put(resource_y + 1, 3, f"RAM  {gauge(memory.percent, left - 29)}  {size(memory.total - memory.available)} used", 3, limit=left - 4)
            put(resource_y + 2, 3, f"Swap {size(swap.used)} / {size(swap.total)}", 3, limit=left - 4)
            put(resource_y + 3, 3, f"/    {gauge(disk.percent, left - 29)}  {size(disk.free)} free", 3, limit=left - 4)
            net_y = resource_y + 5
            box(net_y, 1, left, 4, "Network", 2)
            for line, label, chart, rate in ((1, "RX", rx_chart, rx), (2, "TX", tx_chart, tx)):
                graph = history(chart, max(8, left - 23), max(1, *rx_chart, *tx_chart))
                put(net_y + line, 3, f"{label} {graph} {size(rate)}/s", 2, limit=left - 4)
            process_rows = height - 7
            box(4, right_x, right, process_rows, f"Processes ({len(processes)})   Sort: {sort_label}", 4)
            put(5, right_x + 2, process_heading, 3 if hovering else 4, True, right - 4)
            for row, line in enumerate(process_lines(process_rows - 3), 6):
                put(row, right_x + 2, line, limit=right - 4)
        elif visible_metrics:
            put(4, 1, f"CPU {cpu:.1f}%   RAM {memory.percent:.1f}%   Disk {disk.percent:.1f}%", 1)
            put(5, 1, f"RX {size(rx)}/s   TX {size(tx)}/s   Processes {len(processes)}", 2)
            if height > 10:
                put(7, 1, f"Processes sorted by {sort_label}  (s switches between CPU and memory)", 4)
                put(8, 1, process_heading, 4, True)
                for row, line in enumerate(process_lines(height - 11), 9):
                    put(row, 1, line)
        elif main_tab == "settings":
            put(3, 1, "Newt chat backends", 1, True)
            put(4, 1, "S: setup inference   b: cycle backend   /backend NAME: choose in chat", 5)
            for row, name in enumerate(chat.choices, 6):
                if row >= height - 2:
                    break
                selected = name == chat.active
                put(row, 2, ("> " if selected else "  ") + name, 2 if selected else 5, selected)
        elif main_tab == "swarm":
            put(3, 1, "Swarm   |   Replay", 1, True)
            for row, machine in enumerate(replay_hosts, 5):
                put(row, 2, f"{machine['name']:<16} {machine['workloads']}", 5)
        else:
            put(3, 1, main_tab.title(), 1, True)
            name = "GitHub repositories" if main_tab == "github" else "NATS and Kubernetes"
            put(5, 1, f"{name}: not configured", 5)
        footer = f"Enter:chat  b:backend  1-{len(tabs)}:tabs  Left/Right:Metrics  a:glyphs  ?:help  q:quit"
        put(height - 2, 1, footer, 5)
        if help_visible:
            put(height - 1, 1, "Esc leaves chat. /backend NAME selects a backend. /clear clears the display.", 3)
        screen.refresh()

        try:
            event_key = screen.get_wch()
        except curses.error:
            continue
        key = ord(event_key) if isinstance(event_key, str) else event_key
        if key == curses.KEY_PPAGE:
            chat_scroll = min(max(0, len(visible) - 1), chat_scroll + max(1, log_rows - 1))
            continue
        if key == curses.KEY_NPAGE:
            chat_scroll = max(0, chat_scroll - max(1, log_rows - 1))
            continue
        enter = key in (curses.KEY_ENTER, 10, 13)
        if chat_focus and key != curses.KEY_MOUSE:
            if key == 27:
                chat_focus = False
            elif enter:
                prompt = chat_text.strip()
                if prompt:
                    name, _, value = prompt.partition(" ")
                    if name == "/backend":
                        if not value.strip():
                            transcript.append(("Status", "Backends: " + ", ".join(chat.choices)))
                        elif chat.select(value.strip()):
                            transcript.append(("Status", f"Newt backend: {chat.active}"))
                        else:
                            transcript.append(("Status", "Backend unavailable or a reply is in progress."))
                    elif name == "/clear":
                        transcript.clear()
                    elif not chat.busy:
                        transcript.append(("You", prompt))
                        chat.submit(prompt)
                    else:
                        continue
                    chat_scroll = 0
                    chat_text = ""
            elif key in (curses.KEY_BACKSPACE, 8, 127):
                chat_text = chat_text[:-1]
            elif isinstance(event_key, str) and event_key.isprintable() and len(chat_text) < 8000:
                chat_text += event_key
                screen.timeout(0)
                try:
                    for _ in range(128):
                        following = screen.get_wch()
                        if isinstance(following, str) and following.isprintable():
                            chat_text += following
                        else:
                            if isinstance(following, str):
                                curses.unget_wch(following)
                            else:
                                curses.ungetch(following)
                            break
                except curses.error:
                    pass
                finally:
                    screen.timeout(150)
                chat_text = chat_text[:8000]
            continue
        if enter:
            chat_focus = True
            continue
        if key in (ord("q"), 3):
            return
        if ord("1") <= key < ord("1") + len(tabs):
            main_tab = tabs[key - ord("1")]
            chat_focus = False
        if key == ord("S"):
            transcript.append(("Status", open_inference_setup(screen, chat)))
            chat_scroll = 0
        if key == ord("b") and chat.choices:
            choice = (chat.choices.index(chat.active) + 1) % len(chat.choices)
            if chat.select(chat.choices[choice]):
                transcript.append(("Status", f"Newt backend: {chat.active}"))
                chat_scroll = 0
        if main_tab == "metrics":
            if key in (curses.KEY_LEFT, ord("h")):
                metric_tab = "summary"
            if key in (curses.KEY_RIGHT, ord("l")):
                metric_tab = "local"
        if key == ord("a") and utf8:
            ascii_only = not ascii_only
        if key in (curses.KEY_DOWN, ord("j")):
            offset += 1
        if key in (curses.KEY_UP, ord("k")):
            offset = max(0, offset - 1)
        if key == ord("?"):
            help_visible = not help_visible
        if key == curses.KEY_MOUSE:
            try:
                _, x, y, _, event = curses.getmouse()
            except curses.error:
                continue
            hovering = y == origin + 5 and x >= right_x
            if event & curses.BUTTON1_CLICKED:
                if y == header - 1 and x >= chat_x:
                    chat_focus = True
                elif y == header:
                    for start, end, tab in tab_positions:
                        if start <= x < end:
                            main_tab = tab
                            chat_focus = False
                            break
                elif main_tab == "metrics" and y == header + 1 and x < 22:
                    metric_tab = "summary" if x < 13 else "local"
                    chat_focus = False
                elif summary and origin + 5 <= y <= origin + local_row_end:
                    metric_tab = "local"
                    chat_focus = False
                elif hovering:
                    key = ord("s")
        if key == ord("s"):
            sort_by = "memory_percent" if sort_by == "cpu_percent" else "cpu_percent"
            offset = 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ascii", action="store_true", help="force ASCII glyphs")
    parser.add_argument("--no-mouse", action="store_true", help="disable mouse input")
    parser.add_argument("--summary", action="store_true", help="start in Metrics Summary")
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("dashboard.toml"))
    options = parser.parse_args()
    try:
        config = load_config(options.config)
        if options.summary and "metrics" not in config["dashboard"]["screens"]:
            raise ValueError("--summary requires the metrics tab")
        chat = NewtChat(config)
    except (OSError, ValueError, TypeError) as err:
        parser.error(f"{options.config}: {err}")
    try:
        curses.wrapper(draw_dashboard, options, config, chat)
    except KeyboardInterrupt:
        pass
    finally:
        chat.close()


if __name__ == "__main__":
    main()
