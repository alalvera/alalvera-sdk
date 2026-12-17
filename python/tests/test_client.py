"""The Python SDK against a real local HTTP server that answers the way
docs/api-v1.md says POST /v1/conversations answers. Mirrors
test/sdk-js.test.ts.

Backoff and timeouts are injected small so the suite stays fast; the one slow
test is Retry-After, which has to wait the second the server asks for.
"""

import json
import logging
import os
import sys
import threading
import time
import unittest
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from alalvera import SCHEMA, Alalvera, AlalveraError, __version__, redact_text  # noqa: E402

KEY = "alv_live_testkey"
QUEUED = {"status": 202, "body": {"status": "queued", "conversation_id": "c1", "duplicate": False}}
CASES = json.loads((Path(__file__).resolve().parents[2] / "testdata" / "redaction.json").read_text(encoding="utf-8"))

# The developer's own environment must not leak into the tests.
for _name in ("ALALVERA_API_KEY", "ALALVERA_API_URL", "ALALVERA_DISABLED"):
    os.environ.pop(_name, None)


class FakeApi:
    """Answers with script[n] for the n-th request (the last entry repeats).
    An entry is {"status", "body", "headers"}, "hang" or "destroy"."""

    def __init__(self, script):
        self.script = script
        self.received = []
        self.release = threading.Event()
        api = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                api.received.append(
                    {
                        "path": self.path,
                        "headers": {name.lower(): value for name, value in self.headers.items()},
                        "body": body,
                        "at": time.monotonic(),
                    }
                )
                reply = api.script[min(len(api.received), len(api.script)) - 1]
                if reply == "hang":
                    api.release.wait(30)
                    self.close_connection = True
                    return
                if reply == "destroy":
                    self.close_connection = True
                    return
                data = json.dumps(reply.get("body", {})).encode("utf-8")
                self.send_response(reply["status"])
                for name, value in reply.get("headers", {}).items():
                    self.send_header(name, value)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        # A short poll interval: shutdown() waits up to one interval.
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()

    def body(self, index=0):
        return json.loads(self.received[index]["body"].decode("utf-8"))


def conversation(external_id="conv-1042"):
    return {
        "external_id": external_id,
        "ended_at": "2026-11-02T10:15:00Z",
        "messages": [
            {"id": "m1", "role": "customer", "text": "How long is delivery?", "sent_at": "2026-11-02T10:12:00Z"},
            {"id": "m2", "role": "bot", "text": "Delivery takes 3 to 5 business days.", "sent_at": "2026-11-02T10:12:05Z"},
        ],
    }


class Base(unittest.TestCase):
    def setUp(self):
        self.apis = []
        self.clients = []

    def tearDown(self):
        for client in self.clients:
            client.close(0.05)
        for api in self.apis:
            api.close()

    def api(self, script):
        api = FakeApi(script)
        self.apis.append(api)
        return api

    def client(self, url, **options):
        errors = []
        settings = dict(api_key=KEY, base_url=url, retry_base=0.005, retry_max=0.02, timeout=2, on_error=errors.append)
        settings.update(options)
        client = Alalvera(**settings)
        self.clients.append(client)
        return client, errors


