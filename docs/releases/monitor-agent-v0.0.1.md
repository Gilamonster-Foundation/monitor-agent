# monitor-agent v0.0.1

Monitor Agent opens on a live view of the current machine. The dashboard shows CPU, memory, swap, mounted disks, network and processes. **Metrics → Summary** combines the local machine with configured Prometheus hosts.

Install the wheel from the GitHub release or build it from this checkout.

```sh
uv tool install ./monitor_agent-0.0.1-py3-none-any.whl
monitor-dashboard
monitor-dashboard --replay
```

The packaged Local profile works offline. Settings shows the effective config file. The first save creates a user TOML under `${XDG_CONFIG_HOME:-~/.config}/monitor-agent/config.toml`. Use `monitor-dashboard --config PATH` to select another file. In Settings, **Shift+A** discovers Prometheus hosts and **Shift+G** previews Grafana panels and the proposed TOML changes.

**Shift+S** opens the Newt inference setup wizard when the Newt CLI is installed. Use Python 3.12 and the `newt` extra for native NewtUI controls and Newt harness chat history. Use the `nats` extra for NATS event subscriptions. **Space** records a draft only after push-to-talk is configured. `--ascii --no-mouse` selects the keyboard-only display.

The first replay opens the five-host Monitor Lizard dashboard with the photographed values and muted audio. Remote health and telemetry use the connections you configure in a live profile.

[Installation, configuration and verification](../../python/README.md)
