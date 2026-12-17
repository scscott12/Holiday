import hashlib
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from holiday_skeleton.deployment import (
    DEPENDENCY_INSTALL_TIMEOUT_SECONDS,
    DeploymentError,
    DeploymentPaths,
    HARDWARE_DEPENDENCY_MODULES,
    ReleaseDeployer,
    RUNTIME_DEPENDENCY_CHECK,
    SAFE_RUNTIME_DEPENDENCY_MODULES,
    SystemdManager,
    _copy_path_metadata,
    verify_package_signature,
    verify_signature,
    validate_runtime_dependencies,
    validate_release_id,
)


class FakeSystemd(SystemdManager):
    def __init__(self, start_failures=None):
        super().__init__("holiday-skeleton")
        self.events = []
        self.start_failures = list(start_failures or [])

    @staticmethod
    def command_available(name):
        return True

    def stop(self, timeout=30.0):
        self.events.append("stop")

    def daemon_reload(self):
        self.events.append("daemon-reload")

    def start_and_verify(self, timeout, settle_seconds):
        self.events.append("start-and-verify")
        if self.start_failures and self.start_failures.pop(0):
            raise DeploymentError("simulated readiness failure")


class RecordingSystemd(FakeSystemd):
    def __init__(self):
        super().__init__()
        self.commands = []

    @staticmethod
    def command_available(name):
        return name != "systemd-analyze"

    def run(self, arguments, **kwargs):
        self.commands.append((arguments, kwargs))
        return subprocess.CompletedProcess(arguments, 0, stdout="", stderr="")


