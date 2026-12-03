import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from monitor_dashboard.sources import GitHub, JsonEndpoint, NatsMonitor, Prometheus, SourceError, nats_events


@contextmanager
def endpoint(handler):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            path = urlsplit(self.path)
            self.respond(path.path, parse_qs(path.query))

        def do_POST(self):
            self.respond(self.path, parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode()))

        def respond(self, path, params):
            calls.append((path, params, dict(self.headers)))
            status, body, headers = handler(path, params)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=.02))
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", calls
        finally:
            server.shutdown()
            thread.join()


def vector(*values):
    return 200, {
        "status": "success",
        "data": {
            "resultType": "vector",
            "result": [{"metric": labels, "value": [1200, str(value)]} for labels, value in values],
        },
    }, {}


def prometheus_fixture(path, params):
    if path == "/api/v1/targets":
        targets = [
            {"labels": {"job": "node", "instance": name}, "health": status,
             "lastScrape": "2026-12-03T14:00:00.113091123Z", "lastError": error}
            for name, status, error in (("two:9100", "down", "timeout"), ("one:9100", "up", ""))
        ]
        return 200, {"status": "success", "data": {"activeTargets": targets}}, {}
    query = params["query"][0]
    if "DCGM_FI_DEV_GPU_UTIL" in query:
        return vector(
            ({"monitor_metric": "util_pct", "gpu": "0", "UUID": "device-a"}, 0),
            ({"monitor_metric": "memory_used_bytes", "gpu": "0", "UUID": "device-a"}, 1048576),
        )
    if 'node="two"' in query and "kube_pod_info" in query:
        pod = {"namespace": "default", "pod": "serve"}
        return vector(
            ({**pod, "monitor_metric": "pod"}, 1),
            ({**pod, "monitor_metric": "phase", "phase": "Running"}, 1),
            ({**pod, "monitor_metric": "cpu_requested_cores"}, .5),
        )
    if "kube_node_status_condition" in query:
        return vector(
            ({"monitor_metric": "source.timestamp"}, 1000),
            ({"monitor_metric": "ready", "node": "two"}, 0),
            ({"monitor_metric": "namespace.pods", "namespace": "default"}, 1),
            ({"monitor_metric": "pod.restarts", "namespace": "default", "pod": "serve"}, 1),
        )
    return vector(
        ({"monitor_metric": "source.timestamp"}, 1000),
        ({"monitor_metric": "cpu.percent"}, 0),
        ({"monitor_metric": "cpu.core", "cpu": "0"}, 0),
        ({"monitor_metric": "net.rx_bytes_sec"}, 120),
        ({"monitor_metric": "net.tx_bytes_sec"}, "NaN"),
        ({"monitor_metric": "disk.mount.used_pct", "mountpoint": "/"}, 81),
        ({"monitor_metric": "disk.mount.total_bytes", "mountpoint": "/"}, 100),
    )


