# Python dashboard preview

Run from the repository root in a macOS or Linux terminal, including WSL.
The example uses Python 3.11 or newer and installs its pinned `psutil`
dependency through `uv`.

```sh
uv run --script docs/examples/python-dashboard/dashboard.py
```

The dashboard starts on **6:Local** with live metrics from the current OS.
Press **2** for Metrics Summary. The first row is your live host, and the
other rows show the bundled lab replay. Use Left and Right to switch
between Summary and Local detail. Swarm shows replay workloads. GitHub and
Infra show where configured feeds will appear.

Press **Enter** to focus chat, type a message and press **Enter** to send.
Press **Esc** to leave chat. In Settings, press **b** to cycle through chat
backends. In chat, type `/backend` to list them or
`/backend BACKEND_NAME` to select one. The preview uses the installed
`newt` executable and its existing configuration. A chat turn sends the
entered text through your selected backend with tool access disabled.

In **Settings**, press **Shift+S** to open Newt's interactive inference setup.
Finish or exit the wizard to return to the dashboard with a refreshed backend
list. Backend discovery through the wizard starts when you open setup.

Use `--ascii --no-mouse` for a keyboard-only terminal, `--summary` to
open Metrics Summary at startup and `--config PATH` to load a copy of
[dashboard.toml](dashboard.toml). The file controls the tabs, startup
screen, replay rows and initial chat backend. Set `chat.newt` to a Newt
executable path if it is outside `PATH`, or `chat.config_dir` to select a
different Newt configuration directory. Local metrics are available
without Newt or a lab connection.

The terminal smoke check requires `uv` and `tmux`.

```sh
python3 docs/examples/python-dashboard/smoke_test.py
```
