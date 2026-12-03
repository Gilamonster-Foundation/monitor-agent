from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from monitor_dashboard.config import edit_profile, load_profile, save_profile
from monitor_dashboard.model import Host, Rates, Sample, replay_hosts


class ProfileTest(TestCase):
    def test_precedence_and_save_without_losing_rust_fields(self):
        with TemporaryDirectory() as folder:
            base = Path(folder)
            project = base / "project"
            project.mkdir()
            system = base / "system.toml"
            system.write_text('[dashboard]\nscreens = ["metrics"]\n', encoding="utf-8")
            kwargs = dict(home=base, env={}, cwd=project, system=system)
            self.assertEqual(load_profile(**kwargs).start_screen, "metrics")
            user = base / ".config/monitor-agent/config.toml"
            user.parent.mkdir(parents=True)
            user.write_text('# keep this\n[journal]\nenabled = false\n', encoding="utf-8")
            profile = load_profile(**kwargs)
            self.assertEqual(profile.source, user)

            def change(document):
                document.setdefault("dashboard", {})["screens"] = ["settings", "local", "metrics"]
                document["dashboard"]["start_screen"] = "local"

            draft = edit_profile(profile, change)
            save_profile(profile, draft.document)
            updated = load_profile(**kwargs)
            self.assertEqual(updated.screens, ("settings", "local", "metrics"))
            self.assertIn("# keep this", user.read_text())
            self.assertFalse(updated.document["journal"]["enabled"])
            with self.assertRaisesRegex(ValueError, "changed on disk"):
                save_profile(profile, draft.document)
            explicit = project / "monitor-agent.toml"
            explicit.write_text('[dashboard]\nscreens = ["local"]\n', encoding="utf-8")
            self.assertEqual(load_profile(**kwargs).source, explicit)
            self.assertEqual(load_profile(**{**kwargs, "env": {"MONITOR_CONFIG": str(user)}}).source, user)
            self.assertEqual(load_profile(explicit, **{**kwargs, "env": {"MONITOR_CONFIG": str(user)}}).source, explicit)

    def test_default_local_binding_and_explicit_replay(self):
        with TemporaryDirectory() as folder:
            base = Path(folder)
            options = dict(cwd=base, home=base, env={}, system=base / "absent.toml")
            profile = load_profile(**options)
            self.assertEqual(profile.screens, ("local", "settings"))
            self.assertIsNone(profile.source)
            self.assertIsNone(profile.local_target.endpoint)
            example = base / "mixed.toml"
            example.write_text('''
[[targets]]
name = "remote"
kind = "prometheus"
endpoint = "http://127.0.0.1:9090"

[[targets]]
name = "this-mac"
kind = "local"
''', encoding="utf-8")
            self.assertEqual(load_profile(example, **options).local_target.name, "this-mac")
            replay = load_profile(replay=True, **options)
            self.assertTrue(replay.dashboard["replay"])
            self.assertEqual(replay.start_screen, "metrics")
            self.assertIsNone(replay.write_path)


class SamplesTest(TestCase):
    def test_rate_reset_idle_and_stale_snapshot(self):
        rates = Rates()
        self.assertIsNone(rates.sample("rx", 12, 1))
        self.assertEqual(rates.sample("rx", 12, 2), 0)
        self.assertEqual(rates.sample("rx", 62, 4), 25)
        self.assertIsNone(rates.sample("rx", 10, 5))
        host = Host("h", "host", "local", 2, 3)
        host.update(Sample({"net.rx_bytes_sec": None}, 1))
        host.update(Sample({"net.rx_bytes_sec": 0}, 2))
        self.assertEqual(host.status(4), "LIVE")
        self.assertEqual(host.status(6), "STALE")
        self.assertEqual(list(host.histories["net.rx_bytes_sec"]), [None, 0])
        host.fail("disconnected")
        self.assertEqual(host.status(3), "STALE")
        self.assertEqual(host.value("net.rx_bytes_sec"), 0)

    def test_replay_matches_host_order_and_totals(self):
        hosts = replay_hosts()
        self.assertEqual([host.key for host in hosts], ["gnuc", "nuc", "nuc2", "dgx1", "macmini-vm"])
        self.assertEqual([host.key for host in hosts if host.sample.gpus], ["gnuc", "dgx1"])
        self.assertEqual(hosts[3].value("disk.used_pct"), 81)
        self.assertEqual(hosts[0].clock(), "13:26:28")
        self.assertEqual([len(host.sample.workloads) for host in hosts], [30, 58, 36, 5, 4])
