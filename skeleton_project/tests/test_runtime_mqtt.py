import unittest
from types import SimpleNamespace
from unittest import mock

import skeleton_all_in_one_mqtt as runtime


class MqttSecurityTests(unittest.TestCase):
    def test_tls_and_credentials_are_applied_before_connect(self):
        client = mock.Mock()
        with mock.patch.multiple(
            runtime,
            MQTT_USER="skeleton",
            MQTT_PASS="secret",
            MQTT_TLS=True,
            MQTT_CA_CERT="/tmp/ca.pem",
            MQTT_CERTFILE=None,
            MQTT_KEYFILE=None,
        ):
            runtime._configure_mqtt_security(client)

        client.username_pw_set.assert_called_once_with("skeleton", "secret")
        client.tls_set.assert_called_once_with(
            ca_certs="/tmp/ca.pem",
            certfile=None,
            keyfile=None,
        )

    def test_oversized_command_payload_is_rejected(self):
        message = SimpleNamespace(
            topic="holiday/skeleton/say/set",
            payload=b"x" * 65,
        )
        enqueue = mock.Mock()
        journal = mock.Mock()
        with mock.patch.multiple(
            runtime,
            MQTT_MAX_PAYLOAD_BYTES=64,
            _enqueue=enqueue,
            _event_journal_record=journal,
        ):
            runtime._on_message(None, None, message)

        enqueue.assert_not_called()
        journal.assert_called_once()

    def _send(self, topic, payload, **patches):
        enqueue = mock.Mock()
        journal = mock.Mock()
        with mock.patch.multiple(
            runtime, _enqueue=enqueue, _event_journal_record=journal, **patches
        ):
            runtime._on_message(
                None, None, SimpleNamespace(topic=topic, payload=payload)
            )
        return enqueue, journal

    def test_overlong_say_text_is_rejected(self):
        enqueue, journal = self._send(
            "holiday/skeleton/say/set", b"x" * 11, SAY_MAX_CHARS=10
        )
        enqueue.assert_not_called()
        journal.assert_called_once()

    def test_say_requests_are_rate_limited(self):
        patches = dict(SAY_MAX_CHARS=10, SAY_MIN_INTERVAL_SEC=1000.0)
        with mock.patch.object(runtime, "_say_last_accepted", float("-inf")):
            first, _ = self._send("holiday/skeleton/say/set", b"hi", **patches)
            second, journal = self._send("holiday/skeleton/say/set", b"hi", **patches)
        first.assert_called_once()
        second.assert_not_called()
        journal.assert_called_once()

    def test_bad_volume_is_journaled(self):
        enqueue, journal = self._send("holiday/skeleton/volume/set", b"loud")
        enqueue.assert_not_called()
        journal.assert_called_once()


class OllamaUrlTests(unittest.TestCase):
    def test_loopback_and_allow_listed_hosts_accepted(self):
        for url in ("http://127.0.0.1:11434/api/chat", "http://localhost/api/chat"):
            self.assertEqual(runtime.validated_ollama_url(url), url)
        url = "http://ollama.lan/api/chat"
        self.assertEqual(runtime.validated_ollama_url(url, ["ollama.lan"]), url)

    def test_other_hosts_refused(self):
        with self.assertRaises(ValueError):
            runtime.validated_ollama_url("http://evil.example/api/chat")

    def test_command_failure_is_logged_with_command_id_and_journaled(self):
        message = SimpleNamespace(topic="holiday/skeleton/say/set", payload=b"hi")
        journal = mock.Mock()
        with mock.patch.multiple(
            runtime,
            _enqueue=mock.Mock(side_effect=RuntimeError("boom")),
            _event_journal_record=journal,
            # The say rate limit keeps the time of the last accepted say in the module; start from "never"
            # so this test neither depends on nor leaks into the others.
            _say_last_accepted=float("-inf"),
        ):
            with self.assertLogs("holiday_skeleton.mqtt", level="INFO") as logs:
                runtime._on_message(None, None, message)

        self.assertTrue(all("[cmd " in line for line in logs.output))
        self.assertTrue(any("failed" in line for line in logs.output))
        journal.assert_called_once()
        self.assertEqual(journal.call_args.args[1], "command_failed")

    def test_successful_command_is_logged_with_command_id(self):
        message = SimpleNamespace(topic="holiday/skeleton/say/set", payload=b"hello")
        enqueue = mock.Mock()
        with mock.patch.multiple(
            runtime,
            _enqueue=enqueue,
            _say_last_accepted=float("-inf"),
        ):
            with self.assertLogs("holiday_skeleton.mqtt", level="INFO") as logs:
                runtime._on_message(None, None, message)

        self.assertEqual(enqueue.call_count, 1)
        self.assertEqual(len(logs.output), 2)
        self.assertTrue(any("[cmd " in line and "received" in line for line in logs.output))
        self.assertTrue(any("[cmd " in line and "handled" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
