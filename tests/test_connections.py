"""Exercise the API's actual HTTP transport against loopback only."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "resources/lib"))

from silo.api import ApiError, UrllibTransport


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def serve(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.calls.append((self.client_address, self.path, self.headers.get("Authorization")))
        if self.path == "/drop":
            self.close_connection = True
            return
        data = json.dumps({"path": self.path}).encode()
        redirect = self.path == "/redirect"
        self.send_response(307 if redirect else 200)
        if redirect:
            self.send_header("Location", "/elsewhere")
        if self.path in ("/close", "/short"):
            self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(data) + (5 if self.path == "/short" else 0)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = serve


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        with patch("silo.connections.getproxies", return_value={}):
            self.transport = UrllibTransport(timeout=2)
        self.server = self.endpoint()
        self.addCleanup(self.transport.opener.close)

    def endpoint(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.calls = []
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        return server

    def request(self, path, method="GET", headers=None, server=None):
        url = "http://127.0.0.1:{}{}".format((server or self.server).server_port, path)
        return self.transport.request(method, url, headers or {}, {} if method == "POST" else None)

    def test_reuses_only_complete_responses_and_sends_fresh_headers(self):
        self.request("/one", headers={"Authorization": "one"})
        self.request("/two", "POST", {"Authorization": "two"})
        self.request("/close")
        self.request("/another")
        calls = self.server.calls
        self.assertEqual(len({entry[0] for entry in calls[:3]}), 1)
        self.assertNotEqual(calls[2][0], calls[3][0])
        self.assertEqual([entry[2] for entry in calls], ["one", "two", None, None])

    def test_no_cross_origin_reuse_redirect_or_automatic_post_replay(self):
        other = self.endpoint()
        self.assertEqual(self.request("/redirect", headers={"Authorization": "one"})[0], 307)
        self.request("/second", server=other)
        with self.assertRaises(ApiError):
            self.request("/drop", "POST")
        self.assertEqual([entry[1] for entry in self.server.calls], ["/redirect", "/drop"])
        self.assertEqual(other.calls[0][1:], ("/second", None))

    def test_incomplete_response_is_not_returned_even_when_json_is_valid(self):
        with self.assertRaises(ApiError) as raised:
            self.request("/short")
        self.assertEqual(raised.exception.code, "connection_failed")
        self.assertEqual(self.request("/next")[2], {"path": "/next"})

    def test_lost_reused_socket_only_retries_one_read(self):
        self.request("/one")
        with self.assertRaises(ApiError):
            self.request("/drop")
        self.assertEqual([entry[1] for entry in self.server.calls], ["/one", "/drop", "/drop"])
