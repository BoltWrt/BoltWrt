"""Actual fixture shell predicates and runner dispatch; no VM/runtime claim."""
import ast
import importlib.util
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[2]
RUNTIME = ROOT / 'tests/runtime'


def runner_module():
    spec = importlib.util.spec_from_file_location('fixture_mode_runner', RUNTIME / 'refresh_401.py')
    module = importlib.util.module_from_spec(spec)
    with patch.object(sys, 'path', [str(RUNTIME), *sys.path]):
        spec.loader.exec_module(module)
    return module


class FixtureMarkerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='boltwrt-marker-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.marker = self.root / 'marker'
        busybox = shutil.which('busybox')
        self.shell = [busybox, 'ash'] if busybox else ['/bin/sh']
        source = (RUNTIME / 'guest/verify-upgrade-fixture.sh').read_text()
        start = source.index('\ncheck_negative_control() {\n') + 1
        function = source[start:source.index('\n}\n', start) + 3]
        fail = next(line for line in source.splitlines() if line.startswith('fail() {'))
        arguments = source[source.index('intent=${1:-}'):source.index('. /etc/openwrt_release')]
        self.program = fail + '\n' + function + '\n' + arguments + '\ncheck_negative_control "$verification_mode" "$TEST_MARKER"\n'

    def check(self, mode=None):
        arguments = ['enabled', '4.1.1'] + ([] if mode is None else [mode])
        return subprocess.run([*self.shell, '-eu', '-c', self.program, 'fixture', *arguments],
                              env=dict(os.environ, TEST_MARKER=str(self.marker)),
                              capture_output=True, text=True, timeout=10)

    def test_default_upgrade_requires_absence_including_dangling_links(self):
        self.assertEqual(self.check().returncode, 0)
        self.marker.write_text('this-unregistered-file-must-not-survive-sysupgrade\n')
        self.assertNotEqual(self.check().returncode, 0)
        self.marker.unlink()
        self.marker.symlink_to(self.root / 'missing')
        self.assertNotEqual(self.check().returncode, 0)

    def test_explicit_upgrade_keeps_the_same_strict_absence_rule(self):
        self.assertEqual(self.check('upgrade').returncode, 0)
        self.marker.write_text('this-unregistered-file-must-not-survive-sysupgrade\n')
        self.assertNotEqual(self.check('upgrade').returncode, 0)

    def test_fresh_reboot_requires_exact_original_regular_file(self):
        self.assertNotEqual(self.check('fresh-reboot').returncode, 0)
        self.marker.write_bytes(b'this-unregistered-file-must-not-survive-sysupgrade\n')
        self.assertEqual(self.check('fresh-reboot').returncode, 0)
        for data in (b'wrong\n', b'this-unregistered-file-must-not-survive-sysupgrade',
                     b'this-unregistered-file-must-not-survive-sysupgrade\n\n'):
            with self.subTest(data=data):
                self.marker.write_bytes(data)
                self.assertNotEqual(self.check('fresh-reboot').returncode, 0)
        self.marker.unlink()
        target = self.root / 'correct-content'
        target.write_bytes(b'this-unregistered-file-must-not-survive-sysupgrade\n')
        self.marker.symlink_to(target)
        self.assertNotEqual(self.check('fresh-reboot').returncode, 0)
        self.marker.unlink()
        self.marker.mkdir()
        self.assertNotEqual(self.check('fresh-reboot').returncode, 0)

    def test_unknown_mode_fails_closed(self):
        self.assertNotEqual(self.check('ignore-marker').returncode, 0)