class NeverBlocksOrBreaks(Base):
    def test_send_returns_in_under_5_ms_while_the_server_hangs(self):
        api = self.api(["hang"])
        client, _ = self.client(api.url, timeout=10)
        client.send_conversation(**conversation("warm-up"))
        started = time.perf_counter()
        result = client.send_conversation(**conversation())
        elapsed = (time.perf_counter() - started) * 1000
        self.assertIsNone(result)
        self.assertLess(elapsed, 5, "send_conversation took %.2f ms" % elapsed)

    def test_a_transport_that_raises_never_escapes_and_is_retried(self):
        client, errors = self.client("http://127.0.0.1:9", max_attempts=2)
        calls = []

        class Broken:
            def open(self, *args, **kwargs):
                calls.append(1)
                raise RuntimeError("boom")

        client._opener = Broken()
        client.send_conversation(**conversation())
        self.assertTrue(client.flush(2))
        self.assertEqual(len(calls), 2)
        self.assertEqual([error.code for error in errors], ["network_error"])
        self.assertEqual(errors[0].attempts, 2)
        result = client.test()
        self.assertEqual((result["ok"], result["status"], result["error"]), (False, 0, "network_error"))

    def test_an_on_error_handler_that_raises_does_not_reach_the_caller(self):
        def handler(error):
            raise RuntimeError("handler bug")

        client = Alalvera(api_key=KEY, base_url="http://127.0.0.1:9", on_error=handler)
        self.clients.append(client)
        client.send_conversation(None)
        client.conversation("x").customer(42).end()

    def test_malformed_input_is_reported_and_dropped_never_raised_or_sent(self):
        api = self.api([QUEUED])
        client, errors = self.client(api.url)
        bad = [
            {},
            {"external_id": None, "messages": []},
            {"external_id": "", "messages": []},
            {"external_id": "x", "messages": "hello"},
            {"external_id": "x", "ended_at": "not a date", "messages": [{"role": "bot", "text": "hi"}]},
            {"external_id": "x", "messages": [{"role": "user", "text": "hi"}]},
            {"external_id": "x", "messages": [{"role": "bot", "text": 5}]},
            {"external_id": "x", "messages": [{"role": "bot", "text": "hi", "sent_at": "yesterday-ish"}]},
            {"external_id": "x", "messages": [{"id": "a", "role": "bot", "text": "hi"}, {"id": "a", "role": "customer", "text": "yo"}]},
            {"external_id": "x", "messages": [None]},
            {"external_id": "x", "messages": [{"role": "bot", "text": "hi"}], "externalId": "typo"},
        ]
        for arguments in bad:
            client.send_conversation(**arguments)
        client.send_conversation("positional", None, [{"role": "bot", "text": "hi", "sent_at": object()}])
        self.assertTrue(client.flush(1))
        self.assertEqual(api.received, [])
        self.assertEqual(len(errors), len(bad) + 1)
        for error in errors:
            self.assertIsInstance(error, AlalveraError)
            self.assertEqual(error.code, "invalid_conversation")

    def test_a_conversation_with_no_messages_is_not_sent_and_is_not_an_error(self):
        api = self.api([QUEUED])
        client, errors = self.client(api.url)
        client.send_conversation("empty", None, [])
        self.assertTrue(client.flush(1))
        self.assertEqual(api.received, [])
        self.assertEqual(errors, [])

    def test_without_on_error_the_same_kind_of_problem_is_logged_once(self):
        client = Alalvera(api_key=KEY, base_url="http://127.0.0.1:9")
        self.clients.append(client)
        with self.assertLogs("alalvera", level=logging.WARNING) as logs:
            for _ in range(5):
                client.send_conversation("", None, [])
        self.assertEqual(len(logs.output), 1)
        self.assertIn("[alalvera] external_id is missing", logs.output[0])


