# Reproducing the Monitor Lizard dashboard

The Python dashboard opens on **Local**, a dedicated, live btop-style tab for the machine it runs on. A TOML file controls its machines, screens and settings. The same dashboard can reproduce the photographed **Metrics → Summary** view with a lab configuration or a replay. Use the photo for populated content and the pinned Rust executable for layout, navigation and resize behavior.

The first Python dashboard release is **monitor-agent v0.0.1**. Assign `0.0.1` to the Python package and verify the installed entry point before tagging the release.

The [installable Python dashboard](../../python/README.md) provides the Local tab, shared Metrics drill-down and Newt chat. The [runnable preview](../examples/python-dashboard/README.md) remains available for comparison. [v0.0.1 release notes](../releases/monitor-agent-v0.0.1.md)

## First launch and configuration

With no config file, load the packaged local TOML profile and open **Local**. Use the OS hostname as the display label. Show total and per-core CPU history, memory and swap, space by mounted filesystem, network RX/TX history and a sortable process list with CPU and memory columns. Show GPU, temperature and disk I/O when the platform supplies them. Display a warm-up state until rates have enough samples, and distinguish missing data from measured zero. Collect data as the current user. In WSL, Local displays the metrics visible to the Linux distribution running the dashboard.

The local profile requires only the installed dashboard and access to the local OS metrics. Prometheus, NATS, GitHub, model inference and audio are opt-in. Their panels can be enabled from the file as systems are added. The demo uses an explicitly selected replay profile with a visible Replay indicator.

### Set up inference

Local metrics appear immediately. When the user wants chat, offer **Settings → Set up inference**. Start Newt's own setup wizard in the same terminal. The wizard asks where the model runs, discovers models for the chosen endpoint and saves the selected backend in Newt's configuration. On return, refresh the dashboard's backend choices and offer a short chat test. The dashboard TOML can name the preferred backend. Newt owns its endpoint settings and credential storage. A user who skips setup can continue monitoring and return to Settings later.

