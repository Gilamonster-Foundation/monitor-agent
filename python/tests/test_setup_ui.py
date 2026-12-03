from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

from textual.app import App
from textual.widgets import Button, Input, Select, Static
import tomlkit

from monitor_dashboard.setup_ui import ProposalScreen, SetupScreen
from test_setup_tools import EXPORT, local_services


class SetupApp(App):
    def __init__(self, setup):
        super().__init__()
        self.setup = setup
        self.saved = None

    def on_mount(self):
        self.push_screen(self.setup, self.store)

    def store(self, proposal):
        self.saved = proposal


class InteractiveSetupTests(unittest.IsolatedAsyncioTestCase):
    async def test_discover_and_preview_require_explicit_save(self):
        config = tomlkit.parse(
            '[dashboard]\nscreens = ["local", "settings"]\n'
            '[[targets]]\nname = "local"\nkind = "local"\n'
        )
        with local_services() as (endpoint, requests):
            ui = SetupApp(SetupScreen(endpoint=endpoint, document=config, ascii_only=True))
            async with ui.run_test(size=(80, 24)) as pilot:
                self.assertEqual(requests, [])
                await pilot.click("#setup-discover")
                await ui.workers.wait_for_complete()
                await pilot.pause()
                status = ui.screen.query_one("#setup-status", Static)
                self.assertIn("Found 2 active targets.", str(status.content))
                self.assertIs(ui.focused, ui.screen.query_one("#setup-target", Select))
                await pilot.press("enter", "down", "enter")
                await pilot.pause()
                self.assertEqual(ui.screen.query_one("#setup-instance", Input).value, "desk:9100")
                await pilot.click("#setup-preview")
                await ui.workers.wait_for_complete()
                await pilot.pause()
                self.assertIsInstance(ui.screen, ProposalScreen)
                self.assertIn("desk:9100", ui.screen.diff)
                self.assertEqual(ui.screen.proposal.preview[0].value, 1)
                self.assertIsNone(ui.saved)
                await pilot.press("escape")
                await pilot.pause()
                self.assertIsInstance(ui.screen, SetupScreen)
                self.assertIsNone(ui.saved)
                await pilot.click("#setup-preview")
                await ui.workers.wait_for_complete()
                await pilot.pause()
                await pilot.click("#setup-save")
                await pilot.pause()
                self.assertEqual(ui.saved.apply(config)["targets"][1]["instance"], "desk:9100")
                self.assertEqual(len(config["targets"]), 1)

    async def test_import_export_renders_warning_and_prepares_tab(self):
        with local_services() as (endpoint, requests), TemporaryDirectory() as temp:
            path = Path(temp, "grafana.json")
            path.write_text(json.dumps(EXPORT), encoding="utf-8")
            ui = SetupApp(SetupScreen("grafana", endpoint=endpoint))
            async with ui.run_test(size=(80, 24)) as pilot:
                ui.screen.query_one("#setup-export", Input).value = str(path)
                ui.screen.query_one("#setup-variables", Input).value = '{"host":"desk:9100"}'
                await pilot.click("#setup-preview")
                await ui.workers.wait_for_complete()
                await pilot.pause()
                self.assertIsInstance(ui.screen, ProposalScreen)
                self.assertIn("Logs: unsupported panel", ui.screen.proposal.warnings[0])
                self.assertFalse(ui.screen.query_one("#setup-save", Button).disabled)
                self.assertEqual([url for url, _ in requests], ["/api/v1/query"])
                await pilot.click("#setup-save")
                await pilot.pause()
                changed = ui.saved.apply({})
                self.assertEqual(changed["dashboard"]["custom"][0]["id"], "grafana-office")
