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


    def test_command_failure_is_logged_with_command_id_and_journaled(self):
        message = SimpleNamespace(topic="holiday/skeleton/say/set", payload=b"hi")
        journal = mock.Mock()
        with mock.patch.multiple(
            runtime,
            _enqueue=mock.Mock(side_effect=RuntimeError("boom")),
            _event_journal_record=journal,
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
        ):
            with self.assertLogs("holiday_skeleton.mqtt", level="INFO") as logs:
                runtime._on_message(None, None, message)

        self.assertEqual(enqueue.call_count, 1)
        self.assertEqual(len(logs.output), 2)
        self.assertTrue(any("[cmd " in line and "received" in line for line in logs.output))
        self.assertTrue(any("[cmd " in line and "handled" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