class FixtureDispatchTests(unittest.TestCase):
    def test_fresh_reboot_entry_uses_fresh_marker_semantics(self):
        runner = runner_module()
        with tempfile.TemporaryDirectory(prefix='boltwrt-dispatch-') as temporary:
            directory = Path(temporary)
            (directory / 'id_ed25519.pub').write_text('ssh-ed25519 fixture-only\n')
            case = runner.Case.__new__(runner.Case)
            case.args = SimpleNamespace(case=directory, evidence=directory, source=directory / 'image.vmdk',
                sha256='a' * 64, release='4.1.1', efi_code=None, efi_vars=None, memory=1024,
                source_password_file=None, upgrade_image=None, rollback_image=None,
                advanced_runtime=False, intent='enabled')
            case.password, case.fixture = 'fixture-only', 'passwall-411.lua'
            case.results = {'served_certificate_sha256': 'fixture-certificate'}
            for name in ('ready', 'step', 'verify_packages', 'upload', 'web', 'prepare_fixture',
                         'exercise_candidate', 'capture_runtime', 'reboot_candidate', 'fixture_services', 'save'):
                setattr(case, name, Mock(return_value=b''))
            with patch.object(runner.qemu, 'launch'), patch.object(runner.qemu, 'save'), \
                    patch.object(runner.qemu, 'execute_serial', return_value={'returncode': 0}), \
                    patch.object(runner.subprocess, 'run'):
                case.run()
            command = next(call.args[1] for call in case.step.call_args_list if call.args[0] == 'rebooted-fresh-local')
            self.assertEqual(shlex.split(command.splitlines()[1]),
                             ['sh', '/tmp/verify-upgrade-fixture.sh', 'enabled', '4.1.1', 'fresh-reboot'])

    def test_upgrade_settings_entry_keeps_default_upgrade_semantics(self):
        runner = runner_module()
        case = runner.Case.__new__(runner.Case)
        case.args = SimpleNamespace(intent='enabled', release='4.1.1', fixture_profile='current-411')
        case.fixture, case.identity, case.identity_command = 'passwall-411.lua', 'identity', 'read-identity'
        case.upload, case.fixture_services, case.web, case.verify_packages = Mock(), Mock(), Mock(), Mock()
        case.step = Mock(return_value=b'identity')
        case.verify_upgrade('after-upgrade')
        command = next(call.args[1] for call in case.step.call_args_list if call.args[0] == 'after-upgrade-settings')
        self.assertEqual(shlex.split(command), ['sh', '/tmp/verify-upgrade-fixture.sh', 'enabled', '4.1.1'])