class TheRequestIsTheContracts(Base):
    def test_body_headers_and_path(self):
        api = self.api([QUEUED])
        client, errors = self.client(api.url + "/")
        client.send_conversation(**conversation())
        self.assertTrue(client.flush(2))
        self.assertEqual(errors, [])
        self.assertEqual(len(api.received), 1)
        request = api.received[0]
        self.assertEqual(request["path"], "/v1/conversations")
        self.assertEqual(request["headers"]["authorization"], "Bearer " + KEY)
        self.assertEqual(request["headers"]["content-type"], "application/json")
        self.assertEqual(request["headers"]["user-agent"], "alalvera-python/" + __version__)
        self.assertEqual([name for name in request["headers"] if name.startswith("x-")], [])
        self.assertEqual(
            api.body(),
            {
                "schema": SCHEMA,
                "platform": "sdk",
                "external_id": "conv-1042",
                "ended_at": "2026-11-02T10:15:00.000Z",
                "messages": [
                    {"id": "m1", "role": "customer", "text": "How long is delivery?", "sent_at": "2026-11-02T10:12:00.000Z"},
                    {"id": "m2", "role": "bot", "text": "Delivery takes 3 to 5 business days.", "sent_at": "2026-11-02T10:12:05.000Z"},
                ],
            },
        )

    def test_platform_datetime_and_epoch_inputs_and_defaults(self):
        api = self.api([QUEUED])
        client, _ = self.client(api.url, platform="support-bot")
        ended = datetime(2026, 11, 2, 10, 15, tzinfo=timezone.utc)
        client.send_conversation(
            1042,
            ended,
            [
                {"role": "customer", "text": "Hi", "sent_at": ended.timestamp() - 180},
                {"role": "bot", "text": "Hello"},
            ],
        )
        before = time.time()
        client.send_conversation("no-end", None, [{"role": "bot", "text": "Hello"}])
        self.assertTrue(client.flush(2))
        first = api.body(0)
        self.assertEqual(first["platform"], "support-bot")
        self.assertEqual(first["external_id"], "1042")
        self.assertEqual(
            first["messages"],
            [
                {"id": "m1", "role": "customer", "text": "Hi", "sent_at": "2026-11-02T10:12:00.000Z"},
                {"id": "m2", "role": "bot", "text": "Hello", "sent_at": "2026-11-02T10:15:00.000Z"},
            ],
        )
        second = api.body(1)
        ended_second = datetime.strptime(second["ended_at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
        self.assertGreaterEqual(ended_second.timestamp(), before - 1)


class RetriesFollowTheContract(Base):
    def test_a_500_is_retried_then_delivered(self):
        api = self.api([{"status": 500, "body": {"error": "internal_error"}}, QUEUED])
        client, errors = self.client(api.url)
        client.send_conversation(**conversation())
        self.assertTrue(client.flush(2))
        self.assertEqual(len(api.received), 2)
        self.assertEqual(errors, [])
        self.assertEqual(api.received[0]["body"], api.received[1]["body"])

    def test_a_dropped_connection_is_retried_as_a_network_error(self):
        api = self.api(["destroy", QUEUED])
        client, errors = self.client(api.url)
        client.send_conversation(**conversation())
        self.assertTrue(client.flush(2))
        self.assertEqual(len(api.received), 2)
        self.assertEqual(errors, [])

    def test_a_server_that_does_not_answer_in_time_is_retried(self):
        api = self.api(["hang", QUEUED])
        client, errors = self.client(api.url, timeout=0.2)
        client.send_conversation(**conversation())
        self.assertTrue(client.flush(3))
        self.assertEqual(len(api.received), 2)
        self.assertEqual(errors, [])

    def test_a_429_waits_the_retry_after_seconds(self):
        api = self.api([{"status": 429, "body": {"error": "rate_limited"}, "headers": {"Retry-After": "1"}}, QUEUED])
        client, errors = self.client(api.url)
        client.send_conversation(**conversation())
        self.assertTrue(client.flush(5))
        self.assertEqual(len(api.received), 2)
        gap = api.received[1]["at"] - api.received[0]["at"]
        self.assertGreaterEqual(gap, 0.95, "retried after %.3f s, Retry-After asked for 1" % gap)
        self.assertEqual(errors, [])

    def test_gives_up_after_max_attempts_and_reports_once(self):
        api = self.api([{"status": 503, "body": {"error": "internal_error"}}])
        client, errors = self.client(api.url, max_attempts=3)
        client.send_conversation(**conversation())
        self.assertTrue(client.flush(3))
        self.assertEqual(len(api.received), 3)
        self.assertEqual(len(errors), 1)
        self.assertEqual((errors[0].code, errors[0].status, errors[0].attempts, errors[0].external_id), ("server_error", 503, 3, "conv-1042"))

    def test_400_402_413_415_are_not_retried(self):
        for status, code in ((400, "invalid_conversation"), (402, "subscription_inactive"), (413, "too_large"), (415, "unsupported_media_type")):
            with self.subTest(status=status):
                api = self.api([{"status": status, "body": {"error": code, "message": "no"}}, QUEUED])
                client, errors = self.client(api.url)
                client.send_conversation(**conversation())
                self.assertTrue(client.flush(2))
                self.assertEqual(len(api.received), 1)
                self.assertEqual([(error.code, error.status) for error in errors], [(code, status)])

    def test_a_redirect_is_reported_not_followed(self):
        api = self.api([{"status": 301, "headers": {"Location": "/elsewhere"}}, QUEUED])
        client, errors = self.client(api.url)
        client.send_conversation(**conversation())
        self.assertTrue(client.flush(2))
        self.assertEqual(len(api.received), 1)
        self.assertEqual(errors[0].code, "http_301")

    def test_after_a_401_nothing_more_is_sent_and_it_is_reported_once(self):
        api = self.api([{"status": 401, "body": {"error": "invalid_api_key", "message": "Unknown key."}}, QUEUED])
        client, errors = self.client(api.url)
        client.send_conversation(**conversation("a"))
        self.assertTrue(client.flush(2))
        client.send_conversation(**conversation("b"))
        client.conversation("c").customer("Hi").bot("Hello").end()
        self.assertTrue(client.flush(2))
        result = client.test()
        self.assertEqual(len(api.received), 1)
        self.assertEqual([(error.code, error.status) for error in errors], [("invalid_api_key", 401)])
        self.assertEqual(result, {"ok": False, "status": 401, "error": "invalid_api_key", "message": "Unknown key."})


class QueueAndFlush(Base):
    def test_a_full_queue_drops_the_new_conversation_and_reports_it(self):
        api = self.api(["hang"])
        client, errors = self.client(api.url, max_queue=2, timeout=10)
        for external_id in ("a", "b", "c", "d"):
            client.send_conversation(**conversation(external_id))
        self.assertEqual([(error.code, error.external_id) for error in errors], [("queue_full", "c"), ("queue_full", "d")])

    def test_flush_returns_true_at_once_when_nothing_is_queued(self):
        client, _ = self.client("http://127.0.0.1:9")
        self.assertTrue(client.flush())

    def test_flush_returns_false_at_its_timeout_while_the_server_hangs(self):
        api = self.api(["hang"])
        client, _ = self.client(api.url, timeout=10)
        client.send_conversation(**conversation())
        started = time.monotonic()
        self.assertFalse(client.flush(0.2))
        elapsed = time.monotonic() - started
        self.assertTrue(0.18 <= elapsed < 1.5, "flush took %.3f s" % elapsed)

    def test_close_stops_the_client(self):
        api = self.api([QUEUED])
        client, _ = self.client(api.url)
        client.send_conversation(**conversation("a"))
        self.assertTrue(client.close(2))
        client.send_conversation(**conversation("b"))
        self.assertTrue(client.flush(0.5))
        self.assertEqual(len(api.received), 1)


class TestCall(Base):
    def test_a_200_test_ok_answer_is_ok_and_the_request_says_test(self):
        api = self.api([{"status": 200, "body": {"status": "test_ok"}}])
        client, errors = self.client(api.url)
        self.assertEqual(client.test(), {"ok": True, "status": 200, "error": None, "message": None})
        body = api.body()
        self.assertIs(body["test"], True)
        self.assertEqual(body["schema"], SCHEMA)
        self.assertEqual(len(body["messages"]), 2)
        self.assertEqual(errors, [])

    def test_a_401_answer_is_not_ok_names_the_error_and_stops_the_client(self):
        api = self.api([{"status": 401, "body": {"error": "invalid_api_key", "message": "Unknown key."}}, QUEUED])
        client, errors = self.client(api.url)
        self.assertEqual(client.test(), {"ok": False, "status": 401, "error": "invalid_api_key", "message": "Unknown key."})
        client.send_conversation(**conversation())
        client.flush(0.5)
        self.assertEqual(len(api.received), 1)
        self.assertEqual(len(errors), 1)


class SwitchedOff(Base):
    def test_no_key_no_request_no_raise_one_report(self):
        api = self.api([QUEUED])
        errors = []
        client = Alalvera(base_url=api.url, on_error=errors.append)
        self.clients.append(client)
        client.send_conversation(**conversation("a"))
        client.send_conversation(**conversation("b"))
        client.conversation("c").customer("Hi").bot("Hello").end()
        self.assertTrue(client.flush(0.5))
        result = client.test()
        self.assertEqual(api.received, [])
        self.assertEqual([error.code for error in errors], ["disabled"])
        self.assertEqual((result["ok"], result["error"]), (False, "disabled"))

    def test_the_key_and_the_url_come_from_the_environment(self):
        api = self.api([QUEUED])
        with mock.patch.dict(os.environ, {"ALALVERA_API_KEY": KEY, "ALALVERA_API_URL": api.url}):
            client = Alalvera(retry_base=0.005)
        self.clients.append(client)
        client.send_conversation(**conversation())
        self.assertTrue(client.flush(2))
        self.assertEqual(api.received[0]["headers"]["authorization"], "Bearer " + KEY)

    def test_disabled_true_or_alalvera_disabled_sends_nothing_even_with_a_key(self):
        api = self.api([QUEUED])
        client, errors = self.client(api.url, disabled=True)
        client.send_conversation(**conversation())
        with mock.patch.dict(os.environ, {"ALALVERA_DISABLED": "1"}):
            from_env, env_errors = self.client(api.url)
            overridden, _ = self.client(api.url, disabled=False)
        from_env.send_conversation(**conversation())
        overridden.send_conversation(**conversation())
        self.assertTrue(overridden.flush(2))
        self.assertEqual(errors[0].code, "disabled")
        self.assertEqual(env_errors[0].code, "disabled")
        self.assertEqual(len(api.received), 1, "only the client with disabled=False sent")


class Redaction(Base):
    def test_prices_percentages_day_counts_thresholds_and_short_numbers_are_kept(self):
        for text in CASES["kept"]:
            self.assertEqual(redact_text(text), text)

    def test_emails_cards_and_phones_are_replaced(self):
        for case in CASES["redacted"]:
            self.assertEqual(redact_text(case["in"]), case["out"], case["in"])

    def test_the_default_applies_before_sending_false_sends_as_is_a_function_replaces_it(self):
        api = self.api([QUEUED])
        text = "Email jane@example.com or call +1 415 555 0134; the $49.99 hoodie ships in 3 to 5 business days, 10% off over $100."
        redacted = "Email [email] or call [phone]; the $49.99 hoodie ships in 3 to 5 business days, 10% off over $100."
        messages = [{"role": "customer", "text": text}, {"role": "bot", "text": text}]
        seen = []

        def shout(value, message):
            seen.append(message["role"])
            return value.upper()

        by_default, _ = self.client(api.url)
        off, _ = self.client(api.url, redact=False)
        custom, _ = self.client(api.url, redact=shout)
        for client in (by_default, off, custom):
            client.send_conversation("r", None, messages)
            self.assertTrue(client.flush(2))
        texts = [[message["text"] for message in api.body(index)["messages"]] for index in range(3)]
        self.assertEqual(texts, [[redacted, redacted], [text, text], [text.upper(), text.upper()]])
        self.assertEqual(seen, ["customer", "bot"])

    def test_a_redact_function_that_raises_drops_the_conversation(self):
        api = self.api([QUEUED])

        def broken(value, message):
            raise ValueError("nope")

        client, errors = self.client(api.url, redact=broken)
        client.send_conversation(**conversation())
        self.assertTrue(client.flush(0.5))
        self.assertEqual(api.received, [])
        self.assertEqual(errors[0].code, "redact_failed")


class Recorder(Base):
    def test_builds_valid_messages_and_end_sends_once(self):
        api = self.api([QUEUED])
        client, errors = self.client(api.url)
        before = time.time()
        recording = client.conversation("chat-7")
        recording.customer("Do you ship to Canada?").bot("Yes, in 5 to 8 business days.").human_agent("Hi, Ana here.")
        recording.end()
        recording.end()
        recording.bot("too late")
        self.assertTrue(client.flush(2))
        self.assertEqual(len(api.received), 1)
        body = api.body()
        self.assertEqual(body["external_id"], "chat-7")
        self.assertEqual(
            [(m["id"], m["role"], m["text"]) for m in body["messages"]],
            [("m1", "customer", "Do you ship to Canada?"), ("m2", "bot", "Yes, in 5 to 8 business days."), ("m3", "human_agent", "Hi, Ana here.")],
        )
        for message in body["messages"]:
            self.assertRegex(message["sent_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
            sent = datetime.strptime(message["sent_at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
            self.assertGreaterEqual(sent.timestamp(), before - 1)
        self.assertGreaterEqual(body["ended_at"], body["messages"][2]["sent_at"])
        self.assertEqual([error.code for error in errors], ["invalid_conversation"])

    def test_a_recorder_that_recorded_nothing_sends_nothing(self):
        api = self.api([QUEUED])
        client, errors = self.client(api.url)
        client.conversation("silent").end()
        self.assertTrue(client.flush(0.5))
        self.assertEqual(api.received, [])
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
