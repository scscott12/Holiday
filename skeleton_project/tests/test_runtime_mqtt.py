import json
import os
import runpy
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

    def test_tls_is_on_by_default_with_the_tls_port(self):
        env = {k: v for k, v in os.environ.items() if k not in ("MQTT_TLS", "MQTT_PORT")}
        with mock.patch.dict(os.environ, env, clear=True):
            namespace = runpy.run_path(runtime.__file__, run_name="tls_default_check")

        self.assertTrue(namespace["MQTT_TLS"])
        self.assertEqual(namespace["MQTT_PORT"], 8883)

    def test_last_error_topics_are_redacted_before_publish(self):
        client = mock.Mock()
        with mock.patch.object(runtime, "mqttc", client):
            runtime.mqtt_pub(
                "settings/last_error",
                "cannot reach mqtt://skeleton:hunter2@10.0.0.5 password=hunter2",
                retain=True,
            )

        payload = client.publish.call_args.args[1]
        self.assertNotIn("hunter2", payload)
        self.assertIn("[redacted]", payload)


class MqttCommandTokenTests(unittest.TestCase):
    def _send(self, topic, payload, token="s3cret"):
        message = SimpleNamespace(
            topic=f"holiday/skeleton/{topic}",
            payload=payload.encode("utf-8"),
        )
        enqueue = mock.Mock()
        maintenance = mock.Mock()
        journal = mock.Mock()
        with mock.patch.multiple(
            runtime,
            MQTT_COMMAND_TOKEN=token,
            _enqueue=enqueue,
            _request_maintenance_mode=maintenance,
            _record_maintenance_result=mock.Mock(),
            _event_journal_record=journal,
        ):
            runtime._on_message(None, None, message)
        return enqueue, maintenance, journal

    def test_restart_without_token_is_rejected(self):
        enqueue, _maintenance, journal = self._send("restart/set", "PRESS")

        enqueue.assert_not_called()
        self.assertEqual(journal.call_args.args[1], "command_rejected")

    def test_restart_with_wrong_token_is_rejected(self):
        enqueue, _maintenance, _journal = self._send(
            "restart/set", json.dumps({"token": "guess"})
        )

        enqueue.assert_not_called()

    def test_restart_is_refused_when_no_token_is_configured(self):
        enqueue, _maintenance, _journal = self._send(
            "restart/set", json.dumps({"token": ""}), token=""
        )

        enqueue.assert_not_called()

    def test_restart_with_token_is_queued(self):
        enqueue, _maintenance, _journal = self._send(
            "restart/set", json.dumps({"token": "s3cret"})
        )

        enqueue.assert_called_once_with(runtime.EventKind.RESTART)

    def test_maintenance_unlock_without_token_is_rejected(self):
        _enqueue, maintenance, journal = self._send("maintenance/set", "OFF")

        maintenance.assert_not_called()
        journal.assert_called_once()

    def test_maintenance_unlock_with_token_is_requested(self):
        _enqueue, maintenance, _journal = self._send(
            "maintenance/set", json.dumps({"token": "s3cret", "value": "OFF"})
        )

        maintenance.assert_called_once_with("OFF")

    def test_maintenance_lock_stays_available_without_token(self):
        _enqueue, maintenance, _journal = self._send("maintenance/set", "ON")

        maintenance.assert_called_once_with("ON")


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