class TestReleaseDeployer(ReleaseDeployer):
    def _prepare_runtime(self, release):
        python = release / "venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        os.symlink("/usr/bin/python3", python)


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.source = self.root / "source"
        self.prefix = self.root / "opt" / "holiday-skeleton"
        self.state = self.root / "state" / "holiday-skeleton"
        self.unit = self.root / "etc" / "holiday-skeleton.service"
        self._make_source()

    def tearDown(self):
        self.temporary.cleanup()

    def _make_source(self):
        (self.source / "holiday_skeleton").mkdir(parents=True)
        (self.source / "systemd").mkdir()
        (self.source / "holiday_skeleton" / "__init__.py").write_text(
            '"""test package"""\n', encoding="utf-8"
        )
        (self.source / "skeleton_all_in_one_mqtt.py").write_text(
            "VALUE = 1\n", encoding="utf-8"
        )
        (self.source / "requirements.txt").write_text("", encoding="utf-8")
        (self.source / "personalities.json").write_text(
            '{"personalities": []}\n', encoding="utf-8"
        )
        (self.source / "scenes.json").write_text(
            '{"scenes": []}\n', encoding="utf-8"
        )
        (self.source / "systemd" / "holiday-skeleton.service").write_text(
            "[Service]\n"
            "User=scscott\n"
            "Group=scscott\n"
            "WorkingDirectory=/opt/holiday-skeleton/current\n"
            "ExecStart=/opt/holiday-skeleton/current/venv/bin/python "
            "/opt/holiday-skeleton/current/skeleton_all_in_one_mqtt.py\n",
            encoding="utf-8",
        )

    def _deployer(self, systemd=None, service_user="pi"):
        return TestReleaseDeployer(
            DeploymentPaths(
                source=self.source,
                prefix=self.prefix,
                state_directory=self.state,
                service_unit=self.unit,
                service_user=service_user,
            ),
            systemd=systemd or FakeSystemd(),
            minimum_free_bytes=0,
            settle_seconds=0,
            now=lambda: "2026-08-02T12:00:00+00:00",
        )

    def test_rendered_unit_runs_as_the_chosen_user_and_group(self):
        unit = self._deployer(service_user="alice_1-b")._render_unit(self.source)
        lines = unit.decode("utf-8").splitlines()
        self.assertIn("User=alice_1-b", lines)
        self.assertIn("Group=alice_1-b", lines)
        self.assertNotIn("scscott", unit.decode("utf-8"))

    def test_unsafe_service_users_are_refused(self):
        for user in ("", "root", "bad name", "bad\nname", "Upper", "1abc", "a" * 33):
            with self.subTest(user=user):
                with self.assertRaises(DeploymentError):
                    self._deployer(service_user=user)._render_unit(self.source)

    def test_deploy_script_defaults_service_user_from_sudo_user(self):
        import importlib.util

        script = Path(__file__).resolve().parents[1] / "scripts" / "deploy_release.py"
        spec = importlib.util.spec_from_file_location("deploy_release_script", script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with mock.patch.dict(os.environ, {"SUDO_USER": "carol"}):
            self.assertEqual(module.parser().parse_args([]).service_user, "carol")
            self.assertEqual(
                module.parser().parse_args(["--service-user", "dave"]).service_user,
                "dave",
            )
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(module.parser().parse_args([]).service_user)

    def _legacy_install(self):
        self.prefix.mkdir(parents=True, exist_ok=True)
        self.state.mkdir(parents=True, exist_ok=True)
        self.unit.parent.mkdir(parents=True, exist_ok=True)
        self.unit.write_text("legacy unit\n", encoding="utf-8")
        (self.prefix / "personalities.json").write_text(
            '{"personalities": ["custom"]}\n', encoding="utf-8"
        )
        (self.prefix / "scenes.json").write_text(
            '{"scenes": ["custom"]}\n', encoding="utf-8"
        )
        (self.prefix / "sounds").mkdir()
        (self.prefix / "sounds" / "custom.wav").write_bytes(b"RIFF-custom")
        (self.state / "operator-settings.json").write_text(
            '{"version": 3}\n', encoding="utf-8"
        )
        (self.state / "diagnostic-events.json").write_text(
            '{"version": 1}\n', encoding="utf-8"
        )
        os.chmod(self.unit, 0o644)
        os.chmod(self.prefix / "personalities.json", 0o644)
        os.chmod(self.prefix / "scenes.json", 0o640)
        os.chmod(self.prefix / "sounds", 0o750)
        os.chmod(self.prefix / "sounds" / "custom.wav", 0o640)
        os.chmod(self.state / "operator-settings.json", 0o600)
        os.chmod(self.state / "diagnostic-events.json", 0o640)

    @staticmethod
    def _mode(path):
        return stat.S_IMODE(path.stat().st_mode)

    def _assert_legacy_metadata(self):
        self.assertEqual(self._mode(self.unit), 0o644)
        self.assertEqual(self._mode(self.prefix / "personalities.json"), 0o644)
        self.assertEqual(self._mode(self.prefix / "scenes.json"), 0o640)
        self.assertEqual(self._mode(self.prefix / "sounds"), 0o750)
        self.assertEqual(self._mode(self.prefix / "sounds" / "custom.wav"), 0o640)
        self.assertEqual(self._mode(self.state / "operator-settings.json"), 0o600)
        self.assertEqual(self._mode(self.state / "diagnostic-events.json"), 0o640)
        expected_owner = (os.getuid(), os.getgid())
        for path in (
            self.unit,
            self.prefix / "personalities.json",
            self.prefix / "scenes.json",
            self.prefix / "sounds",
            self.prefix / "sounds" / "custom.wav",
            self.state / "operator-settings.json",
            self.state / "diagnostic-events.json",
        ):
            with self.subTest(path=path):
                status = path.stat()
                self.assertEqual((status.st_uid, status.st_gid), expected_owner)

    def _old_versioned_install(self):
        self._legacy_install()
        old = self.prefix / "releases" / "old"
        old.mkdir(parents=True)
        (old / "old.txt").write_text("working", encoding="utf-8")
        os.symlink(Path("releases") / "old", self.prefix / "current")
        return old

    def _assert_existing_release_untouched(self, old, systemd):
        self.assertEqual(os.readlink(self.prefix / "current"), "releases/old")
        self.assertEqual((old / "old.txt").read_text(), "working")
        self.assertEqual(list(self.prefix.joinpath("releases").iterdir()), [old])
        self.assertEqual(self.unit.read_text(), "legacy unit\n")
        self.assertEqual(
            (self.state / "operator-settings.json").read_text(), '{"version": 3}\n'
        )
        self.assertEqual(
            (self.prefix / "scenes.json").read_text(), '{"scenes": ["custom"]}\n'
        )
        self._assert_legacy_metadata()
        self.assertFalse(self._deployer().paths.record.exists())
        self.assertEqual(systemd.events, [])

    def test_missing_source_aborts_without_changing_existing_release(self):
        old = self._old_versioned_install()
        self.source.rename(self.root / "moved-source")
        systemd = FakeSystemd()

        with self.assertRaisesRegex(DeploymentError, "release source is missing"):
            self._deployer(systemd).deploy("missing-source")

        self._assert_existing_release_untouched(old, systemd)

    def test_unwritable_staging_target_cleans_up_partial_release(self):
        old = self._old_versioned_install()
        systemd = FakeSystemd()
        deployer = self._deployer(systemd)

        # Inject a write failure after staging starts, even when run as root.
        with mock.patch(
            "holiday_skeleton.deployment.shutil.copy2",
            side_effect=PermissionError("target is unwritable"),
        ) as copy:
            with self.assertRaisesRegex(DeploymentError, "cannot stage release files"):
                deployer.deploy("unwritable-target")
        copy.assert_called_once()

        self._assert_existing_release_untouched(old, systemd)

    def test_failed_manifest_validation_cleans_up_staged_release(self):
        old = self._old_versioned_install()
        systemd = FakeSystemd()
        deployer = self._deployer(systemd)
        verify_manifest = deployer._verify_manifest

        def tamper_before_validation(release):
            (release / "skeleton_all_in_one_mqtt.py").write_text("VALUE = 2\n")
            verify_manifest(release)

        with mock.patch.object(
            deployer, "_verify_manifest", side_effect=tamper_before_validation
        ) as verify:
            with self.assertRaisesRegex(DeploymentError, "changed after staging"):
                deployer.deploy("invalid-release")
        verify.assert_called_once()

        self._assert_existing_release_untouched(old, systemd)

    def test_duplicate_release_is_rejected_without_changing_existing_release(self):
        old = self._old_versioned_install()
        systemd = FakeSystemd()

        with self.assertRaisesRegex(DeploymentError, "release already exists"):
            self._deployer(systemd).deploy("old")

        self._assert_existing_release_untouched(old, systemd)

    def test_release_id_is_strict_and_path_safe(self):
        self.assertEqual(validate_release_id("v1.0-abc_12"), "v1.0-abc_12")
        for value in ("", ".", "..", "../escape", "bad name", "staging-x"):
            with self.subTest(value=value):
                with self.assertRaises(DeploymentError):
                    validate_release_id(value)

    def test_successful_deploy_preserves_shared_content_and_records_exact_release(self):
        self._legacy_install()
        systemd = FakeSystemd()
        deployer = self._deployer(systemd)

        result = deployer.deploy("v19-test")

        self.assertEqual(result.release_id, "v19-test")
        self.assertIsNone(result.previous_release)
        self.assertEqual(self.prefix.joinpath("current").resolve(), result.release_path)
        self.assertEqual(
            (self.prefix / "personalities.json").read_text(encoding="utf-8"),
            '{"personalities": ["custom"]}\n',
        )
        self.assertEqual(
            (self.prefix / "sounds" / "custom.wav").read_bytes(), b"RIFF-custom"
        )
        self.assertIn(
            str(self.prefix / "current"),
            self.unit.read_text(encoding="utf-8"),
        )
        manifest = json.loads(
            (result.release_path / "release-manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["release_id"], "v19-test")
        self.assertEqual(manifest["files"]["venv/bin/python"]["type"], "symlink")
        self.assertEqual(systemd.events, ["stop", "daemon-reload", "start-and-verify"])
        record = json.loads(deployer.paths.record.read_text())
        self.assertEqual(record["status"], "active")
        self.assertEqual(record["backup_path"], str(result.backup_path))
        self.assertEqual(os.stat(result.backup_path).st_mode & 0o777, 0o700)
        self.assertEqual(
            result.backup_path.joinpath("state/operator-settings.json").read_text(),
            '{"version": 3}\n',
        )
        self.assertEqual(
            self._mode(result.backup_path / "content" / "personalities.json"),
            0o644,
        )
        self.assertEqual(
            self._mode(result.backup_path / "content" / "scenes.json"),
            0o640,
        )
        self.assertEqual(
            self._mode(result.backup_path / "state" / "operator-settings.json"),
            0o600,
        )
        self.assertEqual(
            self._mode(result.backup_path / "state" / "diagnostic-events.json"),
            0o640,
        )

    def test_manifest_allows_nested_worktree_root_for_git_provenance(self):
        # The deployed skeleton project is nested below the Holiday checkout.
        # Git's safe.directory must name the worktree root, not that subdirectory.
        (self.root / ".git").mkdir()
        release = self.root / "release"
        release.mkdir()
        commit = "9388be8477ca798b4d5ceba5fafb8ff4bce14197"
        completed = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=f"{commit}\n",
            stderr="",
        )

        with mock.patch(
            "holiday_skeleton.deployment.subprocess.run",
            return_value=completed,
        ) as run:
            manifest = self._deployer()._release_manifest("v1-test", release)

        self.assertEqual(manifest["source_commit"], commit)
        resolved_source = self.source.resolve()
        run.assert_called_once_with(
            [
                "git",
                "-c",
                f"safe.directory={self.root.resolve()}",
                "-C",
                str(resolved_source),
                "rev-parse",
                "HEAD",
            ],
            check=True,
            text=True,
            capture_output=True,
            timeout=10.0,
        )

    def test_failed_health_check_restores_versioned_release_unit_state_and_content(self):
        old = self._old_versioned_install()
        original_settings = (self.state / "operator-settings.json").read_bytes()
        original_content = (self.prefix / "scenes.json").read_bytes()
        systemd = FakeSystemd(start_failures=[True, False])
        deployer = self._deployer(systemd)

        with self.assertRaisesRegex(DeploymentError, "rolled back successfully"):
            deployer.deploy("bad-release")

        self.assertEqual((self.prefix / "current").resolve(), old.resolve())
        self.assertEqual(self.unit.read_text(encoding="utf-8"), "legacy unit\n")
        self.assertEqual((self.state / "operator-settings.json").read_bytes(), original_settings)
        self.assertEqual((self.prefix / "scenes.json").read_bytes(), original_content)
        self._assert_legacy_metadata()
        self.assertEqual(
            systemd.events,
            [
                "stop",
                "daemon-reload",
                "start-and-verify",
                "stop",
                "daemon-reload",
                "start-and-verify",
            ],
        )

    def test_failure_after_backup_but_before_link_switch_still_restores_transaction(self):
        old = self._old_versioned_install()
        systemd = FakeSystemd()
        deployer = self._deployer(systemd)

        def fail_seed(_release):
            (self.state / "operator-settings.json").write_text("changed", encoding="utf-8")
            raise DeploymentError("simulated content activation error")

        deployer._seed_shared_content = fail_seed

        with self.assertRaisesRegex(DeploymentError, "rolled back successfully"):
            deployer.deploy("seed-failure")

        self.assertEqual((self.prefix / "current").resolve(), old.resolve())
        self.assertEqual(
            (self.state / "operator-settings.json").read_text(encoding="utf-8"),
            '{"version": 3}\n',
        )

    def test_deliberate_post_switch_failure_exercises_real_automatic_rollback(self):
        old = self._old_versioned_install()
        systemd = FakeSystemd()
        deployer = self._deployer(systemd)

        with self.assertRaisesRegex(
            DeploymentError, "operator-requested activation failure"
        ):
            deployer.deploy("acceptance-fault", simulate_activation_failure=True)

        self.assertEqual((self.prefix / "current").resolve(), old.resolve())
        self.assertEqual(self.unit.read_text(encoding="utf-8"), "legacy unit\n")
        self._assert_legacy_metadata()
        self.assertEqual(
            systemd.events,
            ["stop", "daemon-reload", "stop", "daemon-reload", "start-and-verify"],
        )

    def test_failed_fresh_install_removes_seeded_content_and_does_not_start_missing_prior_unit(self):
        systemd = FakeSystemd(start_failures=[True])
        deployer = self._deployer(systemd)

        with self.assertRaisesRegex(DeploymentError, "rolled back successfully"):
            deployer.deploy("fresh-failure")

        self.assertFalse((self.prefix / "current").exists())
        self.assertFalse((self.prefix / "personalities.json").exists())
        self.assertFalse((self.prefix / "scenes.json").exists())
        self.assertFalse((self.prefix / "sounds").exists())
        self.assertFalse(self.unit.exists())
        self.assertEqual(
            systemd.events,
            ["stop", "daemon-reload", "start-and-verify", "stop", "daemon-reload"],
        )

    def test_manual_rollback_restores_snapshot_and_refuses_second_attempt(self):
        self._legacy_install()
        systemd = FakeSystemd()
        deployer = self._deployer(systemd)
        result = deployer.deploy("manual-rollback")
        (self.state / "operator-settings.json").write_text("new settings", encoding="utf-8")
        (self.prefix / "scenes.json").write_text("new scenes", encoding="utf-8")

        rolled_back = deployer.rollback_last()

        self.assertTrue(rolled_back.rolled_back)
        self.assertEqual(rolled_back.backup_path, result.backup_path)
        self.assertFalse((self.prefix / "current").exists())
        self.assertEqual(self.unit.read_text(encoding="utf-8"), "legacy unit\n")
        self.assertEqual(
            (self.state / "operator-settings.json").read_text(encoding="utf-8"),
            '{"version": 3}\n',
        )
        self.assertEqual(
            (self.prefix / "scenes.json").read_text(encoding="utf-8"),
            '{"scenes": ["custom"]}\n',
        )
        self._assert_legacy_metadata()
        with self.assertRaisesRegex(DeploymentError, "not an active rollback candidate"):
            deployer.rollback_last()

    def test_stale_rollback_record_cannot_replace_a_different_current_release(self):
        old = self._old_versioned_install()
        deployer = self._deployer(FakeSystemd())
        deployer.deploy("new")
        other = self.prefix / "releases" / "other"
        other.mkdir()
        deployer._switch_current(other)

        with self.assertRaisesRegex(DeploymentError, "refusing stale rollback"):
            deployer.rollback_last()

        self.assertEqual((self.prefix / "current").resolve(), other.resolve())
        self.assertTrue(old.exists())

    def test_failed_manual_rollback_restores_the_active_release_and_newer_state(self):
        old = self._old_versioned_install()
        systemd = FakeSystemd()
        deployer = self._deployer(systemd)
        active = deployer.deploy("active-release").release_path
        (self.state / "operator-settings.json").write_text(
            "new settings", encoding="utf-8"
        )
        (self.prefix / "scenes.json").write_text("new scenes", encoding="utf-8")
        os.chmod(self.state / "operator-settings.json", 0o640)
        os.chmod(self.prefix / "scenes.json", 0o604)
        systemd.start_failures.extend((True, False))

        with self.assertRaisesRegex(
            DeploymentError, "active release was restored"
        ):
            deployer.rollback_last()

        self.assertEqual((self.prefix / "current").resolve(), active.resolve())
        self.assertEqual(
            (self.state / "operator-settings.json").read_text(encoding="utf-8"),
            "new settings",
        )
        self.assertEqual(
            (self.prefix / "scenes.json").read_text(encoding="utf-8"),
            "new scenes",
        )
        self.assertEqual(self._mode(self.state / "operator-settings.json"), 0o640)
        self.assertEqual(self._mode(self.prefix / "scenes.json"), 0o604)
        self.assertTrue(old.exists())
        record = json.loads(deployer.paths.record.read_text(encoding="utf-8"))
        self.assertEqual(record["status"], "active")

    def test_failed_health_check_rolls_back_to_previous_versioned_release(self):
        old = self._old_versioned_install()
        systemd = FakeSystemd(start_failures=[True, False])
        deployer = self._deployer(systemd)

        with self.assertRaisesRegex(DeploymentError, "rolled back successfully"):
            deployer.deploy("failing-release")

        # current is restored to the previous versioned release.
        self.assertEqual((self.prefix / "current").resolve(), old.resolve())
        self._assert_legacy_metadata()
        # Deploy failed: no active record, but the candidate release is kept
        # in place (it is not removed during a rollback transaction).
        self.assertFalse(deployer.paths.record.exists())
        self.assertTrue((self.prefix / "releases" / "failing-release").exists())
        self.assertEqual(
            systemd.events,
            [
                "stop",
                "daemon-reload",
                "start-and-verify",
                "stop",
                "daemon-reload",
                "start-and-verify",
            ],
        )

    def test_failed_deployment_triggers_rollback_and_verifies_rollback(self):
        """Simulate a failed deployment and assert automatic rollback is triggered."""
        old = self._old_versioned_install()
        systemd = FakeSystemd(start_failures=[True, False])
        deployer = self._deployer(systemd)

        with self.assertRaisesRegex(DeploymentError, "rolled back successfully"):
            deployer.deploy("failed-release")

        self.assertTrue(
            (self.prefix / "releases" / "failed-release").exists(),
            "candidate release should remain in place after rollback",
        )
        self.assertFalse(deployer.paths.record.exists(), "no active record after rollback")

        backup = next(
            (deployer.paths.backups / d).resolve()
            for d in os.listdir(deployer.paths.backups)
        )
        deployer.verify_rollback(old.resolve(), backup)

    def test_rollback_failure_reports_both_deploy_and_rollback_errors(self):
        old = self._old_versioned_install()
        systemd = FakeSystemd()
        deployer = self._deployer(systemd)
        # The backup is created and the candidate is switched in, but
        # restoring the prior release raises. The deploy must report both
        # the original activation failure and the failed rollback.
        deployer._restore_backup = lambda backup: (_ for _ in ()).throw(
            DeploymentError("snapshot restore failed")
        )
        deployer._switch_current = lambda release: (_ for _ in ()).throw(
            DeploymentError("simulated activation failure")
        )

        with self.assertRaisesRegex(
            DeploymentError,
            r"deployment failed: simulated activation failure; "
            r"automatic rollback also failed: candidate is stopped but the prior "
            r"release could not be restored: simulated activation failure",
        ):
            deployer.deploy("rollback-fails")

        self.assertEqual((self.prefix / "current").resolve(), old.resolve())
        self.assertFalse(deployer.paths.record.exists())

    def test_rollback_last_without_a_record_refuses_to_rollback(self):
        self._legacy_install()
        with self.assertRaisesRegex(DeploymentError, "cannot read last deployment record"):
            self._deployer().rollback_last()

    def test_rollback_last_restores_state_changed_after_the_deploy(self):
        self._legacy_install()
        systemd = FakeSystemd()
        deployer = self._deployer(systemd)
        result = deployer.deploy("changed-after")
        (self.state / "operator-settings.json").write_text(
            "changed", encoding="utf-8"
        )

        rolled_back = deployer.rollback_last()

        self.assertTrue(rolled_back.rolled_back)
        self.assertEqual(rolled_back.backup_path, result.backup_path)
        self.assertEqual(
            (self.state / "operator-settings.json").read_text(encoding="utf-8"),
            '{"version": 3}\n',
        )
        record = json.loads(deployer.paths.record.read_text(encoding="utf-8"))
        self.assertEqual(record["status"], "rolled_back")
        self.assertIn("rolled_back_at", record)

    def test_rollback_last_restores_metadata_for_a_file_that_was_removed(self):
        self._legacy_install()
        deployer = self._deployer(FakeSystemd())
        deployer.deploy("metadata-rollback")
        (self.state / "operator-settings.json").unlink()

        rolled_back = deployer.rollback_last()
        self.assertTrue(rolled_back.rolled_back)
        self.assertEqual(
            (self.state / "operator-settings.json").read_text(encoding="utf-8"),
            '{"version": 3}\n',
        )
        self.assertEqual(
            self._mode(self.state / "operator-settings.json"), 0o600
        )
        self.assertEqual(
            self._mode(self.state / "diagnostic-events.json"), 0o640
        )

    def test_current_link_outside_managed_releases_is_rejected(self):
        self.prefix.mkdir(parents=True)
        outside = self.root / "outside"
        outside.mkdir()
        os.symlink(outside, self.prefix / "current")

        with self.assertRaisesRegex(DeploymentError, "must point inside"):
            self._deployer().preflight()

    def test_source_symlink_is_rejected_before_staging(self):
        target = self.source / "real-requirements.txt"
        target.write_text("", encoding="utf-8")
        (self.source / "requirements.txt").unlink()
        os.symlink(target.name, self.source / "requirements.txt")

        with self.assertRaisesRegex(DeploymentError, "cannot be a symlink"):
            self._deployer().preflight()

    def test_manifest_detects_post_staging_tamper(self):
        deployer = self._deployer()
        deployer.preflight()
        release = deployer._prepare_release("manifest-test")
        (release / "skeleton_all_in_one_mqtt.py").write_text(
            "VALUE = 2\n", encoding="utf-8"
        )

        with self.assertRaisesRegex(DeploymentError, "changed after staging"):
            deployer._verify_manifest(release)

    def test_manifest_rejects_runtime_created_fifo(self):
        deployer = self._deployer()
        deployer.preflight()
        release = deployer._prepare_release("fifo-test")
        os.mkfifo(release / ".lgd-nfy0")

        with self.assertRaisesRegex(DeploymentError, "unsupported entry"):
            deployer._verify_manifest(release)

    def test_runtime_preparation_checks_dependencies_before_inert_runtime(self):
        systemd = RecordingSystemd()
        deployer = ReleaseDeployer(
            DeploymentPaths(
                source=self.source,
                prefix=self.prefix,
                state_directory=self.state,
                service_unit=self.unit,
            ),
            systemd=systemd,
            minimum_free_bytes=0,
            settle_seconds=0,
        )

        deployer._prepare_runtime(self.source)

        python_commands = [
            arguments
            for arguments, _kwargs in systemd.commands
            if len(arguments) >= 3 and arguments[1] == "-c"
        ]
        self.assertEqual(python_commands[0][2], RUNTIME_DEPENDENCY_CHECK)
        self.assertEqual(
            python_commands[1][2],
            "import skeleton_all_in_one_mqtt",
        )

        pip_runs = [
            (arguments, kwargs)
            for arguments, kwargs in systemd.commands
            if len(arguments) >= 4 and arguments[1:4] == ["-m", "pip", "install"]
        ]
        self.assertEqual(len(pip_runs), 1)
        pip_command, pip_kwargs = pip_runs[0]
        self.assertEqual(pip_command[pip_command.index("--timeout") + 1], "120")
        self.assertEqual(pip_command[pip_command.index("--retries") + 1], "10")
        self.assertNotIn("--no-cache-dir", pip_command)
        self.assertEqual(
            pip_kwargs["timeout"], DEPENDENCY_INSTALL_TIMEOUT_SECONDS
        )

    def test_metadata_copy_restores_recorded_owner_before_mode(self):
        source = mock.Mock()
        destination = mock.Mock()
        source.stat.return_value = mock.Mock(st_uid=1000, st_gid=1000)
        destination.stat.return_value = mock.Mock(st_uid=0, st_gid=0)

        with mock.patch(
            "holiday_skeleton.deployment.os.chown"
        ) as chown, mock.patch(
            "holiday_skeleton.deployment.shutil.copystat"
        ) as copystat:
            _copy_path_metadata(source, destination)

        chown.assert_called_once_with(destination, 1000, 1000)
        copystat.assert_called_once_with(source, destination)

    def test_dependency_check_does_not_import_hardware_adapters(self):
        safe_modules = {
            name: mock.Mock(PiperVoice=object())
            for name in SAFE_RUNTIME_DEPENDENCY_MODULES
        }

        with mock.patch(
            "holiday_skeleton.deployment.importlib.util.find_spec",
            return_value=mock.sentinel.spec,
        ) as find_spec, mock.patch(
            "holiday_skeleton.deployment.importlib.import_module",
            side_effect=lambda name: safe_modules[name],
        ) as import_module:
            validate_runtime_dependencies()

        self.assertEqual(
            [call.args[0] for call in find_spec.call_args_list],
            list(HARDWARE_DEPENDENCY_MODULES),
        )
        self.assertEqual(
            [call.args[0] for call in import_module.call_args_list],
            list(SAFE_RUNTIME_DEPENDENCY_MODULES),
        )
        self.assertTrue(
            set(HARDWARE_DEPENDENCY_MODULES).isdisjoint(
                call.args[0] for call in import_module.call_args_list
            )
        )

    def test_dependency_check_rejects_missing_hardware_adapter(self):
        def find_spec(name):
            return None if name == "gpiozero" else mock.sentinel.spec

        with mock.patch(
            "holiday_skeleton.deployment.importlib.util.find_spec",
            side_effect=find_spec,
        ), mock.patch(
            "holiday_skeleton.deployment.importlib.import_module",
            return_value=mock.Mock(PiperVoice=object()),
        ):
            with self.assertRaisesRegex(DeploymentError, "missing gpiozero"):
                validate_runtime_dependencies()


class SystemdManagerTests(unittest.TestCase):
    @staticmethod
    def _completed(stdout=""):
        return subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")

    def test_missing_unit_is_already_stopped_for_a_fresh_install(self):
        manager = SystemdManager()
        with mock.patch.object(
            manager,
            "run",
            return_value=self._completed("not-found\n"),
        ) as run:
            manager.stop()

        run.assert_called_once()

    def test_ready_active_running_process_passes_health_gate(self):
        manager = SystemdManager()
        results = [
            self._completed(),
            self._completed("active\n"),
            self._completed(
                "ActiveState=active\nSubState=running\nResult=success\n"
                "ExecMainStatus=0\nMainPID=123\nNRestarts=0\n"
            ),
        ]
        with mock.patch.object(manager, "run", side_effect=results):
            manager.start_and_verify(timeout=120, settle_seconds=0)

    def test_active_unit_without_main_process_fails_health_gate(self):
        manager = SystemdManager()
        results = [
            self._completed(),
            self._completed("active\n"),
            self._completed(
                "ActiveState=active\nSubState=running\nResult=success\n"
                "ExecMainStatus=0\nMainPID=0\nNRestarts=0\n"
            ),
        ]
        with mock.patch.object(manager, "run", side_effect=results):
            with self.assertRaisesRegex(DeploymentError, "no running main process"):
                manager.start_and_verify(timeout=120, settle_seconds=0)


class SignatureVerificationTests(unittest.TestCase):
    """Tests for release signature verification before deployment."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def _write_package(self, content: bytes = b"hello release") -> Path:
        package = self.root / "release.tar.gz"
        package.write_bytes(content)
        return package

    def test_missing_signature_file_returns_false(self):
        package = self._write_package()
        sig_path = self.root / "release.sig"
        self.assertFalse(sig_path.exists())
        self.assertFalse(verify_signature(package, sig_path))
        self.assertFalse(verify_package_signature(package, sig_path))

    def test_missing_package_returns_false(self):
        sig_path = self.root / "release.sig"
        sig_path.write_text("r abc\ns pubkey\n", encoding="utf-8")
        self.assertFalse(verify_signature(Path("/no/such/file"), sig_path))

    def test_sha256_fallback_valid_match(self):
        package = self._write_package()
        sha = hashlib.sha256(package.read_bytes()).hexdigest()
        sig_path = self.root / "release.sig"
        sig_path.write_text(
            f"# signed release\n\n{sha}\n",
            encoding="utf-8",
        )
        self.assertTrue(verify_signature(package, sig_path))

    def test_sha256_fallback_mismatch_raises(self):
        package = self._write_package()
        sig_path = self.root / "release.sig"
        sig_path.write_text(
            "0" * 64 + "\n",
            encoding="utf-8",
        )
        with self.assertRaisesRegex(DeploymentError, "sha256 mismatch"):
            verify_signature(package, sig_path)

    def test_bad_format_raises(self):
        package = self._write_package()
        sig_path = self.root / "release.sig"
        sig_path.write_text("not a sig\n", encoding="utf-8")
        with self.assertRaisesRegex(DeploymentError, "no verifiable signature"):
            verify_signature(package, sig_path)

    def test_no_gpg_fallback_sha256(self):
        """When gpg is unavailable, fall back to sha256 verification."""
        package = self._write_package()
        sha = hashlib.sha256(package.read_bytes()).hexdigest()
        sig_path = self.root / "release.sig"
        sig_path.write_text(
            f"r fake_sig_b64\ns fake_pubkey_b64\n{sha}\n",
            encoding="utf-8",
        )
        with mock.patch(
            "holiday_skeleton.deployment.subprocess.run",
            side_effect=FileNotFoundError("gpg not found"),
        ):
            self.assertTrue(verify_signature(package, sig_path))

    def test_valid_gpg_signature(self):
        """When GPG is available and succeeds, return True."""
        package = self._write_package()
        sig_path = self.root / "release.sig"
        sig_path.write_text("r sig\ns key\n", encoding="utf-8")
        with mock.patch(
            "holiday_skeleton.deployment.subprocess.run",
            return_value=mock.Mock(returncode=0),
        ):
            self.assertTrue(verify_signature(package, sig_path))

    def test_invalid_gpg_signature_raises(self):
        """When GPG is available but fails, raise DeploymentError."""
        package = self._write_package()
        sig_path = self.root / "release.sig"
        sig_path.write_text("r sig\ns key\n", encoding="utf-8")
        with mock.patch(
            "holiday_skeleton.deployment.subprocess.run",
            side_effect=subprocess.CalledProcessError(1, ["gpg"]),
        ):
            with self.assertRaisesRegex(DeploymentError, "signature verification failed"):
                verify_signature(package, sig_path)


if __name__ == "__main__":
    unittest.main()
