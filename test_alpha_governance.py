import hashlib
import hmac
import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

from alpha_governance import Alpha, AlphaError, company_record, verify_webhook


class Api(BaseHTTPRequestHandler):
    calls, answers = [], []

    def handle_one(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.calls.append((self.command, self.path, self.headers, json.loads(raw) if raw else None))
        answer = self.answers.pop(0) if self.answers else (200, {})
        if answer == "lost":
            self.close_connection = True
            return
        status, body, *headers = answer
        raw = b"" if status == 304 else json.dumps(body).encode()
        self.send_response(status)
        for name, value in headers[0].items() if headers else ():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = do_DELETE = handle_one

    def log_message(self, *args):
        pass


class Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), Api)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        Api.calls.clear()
        Api.answers.clear()
        self.api = Alpha("secret-key", self.url + "/v1/", timeout=2)
        sleep = patch("alpha_governance.time.sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def test_a_rating(self):
        Api.answers.append((200, {"ticker": "AAPL", "rating": {"grade": "BBB"}}))
        self.assertEqual(self.api.rating("BRK/B")["rating"]["grade"], "BBB")
        method, path, headers, _ = Api.calls[0]
        self.assertEqual((method, path, headers["Authorization"]), ("GET", "/v1/ratings/BRK%2FB", "Bearer secret-key"))
        for bad in ("", "..", None):
            with self.assertRaises(ValueError):
                self.api.rating(bad)

    def test_an_unchanged_answer_comes_from_memory(self):
        Api.answers += [(200, {"sectors": [1]}, {"ETag": '"a"'}), (304, None), (200, {"sectors": [2]}, {"ETag": '"b"'})]
        self.api.sectors()["sectors"].append("changed by the caller")
        self.assertEqual(self.api.sectors(), {"sectors": [1]})
        self.assertEqual(self.api.sectors(), {"sectors": [2]})
        self.assertEqual([c[2].get("If-None-Match") for c in Api.calls], [None, '"a"', '"a"'])

    def test_reads_are_repeated_and_writes_are_not(self):
        Api.answers += ["lost", (503, {}), (200, {"ratings": []})]
        self.assertEqual(self.api.ratings(["AAPL"]), {"ratings": []})
        self.assertEqual(len(Api.calls), 3)
        for write in (lambda: self.api.attest("id"), lambda: self.api.create_webhook("https://x.test", ["rating.changed"])):
            for answer in ("lost", (500, {"error": "internal_error"})):
                Api.calls.clear()
                Api.answers.append(answer)
                with self.assertRaises(AlphaError):
                    write()
                self.assertEqual(len(Api.calls), 1)

    def test_the_daily_limit_is_not_waited_out(self):
        body = {"error": "rate_limit_exceeded", "calls_today": 1001, "limit": 1000, "resets_at": "2026-04-05T00:00:00Z"}
        Api.answers.append((429, body))
        with self.assertRaises(AlphaError) as caught:
            self.api.rating("AAPL")
        self.assertEqual((caught.exception.status, caught.exception.code, caught.exception.body), (429, "rate_limit_exceeded", body))
        self.assertEqual(len(Api.calls), 1)
        self.assertNotIn("secret-key", str(caught.exception))
        Api.answers += [(429, body, {"Retry-After": "7"}), (200, {})]
        self.api.rating("AAPL")
        self.sleep.assert_called_once_with(7)

    def test_new_signals_reads_every_page_before_it_gives_the_checkpoint(self):
        Api.answers += [
            (200, {"signals": [{"id": 1}], "next_cursor": "c1", "has_more": True, "checkpoint": "early"}),
            (200, {"signals": [{"id": 2}], "next_cursor": None, "has_more": False, "checkpoint": "late"}),
        ]
        self.assertEqual(self.api.new_signals("2026-04-03T00:00:00Z"), ([{"id": 1}, {"id": 2}], "late"))
        self.assertIn("cursor=c1", Api.calls[1][1])
        Api.answers.append((200, {"signals": [], "has_more": True}))
        with self.assertRaises(AlphaError) as caught:
            self.api.new_signals("x")
        self.assertEqual(caught.exception.code, "no_cursor")

    def test_bodies_match_the_docs(self):
        self.api.ratings(("AAPL", "MSFT"), include_dimensions=True)
        self.api.attest("uuid", "ISO_42001")
        self.api.create_webhook("https://x.test", ["signal.new"], secret="s")
        self.api.delete_webhook("wh_1")
        self.assertEqual(
            [(c[0], c[1], c[3]) for c in Api.calls],
            [
                ("POST", "/v1/ratings/batch", {"tickers": ["AAPL", "MSFT"], "include_dimensions": True}),
                ("POST", "/v1/attestation", {"company_id": "uuid", "jurisdiction": "ISO_42001"}),
                ("POST", "/v1/webhooks", {"url": "https://x.test", "events": ["signal.new"], "secret": "s"}),
                ("DELETE", "/v1/webhooks/wh_1", None),
            ],
        )

    def test_webhooks(self):
        body = b'{"event": "rating.downgrade"}'
        good = "sha256=" + hmac.new(b"s", body, hashlib.sha256).hexdigest()
        self.assertEqual(verify_webhook(body, good, "s")["event"], "rating.downgrade")
        for signature in (None, "", good[:-1] + "x", "é"):
            with self.assertRaises(AlphaError):
                verify_webhook(body, signature, "s")
        with self.assertRaises(ValueError):
            verify_webhook(body, good, "")

    def test_the_public_record_sends_no_key(self):
        company_record("hp-inc", self.url)
        self.assertEqual(Api.calls[0][1], "/api/public/companies/hp-inc")
        self.assertIsNone(Api.calls[0][2]["Authorization"])

    @unittest.skipUnless(os.environ.get("ALPHA_LIVE"), "set ALPHA_LIVE=1 to call the real public Registry")
    def test_live_public_record(self):
        self.assertIn("identity", company_record("hp-inc"))


if __name__ == "__main__":
    unittest.main()
