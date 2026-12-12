"""Release cannot publish changed artifacts or incomplete runtime acceptance."""
import importlib.util
import contextlib
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('gate', Path(__file__).parents[1] / 'boltwrt-release-gate.py')
gate = importlib.util.module_from_spec(spec)
with patch.object(sys, 'path', [str(Path(spec.origin).parent), *sys.path]):
    spec.loader.exec_module(gate)
    from boltwrt_product import runtime_release


class ReleaseGateTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_current_and_future_patch_candidates_accept_canonical_versions(self):
        for version in ('4.0.1', '4.1.0', '4.1.1', '4.1.2', '4.2.0-rc1'):
            self.assertEqual(runtime_release(version), version)
        for version in ('4.0.0', '4.01.1', '4.1.1;touch bad', '5.0.0', '4.1.1-rc0'):
            with self.assertRaises(ValueError):
                runtime_release(version)

    def test_runtime_failure_missing_dns_and_wrong_artifact_cannot_pass(self):
        expected = {'source_sha256': 'a', 'upgrade_sha256': 'b', 'apk_sha256': 'c'}
        names = ('after-upgrade-packages', 'after-reboot-packages', 'client-init-nft-dns-reload',
                 'local-proxy-and-tls', 'native-apk-trust', 'after-upgrade-web', 'after-reboot-web')
        result = {'status': 'passed', 'inputs': expected, 'boot_ids': ['a', 'b', 'c', 'd'],
                  'normal_rollback_with_original_backup': True,
                  'steps': {name: {'returncode': 0} for name in names}}
        gate.validate_case(result, expected, True)
        for mutation in ({'status': 'failed'}, {'inputs': dict(expected, upgrade_sha256='other')},
                         {'boot_ids': ['a', 'a']}, {'normal_rollback_with_original_backup': False},
                         {'steps': {name: data for name, data in result['steps'].items() if name != 'client-init-nft-dns-reload'}}):
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                gate.validate_case(dict(result, **mutation), expected, True)

    def test_downloaded_candidate_must_match_build_state_delivery_and_manifest(self):
        directory, checks = self.root / 'images', self.root / 'checks'
        directory.mkdir(); checks.mkdir()
        for name in ('boltwrt-image', 'boltwrt-rootfs.tar.gz', 'boltwrt-image.manifest', 'boltwrt-installed-packages.tar.gz'):
            (directory / name).write_bytes(name.encode())
        frozen = {'source_commit': gate.source_commit()}
        input_path = checks / 'x86-64-inputs.json'
        input_path.write_text(json.dumps(frozen))
        input_hash = gate.sha256(input_path)
        inventory = gate.file_inventory(directory)
        state = {'status': 'built', 'build_inputs_sha256': input_hash,
                 'artifacts_sha256': {name: digest for name, digest in inventory.items() if name != 'boltwrt-installed-packages.tar.gz'}}
        (checks / 'x86-64-build-state.json').write_text(json.dumps(state))
        delivery = {'target': 'x86-64', 'version': '4.1.1', 'source_commit': gate.source_commit(),
                    'source_lock_sha256': gate.sha256(gate.ROOT / 'config/source-lock.json'),
                    'build_inputs': frozen, 'build_inputs_sha256': input_hash,
                    'images': {'boltwrt-image': {'sha256': inventory['boltwrt-image']}},
                    'software': {'build_inputs_sha256': input_hash, 'rootfs': 'boltwrt-rootfs.tar.gz',
                                 'rootfs_sha256': inventory['boltwrt-rootfs.tar.gz'],
                                 'manifest_sha256': inventory['boltwrt-image.manifest']},
                    'apk_bundle': {'name': 'boltwrt-installed-packages.tar.gz',
                                   'sha256': inventory['boltwrt-installed-packages.tar.gz']}}
        (checks / 'x86-64-delivery.json').write_text(json.dumps(delivery))
        _, checked = gate.checked_artifacts(directory, checks, 'x86-64', '4.1.1')
        self.assertEqual(checked, inventory)
        (directory / 'boltwrt-image').write_bytes(b'other build')
        with self.assertRaisesRegex(ValueError, 'differs from successful build'):
            gate.checked_artifacts(directory, checks, 'x86-64', '4.1.1')
        (directory / 'boltwrt-image').write_bytes(b'boltwrt-image')
        (directory / 'boltwrt-unrecorded').write_bytes(b'unchecked output')
        with self.assertRaisesRegex(ValueError, 'outside the completed build'):
            gate.checked_artifacts(directory, checks, 'x86-64', '4.1.1')

    def test_final_release_rejects_mutated_or_extra_downloaded_firmware(self):
        firmware, receipts = self.root / 'firmware', self.root / 'receipts'
        firmware.mkdir(); receipts.mkdir()
        for target in gate.TARGETS:
            directory = firmware / ('BoltWrt-Firmware_' + target)
            directory.mkdir()
            if target == 'x86-64':
                for suffix in ('combined.vmdk', 'combined.img.gz', 'combined-efi.vmdk', 'combined-efi.img.gz'):
                    (directory / ('boltwrt-4.1.1-x86-64-generic-squashfs-' + suffix)).write_bytes(target.encode())
            else:
                (directory / 'boltwrt-image').write_bytes(target.encode())
            record = {'status': 'passed', 'target': target, 'version': '4.1.1',
                      'source_commit': gate.source_commit(), 'firmware_artifact_id': '42', 'build_inputs_sha256': 'a' * 64,
                      'build_origin': {'kind': 'github-actions', 'artifact_id': '42'},
                      'source_lock_sha256': gate.sha256(gate.ROOT / 'config/source-lock.json'),
                      'gate_tool_sha256': gate.sha256(spec.origin),
                      'firmware_files_sha256': gate.file_inventory(directory)}
            if target == 'x86-64':
                record['baseline_archive_sha256'] = gate.BASELINE['sha256']
                record['historical_baseline_archive_sha256'] = gate.BASELINES['4.0.0']['sha256']
                digest = gate.sha256(directory / 'boltwrt-4.1.1-x86-64-generic-squashfs-combined.vmdk')
                record['runtime'] = {}
                for label in gate.X86_CASES:
                    key = 'upgrade_sha256' if label.startswith('upgrade-') else 'source_sha256'
                    record['runtime'][label] = {'status': 'passed', 'result_sha256': 'b' * 64,
                                               'inputs': {key: digest}, 'rollback_verified': True}
            else:
                record['rax_fit_budget'] = {'checked': True}
            (receipts / (target + '.json')).write_text(json.dumps(record))
        gate.verify_release(firmware, receipts, '4.1.1')
        path = receipts / 'x86-64.json'
        original = path.read_text()
        record = json.loads(original)
        record['build_origin'] = {'kind': 'local', 'build_inputs_sha256': 'a' * 64}
        path.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, 'bound to a build artifact'):
            gate.verify_release(firmware, receipts, '4.1.1')
        path.write_text(original)
        image = firmware / 'BoltWrt-Firmware_x86-64/boltwrt-4.1.1-x86-64-generic-squashfs-combined.vmdk'
        image.write_bytes(b'changed after acceptance')
        with self.assertRaisesRegex(ValueError, 'differ from accepted'):
            gate.verify_release(firmware, receipts, '4.1.1')
        image.write_bytes(b'x86-64')
        (firmware / 'BoltWrt-Firmware_unaccepted').mkdir()
        with self.assertRaisesRegex(ValueError, 'unexpected or missing'):
            gate.verify_release(firmware, receipts, '4.1.1')

    def test_local_acceptance_has_real_build_receipt_identity_and_cannot_claim_ci(self):
        checks = self.root / 'checks'
        checks.mkdir()
        for suffix in ('build-state', 'delivery'):
            (checks / ('x86-64-' + suffix + '.json')).write_text('actual ' + suffix)
        args = SimpleNamespace(command='accept-local', artifact_id=None, output=self.root / 'local.json',
                               target='x86-64', release='4.1.1', checks=checks, directory=self.root)
        delivery = {'build_inputs_sha256': 'a' * 64}
        with patch.object(gate, 'checked_artifacts', return_value=(delivery, {})), \
                patch.object(gate, 'file_inventory', return_value={}), \
                patch.object(gate, 'run_x86', return_value={}):
            gate.accept(args)
        result = json.loads(args.output.read_text())
        self.assertEqual(result['build_origin'], {
            'kind': 'local', 'build_inputs_sha256': 'a' * 64,
            'build_state_sha256': gate.sha256(checks / 'x86-64-build-state.json'),
            'delivery_sha256': gate.sha256(checks / 'x86-64-delivery.json'),
        })
        self.assertNotIn('firmware_artifact_id', result)
        args.output = self.root / 'forged.json'
        args.artifact_id = '42'
        with self.assertRaisesRegex(ValueError, 'must not claim a GitHub'):
            gate.accept(args)
        self.assertFalse(args.output.exists())
        args.command = 'accept'
        args.artifact_id = None
        with self.assertRaisesRegex(ValueError, 'missing current firmware artifact ID'):
            gate.accept(args)

    def test_baseline_hash_and_efi_pair_are_required(self):
        archive = self.root / 'base.tar.gz'
        archive.write_bytes(b'original archive')
        expected = {'bytes': archive.stat().st_size, 'sha256': gate.sha256(archive)}
        with patch.dict(gate.BASELINES, {'4.1.1': expected}):
            self.assertEqual(gate.checked_baseline(archive, '4.1.1'), expected)
            archive.write_bytes(b'changed archive!')
            with self.assertRaisesRegex(ValueError, 'hash/size mismatch'):
                gate.checked_baseline(archive, '4.1.1')
        with self.assertRaisesRegex(ValueError, 'matching CODE and VARS'):
            gate.efi_firmware(SimpleNamespace(efi_code=archive, efi_vars=None))

    def test_runner_baseline_profile_is_independent_of_same_candidate_version(self):
        directory = Path(spec.origin).parents[1] / 'tests/runtime'
        runner_spec = importlib.util.spec_from_file_location('runtime_profile_test', directory / 'refresh_401.py')
        runner = importlib.util.module_from_spec(runner_spec)
        with patch.object(sys, 'path', [str(directory), *sys.path]):
            runner_spec.loader.exec_module(runner)
        command = ['refresh_401.py', '--case', str(self.root / 'case'), '--evidence', str(self.root / 'evidence'),
                   '--source', str(self.root / 'source.vmdk'), '--sha256', 'a' * 64,
                   '--release', '4.1.1', '--upgrade-image', str(self.root / 'candidate.img.gz'),
                   '--upgrade-sha256', 'b' * 64, '--source-manifest', str(self.root / 'source.manifest')]
        for baseline, profile in (('4.1.1', 'current-411'), ('4.0.0', 'legacy-400')):
            with patch.object(sys, 'argv', command + ['--baseline-release', baseline]), patch.object(runner, 'Case') as case:
                self.assertEqual(runner.main(), 0)
                actual = case.call_args.args[0]
                self.assertEqual(actual.release, '4.1.1')
                self.assertEqual((actual.baseline_release, actual.fixture_profile), (baseline, profile))
        with patch.object(sys, 'argv', command + ['--baseline-release', '4.1.1', '--fixture-profile', 'legacy-400']), \
                contextlib.redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit) as exited:
            runner.main()
        self.assertEqual(exited.exception.code, 2)
        self.assertIn('fixture profile does not match', error.getvalue())

    def test_external_acceptance_tool_records_hash_and_rejects_inflight_changes(self):
        directory = Path(spec.origin).parents[1] / 'tests/runtime'
        runner_spec = importlib.util.spec_from_file_location('runtime_tool_test', directory / 'refresh_401.py')
        runner = importlib.util.module_from_spec(runner_spec)
        with patch.object(sys, 'path', [str(directory), *sys.path]):
            runner_spec.loader.exec_module(runner)
        module = self.root / 'external_check.py'
        module.write_text('from dataclasses import dataclass\n@dataclass\nclass Check:\n    passed: bool\ndef run(case):\n    case.results["external_checked"] = Check(True).passed\n')
        case = runner.Case.__new__(runner.Case)
        case.args = SimpleNamespace(advanced_module=module, evidence=self.root)
        case.results = {'tooling_sha256': {}}
        case.advanced()
        self.assertTrue(case.results['external_checked'])
        self.assertEqual(case.results['tooling_sha256']['advanced_runtime'], {
            'path': str(module), 'sha256': gate.sha256(module), 'origin': 'external-acceptance-tool'})
        module.write_text('from pathlib import Path\ndef run(case):\n    Path(__file__).write_text("changed while running")\n')
        with self.assertRaisesRegex(AssertionError, 'changed during execution'):
            case.advanced()

    def test_outer_reboot_reads_the_current_guest_id_after_extended_checks(self):
        directory = Path(spec.origin).parents[1] / 'tests/runtime'
        runner_spec = importlib.util.spec_from_file_location('runtime_reboot_test', directory / 'refresh_401.py')
        runner = importlib.util.module_from_spec(runner_spec)
        with patch.object(sys, 'path', [str(directory), *sys.path]):
            runner_spec.loader.exec_module(runner)
        case = runner.Case.__new__(runner.Case)
        case.args = SimpleNamespace(release='4.1.1')
        old = '11111111-1111-4111-8111-111111111111'
        current = '22222222-2222-4222-8222-222222222222'
        next_boot = '33333333-3333-4333-8333-333333333333'
        case.results = {'steps': {}, 'boot_ids': [old]}
        with patch.object(case, 'step', return_value=(current + '\n').encode()) as read, \
                patch.object(case, 'ssh', return_value=SimpleNamespace(returncode=0)) as trigger, \
                patch.object(case, 'ready', return_value=next_boot) as ready, patch.object(case, 'save'):
            self.assertEqual(case.reboot_candidate(), next_boot)
            read.assert_called_once_with('before-real-reboot-boot-id', 'cat /proc/sys/kernel/random/boot_id')
            trigger.assert_called_once()
            ready.assert_called_once_with('4.1.1', previous=current)
            self.assertEqual(case.results['steps']['real-reboot']['previous_boot_id'], current)
        with patch.object(case, 'step', return_value=b'invalid boot output'), \
                patch.object(case, 'ssh') as trigger, self.assertRaisesRegex(AssertionError, 'invalid current boot'):
            case.reboot_candidate()
        trigger.assert_not_called()

    def test_archive_member_is_copied_without_following_links_or_paths(self):
        archive = self.root / 'fixture.tar'
        with tarfile.open(archive, 'w') as stream:
            member = tarfile.TarInfo('../../input.vmdk')
            member.size = 4
            stream.addfile(member, io.BytesIO(b'disk'))
        destination = self.root / 'safe.vmdk'
        gate.extract_one(archive, lambda path: path.name == 'input.vmdk', destination)
        self.assertEqual(destination.read_bytes(), b'disk')
        with tarfile.open(archive, 'w') as stream:
            member = tarfile.TarInfo('input.vmdk')
            member.type = tarfile.SYMTYPE
            member.linkname = '/etc/passwd'
            stream.addfile(member)
        with self.assertRaisesRegex(ValueError, 'regular archive input'):
            gate.extract_one(archive, lambda path: path.name == 'input.vmdk', self.root / 'other')