class RuntimeReadinessTests(unittest.TestCase):
    """Execute the real shell/Lua predicate against sampled startup states."""
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='boltwrt-ready-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        busybox = shutil.which('busybox')
        lua = shutil.which('lua5.1') or shutil.which('lua')
        self.assertIsNotNone(busybox, 'mandatory runtime predicate checks need BusyBox')
        self.assertIsNotNone(lua, 'mandatory runtime predicate checks need Lua')
        self.shell = [busybox, 'ash']
        for name, body in {
            'ubus': "printf '%s\\n' registered\n",
            'jsonfilter': "cat >/dev/null\nprintf '%s\\n' registered\n",
            'uci': "printf '%s\\n' 0\n",
            'logread': "printf '%s\\n' \"$TEST_BOOT_LOG\"\n",
            'lua': 'exec ' + shlex.quote(lua) + ' "$@"\n',
        }.items():
            path = self.bin / name
            path.write_text('#!/bin/sh\n' + body)
            path.chmod(0o755)
        self.boot = self.root / 'boot-id'
        self.boot.write_text('11111111-2222-3333-4444-555555555555\n')
        release = self.root / 'release'
        release.write_text('DISTRIB_RELEASE=4.1.1\n')
        self.cmdline = self.root / 'boot-cmdline'
        self.cmdline.write_bytes(b'/bin/sh\x00/etc/rc.common\x00/etc/rc.d/S99passwall2\x00boot\x00')
        modules = self.root / 'modules'
        (modules / 'nixio').mkdir(parents=True)
        (modules / 'nixio/fs.lua').write_text("""return {glob=function()
    local pending=os.getenv('TEST_PENDING_BOOT')=='1'
    return function() if pending then pending=false;return os.getenv('TEST_BOOT_CMDLINE') end end
end}
""")
        tree = ast.parse((RUNTIME / 'refresh_401.py').read_text())
        ready = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == 'ready')
        self.command = next(n.value.value for n in ready.body if isinstance(n, ast.Assign)
                            and any(isinstance(t, ast.Name) and t.id == 'command' for t in n.targets))
        self.command = self.command.replace('/proc/sys/kernel/random/boot_id', shlex.quote(str(self.boot)))
        self.command = self.command.replace('/etc/openwrt_release', shlex.quote(str(release)))
        self.environment = dict(os.environ, PATH=str(self.bin) + ':' + os.environ['PATH'],
            LUA_PATH=str(modules / '?.lua') + ';;', TEST_BOOT_CMDLINE=str(self.cmdline))

    def predicate(self, log, pending=False):
        return subprocess.run([*self.shell, '-c', self.command], capture_output=True, text=True, timeout=10,
            env=dict(self.environment, TEST_BOOT_LOG=log, TEST_PENDING_BOOT='1' if pending else '0'))

    def test_s98_registration_without_init_complete_is_not_ready(self):
        result = self.predicate('daemon.info procd: - init -\n')
        self.assertNotEqual(result.returncode, 0)

    def test_init_complete_does_not_hide_a_delayed_s99_worker(self):
        result = self.predicate('daemon.info procd: - init complete -\n', pending=True)
        self.assertNotEqual(result.returncode, 0)

    def test_completed_init_without_delayed_workers_is_ready(self):
        result = self.predicate('daemon.info procd: - init complete -\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ['11111111-2222-3333-4444-555555555555', '4.1.1'])


class RuntimeEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.runner = runner_module()
        self.temporary = tempfile.TemporaryDirectory(prefix='boltwrt-evidence-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.case = self.runner.Case.__new__(self.runner.Case)
        self.case.args = SimpleNamespace(evidence=self.root)
        self.case.results = {}
        self.case.upload, self.case.save = Mock(), Mock()

    def test_failed_collection_retains_partial_stdout_stderr_and_exit(self):
        self.case.ssh = Mock(return_value=subprocess.CompletedProcess([], 1, b'partial-tar', b'first-tar-error'))
        with self.assertRaisesRegex(RuntimeError, 'raw streams preserved'):
            self.case.capture_runtime('failure')
        self.assertEqual((self.root / 'failure-native-runtime.tar.gz').read_bytes(), b'partial-tar')
        self.assertEqual((self.root / 'failure-native-runtime.stderr').read_bytes(), b'first-tar-error')
        self.assertEqual(self.case.results['private_runtime_evidence']['failure-native-runtime.tar.gz']['returncode'], 1)

    def test_collection_runs_even_before_any_old_core_fixture_exists(self):
        self.case.ssh = Mock(return_value=subprocess.CompletedProcess([], 0, b'private-snapshot', b''))
        self.case.capture_runtime('early-dns-failure')
        self.assertEqual(self.case.upload.call_count, 2)
        self.assertEqual(self.case.ssh.call_args.args[0], 'sh /tmp/boltwrt-capture-runtime.sh')
        self.assertEqual((self.root / 'early-dns-failure-native-runtime.tar.gz').read_bytes(), b'private-snapshot')

    def test_collection_timeout_preserves_exception_partial_streams(self):
        self.case.ssh = Mock(side_effect=subprocess.TimeoutExpired('ssh', 60,
            output=b'partial-before-timeout', stderr=b'private-timeout-detail'))
        with self.assertRaises(subprocess.TimeoutExpired):
            self.case.capture_runtime('timeout')
        self.assertEqual((self.root / 'timeout-native-runtime.tar.gz').read_bytes(), b'partial-before-timeout')
        self.assertEqual((self.root / 'timeout-native-runtime.stderr').read_bytes(), b'private-timeout-detail')
        item = self.case.results['private_runtime_evidence']['timeout-native-runtime.tar.gz']
        self.assertIsNone(item['returncode'])
        self.assertEqual((item['error_type'], item['timeout_seconds']), ('TimeoutExpired', 60))
