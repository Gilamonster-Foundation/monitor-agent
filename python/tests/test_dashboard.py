import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest import IsolatedAsyncioTestCase

from textual.widgets import Input, Static

from monitor_dashboard.app import AsciiScrollBar, Dashboard
from monitor_dashboard.config import load_profile
from monitor_dashboard.setup_ui import ProposalScreen, SetupScreen
from test_setup_tools import EXPORT, local_services
from test_sources import endpoint, vector


def body(app):
    return str(app.query_one("#body", Static).render())


async def wait_for(pilot, predicate):
    end = time.monotonic() + 6
    while time.monotonic() < end:
        if predicate():
            return
        await pilot.pause(0.08)
    raise AssertionError("dashboard did not reach the expected state")


class DashboardTest(IsolatedAsyncioTestCase):
    async def test_replay_layout_mouse_keyboard_and_focus(self):
        app = Dashboard(load_profile(replay=True), force_ascii=True)
        async with app.run_test(size=(180, 50)) as pilot:
            await wait_for(pilot, lambda: "dgx1" in body(app))
            self.assertTrue(body(app).isascii())
            self.assertIn("disk dgx1 81%", body(app))
            self.assertIn("GPU 0%", body(app))
            self.assertIn("POD (4)", body(app))
            await pilot.resize_terminal(80, 24)
            await wait_for(pilot, lambda: "\nnuc " in body(app))
            compact = body(app)
            self.assertTrue(compact.isascii())
            self.assertIn("macmini-vm", compact)
            row = next(index for index, line in enumerate(compact.splitlines()) if line.startswith("nuc "))
            await pilot.hover("#body", offset=(5, row))
            self.assertIn("nuc  |  REPLAY", str(app.query_one("#body", Static).tooltip))
            await pilot.click("#body", offset=(5, row))
            self.assertEqual(app.metric, "nuc")
            await pilot.press("enter", "2")
            self.assertEqual(app.query_one("#prompt", Input).value, "2")
            self.assertEqual(app.metric, "nuc")
            await pilot.press("escape", "left", "left")
            self.assertEqual(app.metric, "local")
            await pilot.press("3")
            self.assertIn("Budget", body(app))
            await pilot.press("4", "right", "down", "enter")
            self.assertEqual(app.github_group, "Repos")
            self.assertTrue(app.repo_detail)
            await pilot.press("5")
            self.assertIn("Kubernetes", body(app))

    async def test_offline_local_profile_and_persisted_settings(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            config = root / "profile.toml"
            config.write_text('[dashboard]\nscreens = ["local", "settings", "metrics"]\n[chat]\npersist = false\n')
            app = Dashboard(load_profile(config))
            async with app.run_test(size=(80, 24)) as pilot:
                await wait_for(pilot, lambda: "LIVE" in body(app))
                self.assertEqual(app.tab, "local")
                self.assertIn(app.collector.hostname, body(app))
                self.assertFalse(app.sources)
                self.assertFalse(app.services)
                await pilot.press("2", "right", "enter")
                self.assertIn("Pending TOML changes", body(app))
                await pilot.press("ctrl+s")
                self.assertEqual(load_profile(config).glyphs, "ascii")
                self.assertIs(app.query_one("#scroll").vertical_scrollbar.renderer, AsciiScrollBar)
                await pilot.press("3")
                self.assertIn("Local", body(app))

    async def test_remote_fixture_reconnect_does_not_stop_local_samples(self):
        online = True

        def prometheus(_path, _params):
            if not online:
                return 503, {}, {}
            return vector(
                ({"monitor_metric": "source.timestamp"}, time.time()),
                ({"monitor_metric": "cpu.percent"}, 0),
            )

        with TemporaryDirectory() as folder, endpoint(prometheus) as (url, calls):
            profile = Path(folder) / "test.toml"
            profile.write_text(f'''
[dashboard]
screens = ["local", "metrics", "settings"]
start_screen = "metrics"
[chat]
persist = false
[[targets]]
name = "my-remote"
kind = "prometheus"
endpoint = "{url}"
instance = "test:9100"
interval_secs = 0.3
[[targets]]
name = "my-mac"
kind = "local"
interval_secs = 0.3
''')
            app = Dashboard(load_profile(profile), force_ascii=True)
            async with app.run_test(size=(100, 30)) as pilot:
                local, remote = app.metric_hosts
                self.assertEqual(local.key, "my-mac")
                await wait_for(pilot, lambda: remote.status() == "LIVE" and local.status() == "LIVE")
                self.assertEqual(remote.value("cpu.percent"), 0)
                local_time = local.sample.timestamp
                online = False
                await wait_for(pilot, lambda: remote.status() == "STALE" and local.sample.timestamp > local_time)
                self.assertEqual(remote.value("cpu.percent"), 0)
                online = True
                await wait_for(pilot, lambda: remote.status() == "LIVE")
                self.assertEqual({path for path, _, _ in calls}, {"/api/v1/query"})

    async def test_save_discovered_host_and_imported_tab_through_settings(self):
        with TemporaryDirectory() as folder, local_services() as (url, _):
            root = Path(folder)
            config = root / "dashboard.toml"
            config.write_text('[dashboard]\nscreens = ["local", "settings"]\n[chat]\npersist = false\n')
            exported = root / "grafana.json"
            exported.write_text(json.dumps(EXPORT))
            app = Dashboard(load_profile(config), force_ascii=True)
            async with app.run_test(size=(100, 32)) as pilot:
                await pilot.press("2", "A")
                await wait_for(pilot, lambda: isinstance(app.screen, SetupScreen))
                app.screen.query_one("#setup-endpoint", Input).value = url
                await pilot.click("#setup-discover")
                await wait_for(pilot, lambda: "Found 2 active targets" in str(app.screen.query_one("#setup-status", Static).content))
                app.screen.query_one("#setup-instance", Input).value = "desk:9100"
                await pilot.click("#setup-preview")
                await wait_for(pilot, lambda: isinstance(app.screen, ProposalScreen))
                self.assertNotIn("desk:9100", config.read_text())
                await pilot.click("#setup-save")
                await wait_for(pilot, lambda: "desk-9100" in app.hosts)
                self.assertEqual(load_profile(config).screens, ("local", "settings", "metrics"))

                await pilot.press("G")
                await wait_for(pilot, lambda: isinstance(app.screen, SetupScreen))
                app.screen.query_one("#setup-export", Input).value = str(exported)
                app.screen.query_one("#setup-variables", Input).value = '{"host":"desk:9100"}'
                await pilot.click("#setup-preview")
                await wait_for(pilot, lambda: isinstance(app.screen, ProposalScreen))
                self.assertIn("unsupported panel", " ".join(app.screen.proposal.warnings))
                self.assertNotIn("grafana-office", config.read_text())
                await pilot.click("#setup-save")
                await wait_for(pilot, lambda: "grafana-office" in app.profile.screens)
                await pilot.pause()
                await pilot.press("4")
                await wait_for(pilot, lambda: "Exporter health" in body(app) and app.result("panel:grafana-office:0") is not None)
                self.assertIn("Exporter health", body(app))
                self.assertIn("grafana-office", load_profile(config).screens)