[Newt first-run setup](https://github.com/Gilamonster-Foundation/newt-agent/blob/main/docs/guide/setup.md#first-run-unboxing)

### Configure the dashboard

Use a single effective file. Resolve an explicit `--config` path, then `MONITOR_CONFIG`, the project file, the user file, the system file and finally the packaged profile. Follow the existing [config search paths](../CONFIGURATION.md) for the project, user and system files. Report which file is active. Give invalid TOML and references actionable diagnostics. Validate a settings change before applying it and keep the current session usable if saving fails.

This is the proposed shape for the packaged local profile. Extend the existing `[[targets]]` format and use named dashboard settings. The screen list determines tab visibility, order and numeric shortcuts. Use supported panel IDs to control the layout within a screen.

```toml
[dashboard]
screens = ["local", "settings"]
start_screen = "local"

[dashboard.terminal]
mouse = "auto"
glyphs = "auto"

[dashboard.local]
panels = ["cpu", "memory", "disks", "network", "processes", "gpu"]
history_samples = 120

[[targets]]
name = "local"
kind = "local"
interval_secs = 2
```

Here `name` is a stable target key. `kind = "local"` binds samples to the current OS regardless of the target's position in the file. The hostname is the default display label and the file can override it. Machine order, display labels, sources, intervals, graph settings, process filters, thresholds and integration settings belong in TOML. The lab profile can set `screens = ["settings", "metrics", "swarm", "github", "infra"]`, `start_screen = "metrics"` and `dashboard.metrics.start_view = "summary"`, then list the configured hosts in the photographed order. On gnuc the local row is gnuc. When running on a Mac with gnuc as a remote target, that row needs gnuc's configured metrics source.

### Add your own systems

Open **Settings → Machines → Add Host**. For a Prometheus-backed host, prompt for the user's endpoint and instance selector, preview a sample, then save the new target on explicit confirmation. Create a user TOML from the packaged profile on the first save. Offer to enable Metrics so the new host appears alongside Local. Explain the missing step when the endpoint is unreachable, requires credentials or returns no matching series. The guide should cover exporting metrics from another host, adding it to Prometheus and selecting it in Monty. Include a copyable TOML example and steps for editing and checking a profile from the CLI. Preserve other configured targets when adding a host. Show the config path when a file must be edited directly.

### Agent-assisted setup

The original MCP server can switch tabs and machines, read metrics and show dashboard state. Its Grafana importer extracts queries from dashboard JSON. Reuse that navigation pattern and add MCP tools for the guided setup workflow.

- List active scrape targets and recent samples from a Prometheus endpoint the user selects. Use `job` and `instance` labels to propose hosts. Show scrape health and report missing data before adding a machine.
- Import a Grafana dashboard JSON export, or fetch its definition with the user's Grafana viewer access. Map supported PromQL panels to a proposed monitoring tab. Show which data sources, variables and transformations need extra configuration. A screenshot can guide panel layout and help identify which dashboard to export.
- Preview the proposed tabs and machines in the TUI. Show the TOML changes and use the same validation and save path as Settings when the user chooses **Save**. Keep credentials in the configured secret store.

Verify the workflow against a Prometheus fixture with two targets and a Grafana export with one supported panel and one unsupported panel. Navigate to the preview, confirm that it shows live samples, save the changes, then reload the TOML and open the saved tab.

[Original MCP tools](https://github.com/hartsock/gilabot/blob/4b8a7470a78226f62a82bab40a6738ae2d7ee048/gila-monitor-tui/src/data/mcp.rs) · [Prometheus HTTP API](https://prometheus.io/docs/prometheus/latest/querying/api/) · [Grafana dashboard exports](https://grafana.com/docs/grafana/latest/visualizations/dashboards/share-dashboards-panels/#export-a-dashboard-as-json)

The installed Rust `monitor-agent` already defaults to one local target. On this Mac, `doctor` and `status` reported 26 local metrics from an empty home and working directory. The current collector supplies CPU, memory, disk usage and network byte counts. The Python dashboard needs process sampling and time-normalized rates for the btop-style view. Current remote setup uses manual TOML and `doctor`.

[btop reference](https://github.com/aristocratos/btop)

## Keyboard, mouse and terminal glyphs

Every action has a keyboard path, including tab and host selection, scrolling, sorting, adding hosts, editing settings and opening help. Route mouse clicks and keyboard shortcuts to the same actions. Enable mouse reporting when the terminal supports it and use mouse events when they arrive. Clicks select tabs, rows and controls. Hover highlights the item or shows the same detail available through keyboard focus. Wheel events scroll the panel under the pointer. Allow `mouse = "off"` for terminals where the user wants native selection. Restore terminal input modes on exit.

Choose UTF-8 glyphs when the terminal encoding supports them. Fall back to plain ASCII for a non-UTF-8 terminal and allow `glyphs = "ascii"` when a UTF-8 terminal lacks usable glyphs. Render borders with `+`, `-` and `|`. Use ASCII fills and arrows for meters, charts and scroll indicators. Use the existing ASCII Monty asset and fall back to printable ASCII for all visible labels and dynamic text. Both glyph sets use the same widget dimensions, actions and data. Test the rendered frames with a 7-bit character check.

## Run the reference on macOS

From this repository, with Git and a current Rust toolchain installed, run the following in a wide terminal. Use a fresh checkout directory for the clone. The swarm crate is a required local path dependency.

```sh
profile="$PWD/docs/examples/gila-reference-local.toml"
ref_dir=$(mktemp -d)
git clone --filter=blob:none --sparse https://github.com/hartsock/gilabot "$ref_dir/gilabot"
git -C "$ref_dir/gilabot" sparse-checkout set gila-monitor-tui gilamonster-swarm
git -C "$ref_dir/gilabot" checkout --detach 4b8a7470a78226f62a82bab40a6738ae2d7ee048
cargo build --locked --manifest-path "$ref_dir/gilabot/gila-monitor-tui/Cargo.toml" --target-dir "$ref_dir/target"
mkdir -p "$ref_dir/home/.config/monitor-lizard"
env -i HOME="$ref_dir/home" PATH=/usr/bin:/bin TERM=xterm-256color LANG=en_US.UTF-8 \
  "$ref_dir/target/debug/gila-monitor-tui" --config "$profile"
```

Start at 180 columns × 50 rows for comparison. Press `2` for Metrics, left/right for Summary or a host, `1`–`5` for the five screens, `?` for help and `q` to quit. The comparison profile uses the photo's five display names, four graph rows and loopback service endpoints, with voice off. The photo was taken on gnuc. The original binds local samples to its first configured machine, so the row labeled gnuc in the Mac comparison shows Mac samples. With no configured machines, the original has no row for those samples and defaults to lab service endpoints. The photo's populated remote metrics and pod lists require data from the lab or replay. Its 5% mixer reading depends on audio hardware.

[Original source at the validation revision](https://github.com/hartsock/gilabot/tree/4b8a7470a78226f62a82bab40a6738ae2d7ee048/gila-monitor-tui)

## Mac validation result

The pinned, unmodified binary rendered all five main tabs, the local Apple M4 detail view and the help overlay. At 180×50 it displayed all five expanded host rows. At 80×24 it switched to the compact table and returned to expanded on resize. The first host received Mac samples. With unreachable loopback services the original still displayed remote timestamps, zero-valued remote rows and `Prom:ok`. Treat these as reference UI behavior. In the Python live adapter, derive health from successful responses and sample freshness.

## Implementation sequence

| Deliverable | Work | Acceptance |
| --- | --- | --- |
| 1. Python host and configuration | Add a Python package beside the Cargo workspace, a Textual full-screen app and the TOML loader. Drive a Settings control through newtui's Python key, flow and view API. Verify newtui and newt-agent imports and pin working wheels or source revisions. | A smoke test loads a profile, changes one settings value and restores it from the file. Changing screen order, startup screen and a panel changes the dashboard on relaunch. |
| 2. Live local dashboard and replay | Feed one Python event loop typed host samples, connection changes and input events. Reuse the local collector where its structured output fits. Add bounded histories, process sampling and rate conversion. Add a deterministic replay with a fixed clock and prefilled histories based on the photo. | A fresh launch with an empty home and remote access blocked shows real metrics under the OS hostname. Verify that reordering targets preserves the local binding. The replay opens in Metrics → Summary with the reference header, chat area, tab row and fixed footer. |
| 3. Expanded and compact Summary | Port the sizing and graph rules from upstream `src/ui/metrics.rs`. Put timestamped host tabs and the volume/worst-disk strip above five bordered rows. Divide each row into CPU, memory, TX/RX, optional GPU, then processes or pods. Use cyan/yellow/green/magenta borders, utilization-colored block glyphs and opposing halves for network traffic. | The replay shows gnuc, nuc, nuc2, dgx1 and macmini-vm in order. Only gnuc and dgx1 have GPU cells. gnuc shows PROC and the other four show POD. The strip shows 5% volume and dgx1 disk at 81%. Resize below three available graph rows per host to switch to compact meters. Keep the footer visible and clip list text to its cell. |
| 4. Other screens and input | Implement the screen inventory below against the same replay. Route focused input before global shortcuts. Route click, hover and wheel events through the terminal input layer. Add the ASCII glyph set and preserve focus during refresh and resize. | The keyboard opens every screen and subtab, scrolls, edits and cancels a field, searches repositories, enters and leaves chat, and dismisses help in ASCII mode. Repeat tab selection and scrolling with the mouse in a terminal that reports it. Hover and keyboard focus expose the same details. Typing a digit in chat keeps focus there. |
| 5. Remote adapters and setup | Map existing monitor-core metric names and monitor-collect units into the sample contract. Add Prometheus node/GPU/pod series, NATS events, GitHub and infra polling as configurable sources. Use async timeouts and keep the last sample time per source. Open a newt-agent harness Session for the chat transcript and restore it on relaunch. Connect inference and platform audio through configured adapters. | Add a host from a user-owned endpoint, preview it, save it and see it after restart. Disconnect and reconnect a remote source while the local view keeps updating. A missing GPU, mixer or model leaves the dashboard usable. |
| 6. Compare and release | Capture the original and Python app at matching geometry. Freeze time, data and palette for replay snapshots. Test at 180×50 and 80×24 on macOS, then repeat on Caster under WSL. Exercise a keyboard-only ASCII terminal and a UTF-8 terminal with mouse reporting. Install the built Python package in a clean environment and follow the setup guide. | Verify the offline local default, a configured remote host, all five lab tabs, expanded and compact replay, keyboard and mouse navigation and terminal restoration. Release notes include the install command, where to edit the config and how to open the replay. |

### Screen inventory

| Screen | Reference behavior to reproduce |
| --- | --- |
| Local | The default startup tab. Show live CPU, memory, disks, network and processes for the current OS with btop-style graphs and meters. Reuse the local panels in Metrics detail. |
| Settings | Voice, Display, Connections and Machines. Support row selection, editable values, cancel and explicit save. |
| Metrics detail | Put Local immediately after Summary. Show the current machine as the first live Summary row and open the same Local detail view from that row. Left/right or h/l traverses Summary and the host views. Include per-core CPU, memory and disks, TX/RX, GPU and VRAM when configured, and sortable/filterable local processes or remote pods. |
| Swarm | Three-by-two grid. Machines, repository workflow/commit history and budget across the top. Process/pod lists below, with a failure banner when a watched pipeline fails. |
| GitHub | Dashboard, Repos and Notifs. Include repository selection, search, detail and scrolling, plus empty and unavailable states. |
| Infra | NATS monitoring statistics above the Kubernetes cluster panels. |
| Shared chrome | Monty's character frame and reaction, transcript and input, help overlay, active-tab emphasis, service health, voice/volume key hints and scrolling. Replay voice state with the microphone closed. |

### Integration boundaries

The existing Rust TUI provides Alerts, Metrics, History and Rules. Its presence model, collectors, metric naming and Monty assets are reuse candidates. Start the Python frontend as a sibling entry point. For live collection, use existing serialized outputs where they cover the sample contract, and add a narrow adapter for missing series or process/pod records. Verify unit conversions and counter resets before accepting the live network graphs.

newtui supplies interaction components and plain view data. Python owns terminal layout, custom charts, data adapters and key dispatch. Use newt-agent for durable session state and configured inference for replies. Keep rendering independent of model latency. The binding smoke test in step 1 establishes the packaging boundary before screen work depends on it.

[Python component example](https://github.com/Gilamonster-Foundation/newtui/tree/0765f116378dc0faee16a5d02edd09803faf121f/examples/python) · [newt-agent Python bindings](https://github.com/Gilamonster-Foundation/newt-agent/tree/234f965a8ffc161b480971cc53869b3608db2e68/newt-agent-py) · [Existing station roadmap](../ROADMAP.md)