class SourceChecks(unittest.TestCase):
    def test_discover_sample_and_distinguish_zero_missing_and_stale(self):
        with endpoint(prometheus_fixture) as (url, calls):
            client = Prometheus(url)
            targets = client.targets()
            self.assertEqual([target.instance for target in targets], ["one:9100", "two:9100"])
            self.assertEqual([target.health for target in targets], ["up", "down"])
            self.assertIsNotNone(targets[0].last_scrape)
            self.assertIsNotNone(targets[1].error)

            host = client.sample("two", instance="two:9100", job="node", gpu=True, node="two")
            self.assertIn('instance="two:9100",job="node"', calls[1][1]["query"][0])
            self.assertEqual(host.timestamp, 1000)
            self.assertEqual(host.health(now=1020), "live")
            self.assertEqual(host.health(now=1200), "stale")
            self.assertEqual(host.metrics["cpu.percent"], 0)
            self.assertEqual(host.cores, {"0": 0})
            self.assertNotIn("net.tx_bytes_sec", host.metrics)
            self.assertEqual(host.disks[0].used_pct, 81)
            self.assertIsNone(host.disks[0].free_bytes)
            self.assertEqual(host.gpus[0].util_pct, 0)
            self.assertEqual(host.gpus[0].memory_used_bytes, 1048576)
            self.assertEqual(host.pods[0].phase, "Running")
            self.assertIsNone(host.pods[0].memory_requested_bytes)

            cluster = client.kubernetes()
            self.assertEqual(cluster.timestamp, 1000)
            self.assertFalse(cluster.nodes[0].ready)
            self.assertEqual(cluster.namespaces[0].pods, 1)
            self.assertEqual(cluster.restarts[0].name, "serve")

        with endpoint(lambda *_: (503, {}, {})) as (url, _):
            self.assertEqual(Prometheus(url).sample("two").health(), "down")
        with endpoint(lambda *_: vector()) as (url, _):
            self.assertEqual(Prometheus(url).sample("two").health(), "unavailable")

    def test_endpoint_rejects_redirect_and_preserves_service_counts(self):
        def reply(path, _params):
            if path == "/redirect":
                return 302, {}, {"Location": "/ignored"}
            if path == "/varz":
                return 200, {"version": "2.10", "connections": 0, "out_msgs": 42}, {}
            return 404, {}, {}

        with endpoint(reply) as (url, calls), patch.dict("os.environ", {"MONITOR_FIXTURE_TOKEN": "fixture-only"}):
            with self.assertRaisesRegex(SourceError, "302"):
                JsonEndpoint(url, token_env="MONITOR_FIXTURE_TOKEN").get("/redirect")
            self.assertEqual([path for path, _, _ in calls], ["/redirect"])
            self.assertEqual(calls[0][2]["Authorization"], "Bearer fixture-only")
            snapshot = NatsMonitor(url).sample()
            self.assertEqual(snapshot.connections, 0)
            self.assertEqual(snapshot.out_msgs, 42)
            self.assertIsNone(snapshot.in_msgs)
            self.assertIsNone(snapshot.streams)
            self.assertTrue(snapshot.warnings)

    def test_github_repository_notification_and_activity(self):
        def reply(path, _params):
            repo = {"full_name": "demo/monitor-agent", "open_issues_count": 0}
            if path == "/user/repos":
                return 200, [repo], {}
            if path == "/notifications":
                return 200, [{"subject": {"title": "Check build"}, "repository": repo, "unread": True}], {}
            if path.endswith("/actions/runs"):
                return 200, {"workflow_runs": [{"name": "CI", "conclusion": "failure"}]}, {}
            if path.endswith("/commits"):
                return 200, [{"commit": {"message": "One commit\n\nDetails"}}], {}
            return 404, {}, {}

        with endpoint(reply) as (url, calls), patch.dict("os.environ", {"MONITOR_FIXTURE_TOKEN": "fixture-only"}):
            client = GitHub(url, token_env="MONITOR_FIXTURE_TOKEN")
            self.assertEqual(client.repositories()[0].open_issues, 0)
            self.assertTrue(client.notifications()[0].unread)
            self.assertEqual(client.workflows("demo/monitor-agent", branch="main")[0].conclusion, "failure")
            self.assertEqual(calls[2][1]["branch"], ["main"])
            self.assertEqual(client.commits("demo/monitor-agent")[0].title, "One commit")
            with self.assertRaises(ValueError):
                client.workflows("demo/..")
            self.assertTrue(all(record[2]["Authorization"] == "Bearer fixture-only" for record in calls))


@unittest.skipUnless(importlib.util.find_spec("nats"), "optional NATS client")
class NatsChecks(unittest.IsolatedAsyncioTestCase):
    async def test_connect_receive_and_close(self):
        connected = asyncio.Event()

        async def broker(reader, writer):
            writer.write(b'INFO {"server_id":"fixture","version":"2.10.0","proto":1,"max_payload":1024}\r\n')
            await writer.drain()
            while line := await reader.readline():
                if line.startswith(b"PING"):
                    writer.write(b"PONG\r\n")
                if line.startswith(b"SUB"):
                    _, subject, sid = line.split()
                    payload = b'{"cost":0}'
                    writer.write(b"MSG %s %s %d\r\n%s\r\n" % (subject, sid, len(payload), payload))
                await writer.drain()
            writer.close()
            await writer.wait_closed()
            connected.set()

        server = await asyncio.start_server(broker, "127.0.0.1", 0)
        async with server:
            host, port = server.sockets[0].getsockname()[:2]
            events = nats_events([f"nats://{host}:{port}"], ["monitor.test"], timeout=1)
            try:
                self.assertEqual((await anext(events)).state, "live")
                message = await asyncio.wait_for(anext(events), 1)
                self.assertEqual((message.subject, message.payload), ("monitor.test", {"cost": 0}))
            finally:
                await events.aclose()
            await asyncio.wait_for(connected.wait(), 1)


if __name__ == "__main__":
    unittest.main()
