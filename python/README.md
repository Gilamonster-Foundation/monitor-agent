# Monitor Agent v0.0.1

Installable Python dashboard for macOS and Linux, including WSL. Open a terminal at the repository root and run:

```sh
uv run --project python monitor-dashboard
uv run --project python monitor-dashboard --replay
```

The default opens **Local** using the operating system hostname. The local collector samples CPU cores, memory, swap, mounted filesystems, network, disk I/O and processes under the current account. A supported GPU or temperature reader adds data when available. Replay opens the photographed five-host **Metrics → Summary** with a fixed clock, replayed workload rows and muted audio. Use **Local** in Metrics for the current machine. Arrow keys change host views, **s** sorts workloads, and **?** opens help. Use `--ascii --no-mouse` for keyboard-only terminals. Network graph colors use a 1 Gbit/s link by default, configurable with `dashboard.metrics.network_capacity_bytes_sec`.

## Configure metrics and sources

Use `--config PATH` to select a TOML file. The search order is `--config`, `MONITOR_CONFIG`, `./monitor-agent.toml`, `${XDG_CONFIG_HOME:-~/.config}/monitor-agent/config.toml`, then `/etc/monitor-agent/config.toml`. The packaged profile is used when those files are absent. Settings shows the effective file and saves changes there. Its first save from the packaged Local profile creates a user config. `--check-config` checks the selected profile without connecting to its services.

Copy [the Local profile](monitor_dashboard/profiles/local.toml) to start editing. For a Linux host, run node_exporter on the host and configure Prometheus to scrape it. Use **Settings → Shift+A** to discover the target, inspect a recent sample and save it. The dashboard adds Metrics if needed. Use **Settings → Shift+G** to preview a Grafana JSON export or use a Grafana viewer endpoint and dashboard UID. The preview shows queries, unsupported panels and the TOML changes. New tabs use live samples from the selected Prometheus endpoint.

Add the host as a scrape target under `scrape_configs` in Prometheus:

```yaml
scrape_configs:
  - job_name: node
    static_configs:
      - targets: ["linux-host:9100"]
```

Validate the edited Prometheus configuration with `promtool check config prometheus.yml` and reload Prometheus. In Add Host, enter the Prometheus base URL, then select `node / linux-host:9100`. If the target is down or returns no current data, correct the scrape endpoint before saving.

[Copyable service configuration](../docs/examples/python-dashboard/services.toml)

## Configure inference and voice

**Settings → Shift+S** runs the installed Newt CLI's setup wizard. Select a local model, an endpoint on another machine or a configured provider. On return, **b** cycles backends and **Enter** focuses chat. `/backend NAME` selects an exact name. Chat sends tool-free text through Newt. Newt holds its own endpoint settings and credentials.

For the native NewtUI settings component and durable Newt harness transcript, use Python 3.12 and install the optional `newt` extra. It builds pinned NewtUI source with Rust and installs the published Newt Agent bindings. Chat inference still uses your Newt CLI. Set `chat.persist = false` for temporary conversation history. The default stores a separate transcript for each profile.

```sh
uv run --project python --python 3.12 --extra newt monitor-dashboard
```

Voice playback is off by default. Enable it in Settings or set `dashboard.voice.enabled = true`. **v** toggles speech for the current session and **-**/**=** change volume. Set `dashboard.voice.push_to_talk = true` and configure explicit capture and transcription argument lists using the `{audio}` placeholder. Press **Space** outside chat to record and review the transcribed text before sending it.

## Agent-assisted setup

For a local MCP client, opt in to a socket inside a directory owned by your account with mode 0700. Run the dashboard with `--mcp-socket PATH` and configure your MCP host to run `monitor-dashboard --mcp-client PATH` over stdio. The tools navigate tabs and preview host and Grafana proposals using configured sources. Review and save proposals from the TUI.

## Build and verify

```sh
uv build --project python --wheel
uv run --project python --python 3.12 --extra newt --extra nats \
  python -m unittest discover -s python/tests -v
```

Install the built wheel in a clean environment, then run `monitor-dashboard --version`, `monitor-dashboard` and `monitor-dashboard --replay`. Use the `nats` extra for live NATS subscriptions and the `newt` extra for native settings and transcript support. The optional NewtUI requirement is pinned to a source revision for GitHub wheel distribution.
