import unittest

from rich.cells import cell_len

from monitor_dashboard.model import replay_hosts
from monitor_dashboard.service_views import (
    filtered_repositories, github_view, grafana_view, infra_view, swarm_view,
)
from monitor_dashboard.sources import Repository, Series


class ServiceViewsCheck(unittest.TestCase):
    def test_reference_services_render_replay_in_ascii_and_fit_width(self):
        hosts = replay_hosts()
        for width in (32, 78, 178):
            opts = {"width": width, "height": 36, "ascii_only": True, "replay": True}
            for content, expected in (
                (swarm_view(hosts, **opts), ("Machines", "Budget", "Pipeline failures", "gnuc PROC", "nuc2 POD")),
                (github_view("Dashboard", **opts), ("Dashboard", "gilabot", "[x]")),
                (github_view("Repos", **opts), ("Repositories", "Detail", "Repo Status")),
                (github_view("Notifs", **opts), ("Notifications", "Python workflow")),
                (infra_view(**opts), ("NATS", "Kubernetes Cluster", "Prometheus targets", "Pod restarts")),
            ):
                self.assertTrue(content.plain.isascii())
                self.assertTrue(all(cell_len(line) <= width for line in content.plain.splitlines()))
                for label in expected:
                    self.assertIn(label, content.plain)

    def test_imported_values_distinguish_offline_missing_and_zero(self):
        tab = {"title": "Host panel", "panels": [
            {"title": "Healthy capacity", "kind": "gauge", "unit": "percentunit"},
            {"title": "Window average", "kind": "sparkline"},
            {"title": "Reachability"},
        ]}
        output = grafana_view(
            tab, width=76, height=30, ascii_only=True,
            series={0: (Series({"instance": "one"}, 1, 0),), 1: ()},
            histories={1: [None, None]}, errors={2: "Endpoint returned HTTP 503"},
        ).plain
        self.assertIn("one  0.0%", output)
        self.assertIn("No current series", output)
        self.assertIn("DOWN  Endpoint returned HTTP 503", output)
        self.assertTrue(output.isascii())

    def test_repository_filter_keeps_names_descriptions_and_casefolding(self):
        repos = (
            Repository("team/operator", "Observe Prometheus", None, None, None, None),
            Repository("team/alerts", "Collect alerts", None, None, None, None),
        )
        self.assertEqual(filtered_repositories(repos, "OPERATOR prometheus"), (repos[0],))


if __name__ == "__main__":
    unittest.main()
