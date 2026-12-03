from contextlib import contextmanager
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.parse import parse_qs, urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from monitor_dashboard.setup_tools import (
    SetupTools, bridge_stdio, fetch_grafana_dashboard, grafana_proposal,
    prometheus_proposal, read_grafana_export, setup_socket,
)
from monitor_dashboard.sources import JsonEndpoint, Prometheus


EXPORT = {
    "title": "Office",
    "panels": [
        {
            "title": "Exporter health", "type": "timeseries",
            "datasource": {"type": "prometheus", "uid": "prom"},
            "targets": [{"expr": 'up{instance="$host"}'}],
        },
        {
            "title": "Logs", "type": "logs",
            "datasource": {"type": "loki", "uid": "logs"},
            "targets": [{"expr": '{job="api"}'}],
        },
    ],
}

V2 = {
    "apiVersion": "dashboard.grafana.app/v2", "kind": "Dashboard",
    "spec": {
        "title": "Current dashboard",
        "elements": {
            "panel-1": {
                "kind": "Panel", "spec": {
                    "title": "Requests", "vizConfig": {"group": "stat"},
                    "data": {"spec": {"queries": [{"spec": {"query": {
                        "group": "prometheus", "datasource": {"name": "prom"},
                        "spec": {"expr": "up"},
                    }}}]}},
                },
            },
        },
    },
}


@contextmanager
def local_services():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            url = urlsplit(self.path)
            requests.append((url.path, parse_qs(url.query)))
            if url.path == "/api/v1/targets":
                response = {"status": "success", "data": {"activeTargets": [
                    {"labels": {"job": "node", "instance": "desk:9100"}, "health": "up",
                     "lastScrape": "2026-12-03T00:00:00Z"},
                    {"labels": {"job": "node", "instance": "lab:9100"}, "health": "down"},
                ]}}
            elif url.path == "/api/v1/query":
                response = {"status": "success", "data": {"resultType": "vector", "result": [
                    {"metric": {"job": "node", "instance": "desk:9100"}, "value": [1234, "1"]},
                ]}}
            elif url.path == "/api/dashboards/uid/office":
                response = {"dashboard": EXPORT}
            elif url.path == "/apis/dashboard.grafana.app/v1/namespaces/default/dashboards/office":
                response = {"spec": EXPORT}
            else:
                self.send_error(404)
                return
            data = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests
        finally:
            server.shutdown()
            worker.join()


class GuidedSetupTests(unittest.TestCase):
    def test_review_host_and_dashboard_before_staging_settings(self):
        with local_services() as (endpoint, requests), TemporaryDirectory() as directory:
            old = {
                "dashboard": {"screens": ["local", "settings"]},
                "targets": [{"name": "local", "kind": "local"}],
            }
            source = Prometheus(endpoint)
            targets = source.targets()
            self.assertEqual([(host.instance, host.health) for host in targets], [
                ("desk:9100", "up"), ("lab:9100", "down"),
            ])
            proposed = prometheus_proposal(endpoint, targets, "desk:9100", query=source.query)
            self.assertTrue(proposed.can_apply)
            self.assertEqual(proposed.preview[0].value, 1)
            self.assertEqual(requests[-1][1]["query"], ['up{job="node",instance="desk:9100"}'])
            changed = proposed.apply(old)
            self.assertEqual(changed["targets"][1]["name"], "desk-9100")
            self.assertEqual(changed["targets"][1]["display_name"], "desk:9100")
            self.assertEqual(changed["dashboard"]["screens"], ["local", "settings", "metrics"])
            self.assertEqual(proposed.apply(changed), changed)
            self.assertEqual(len(old["targets"]), 1)
            unavailable = prometheus_proposal(endpoint, targets, "lab:9100", query=source.query)
            self.assertIn("down", unavailable.warnings[0])
            with self.assertRaises(ValueError):
                unavailable.apply(old)

            path = Path(directory, "dashboard.json")
            path.write_text(json.dumps(EXPORT), encoding="utf-8")
            exported = read_grafana_export(path)
            fetched = fetch_grafana_dashboard(JsonEndpoint(endpoint), "office")
            self.assertEqual(fetched["dashboard"], exported)
            resource = fetch_grafana_dashboard(JsonEndpoint(endpoint), "office", namespace="default")
            self.assertEqual(resource["spec"], exported)
            proposal = grafana_proposal(
                resource, endpoint=endpoint, query=source.query, variables={"host": "desk:9100"},
            )
            self.assertEqual([panel["title"] for panel in proposal.panels], ["Exporter health"])
            self.assertEqual(proposal.preview[0].timestamp, 1234)
            self.assertIn("Logs: unsupported panel", proposal.warnings[0])
            self.assertEqual(requests[-1][1]["query"], ['up{instance="desk:9100"}'])
            saved = proposal.apply(changed)
            self.assertEqual(saved["dashboard"]["screens"][-1], "grafana-office")
            self.assertEqual(saved["dashboard"]["custom"][0]["panels"][0]["kind"], "graph")
            self.assertEqual(saved["targets"], changed["targets"])

            v2 = grafana_proposal(V2, endpoint=endpoint, query=source.query)
            self.assertEqual(v2.panels[0]["kind"], "number")
            unmatched = grafana_proposal(resource, endpoint=endpoint, query=source.query)
            self.assertFalse(unmatched.can_apply)
            self.assertIn("configure variables host", unmatched.warnings[0])

    def test_mcp_stdio_bridge_navigates_and_previews_without_saving(self):
        with local_services() as (endpoint, _), TemporaryDirectory() as directory:
            path = Path(directory, "setup.sock")
            opened = []
            previews = []
            tools = SetupTools(
                prometheus=Prometheus(endpoint),
                navigate=lambda tab, target: opened.append((tab, target)),
                preview=previews.append,
            )
            commands = [
                ("initialize", {"protocolVersion": "2025-11-25"}),
                ("notifications/initialized", {}),
                ("tools/list", {}),
                ("tools/call", {"name": "navigate", "arguments": {"tab": "metrics", "target": "local"}}),
                ("tools/call", {"name": "list_prometheus_targets"}),
                ("tools/call", {"name": "preview_prometheus_target", "arguments": {"instance": "desk:9100"}}),
                ("tools/call", {"name": "list_prometheus_targets",
                                "arguments": {"endpoint": "http://example.invalid"}}),
            ]
            messages = []
            for ident, (method, params) in enumerate(commands, 1):
                message = {"jsonrpc": "2.0", "method": method, "params": params}
                if not method.startswith("notifications/"):
                    message["id"] = ident
                messages.append(json.dumps(message).encode() + b"\n")
            output = BytesIO()
            with setup_socket(path, tools):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                bridge_stdio(path, stdin=BytesIO(b"".join(messages)), stdout=output)
            self.assertFalse(path.exists())
            replies = {row["id"]: row for row in map(json.loads, output.getvalue().splitlines())}
            self.assertEqual(list(replies), [1, 3, 4, 5, 6, 7])
            self.assertEqual(replies[1]["result"]["protocolVersion"], "2025-11-25")
            self.assertEqual(opened, [("metrics", "local")])
            self.assertEqual(len(replies[5]["result"]["structuredContent"]["targets"]), 2)
            self.assertTrue(replies[6]["result"]["structuredContent"]["can_apply"])
            self.assertEqual(previews[0].targets[0]["instance"], "desk:9100")
            self.assertEqual(replies[7]["error"]["code"], -32602)


if __name__ == "__main__":
    unittest.main()
