"""Check the replay at two terminal sizes and exercise a live detail view."""

import unittest

from rich.cells import cell_len
from rich.style import Style

from monitor_dashboard.model import Host, Sample, Workload, replay_hosts
from monitor_dashboard.views import local_view, summary_view


class DashboardViewsTest(unittest.TestCase):
    def test_replay_summary_fits_width_and_opens_each_host(self):
        hosts = replay_hosts()
        cards = summary_view(hosts, width=180, height=36, ascii_only=False, volume=5)
        self.assertIn("Vol 5%   disk dgx1 81%", cards.plain)
        self.assertEqual(cards.plain.count("┌ GPU"), 2)
        self.assertIn("PROC (30)", cards.plain)
        self.assertIn("POD (58)", cards.plain)
        self.assertIn("ctx-claude-001-0", cards.plain)
        self.assertLessEqual(max(map(cell_len, cards.plain.splitlines())), 180)

        compact = summary_view(hosts, width=80, height=12, ascii_only=True, volume=5)
        self.assertTrue(compact.plain.isascii())
        self.assertIn("GPU 0%  PROC (30)", compact.plain)
        self.assertLessEqual(max(map(cell_len, compact.plain.splitlines())), 80)
        clicks = {
            span.style.meta["@click"]
            for span in compact.spans
            if isinstance(span.style, Style) and "@click" in span.style.meta
        }
        self.assertEqual(clicks, {f"app.select_host({host.key!r})" for host in hosts})

    def test_local_detail_filters_processes_without_masking_missing_metrics(self):
        local = Host("local", "🖥 console", "local", 8, 60)
        local.update(Sample(
            {"cpu.percent": 0, "memory.percent": None}, None,
            workloads=(
                Workload("supervisor", "root", cpu=98, pid=2),
                Workload("terminal", "operator", cpu=0, pid=10),
            ),
        ))
        view = local_view(
            local, panels=("cpu", "memory", "processes"), width=80, height=16,
            ascii_only=True, process_filter="mine", username="operator",
        )
        self.assertTrue(view.plain.isascii())
        self.assertIn("CPU 0.0%", view.plain)
        self.assertIn("RAM     --", view.plain)
        self.assertIn("terminal", view.plain)
        self.assertNotIn("supervisor", view.plain)
        self.assertLessEqual(max(map(cell_len, view.plain.splitlines())), 80)


if __name__ == "__main__":
    unittest.main()
