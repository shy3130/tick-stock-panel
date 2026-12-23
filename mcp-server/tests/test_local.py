import os
import subprocess
import sys
import unittest

from tsp_mcp_server import server


class LocalMcpTest(unittest.TestCase):
    def test_only_explicit_loopback_origins(self):
        for raw, expected in (
            ("http://127.0.0.1:3018/", "http://127.0.0.1:3018"),
            ("http://LOCALHOST:3001", "http://127.0.0.1:3001"),
            ("https://[::1]", "https://[::1]"),
        ):
            self.assertEqual(server._local_base(raw), expected)
        for raw in (
            "", "http://0.0.0.0", "http://192.168.1.42", "https://panel.example",
            "http://localhost.example", "http://127.0.0.1@panel.example",
            "http://user@localhost", "http://[::]", "http://[::ffff:10.0.0.1]",
            "http://localhost/path", "http://localhost?q=1", "http://localhost#fragment",
            "ftp://localhost", "http://localhost:0", "http://localhost:65536",
        ):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                server._local_base(raw)

    def test_no_proxy_or_redirects(self):
        self.assertFalse(server._client.trust_env)
        self.assertFalse(server._client.follow_redirects)

    def test_fail_closed_at_startup(self):
        for base, token, field in (
            ("https://remote.example", "tspmcp_dummy", "TSP_BASE"),
            ("http://127.0.0.1", "tsp_dummy", "TSP_TOKEN"),
        ):
            result = subprocess.run(
                [sys.executable, "-m", "tsp_mcp_server.server"],
                env={**os.environ, "TSP_BASE": base, "TSP_TOKEN": token},
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(field, result.stderr)
            self.assertNotIn(token, result.stderr)
