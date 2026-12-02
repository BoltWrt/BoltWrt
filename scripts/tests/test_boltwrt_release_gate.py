"""Release cannot publish changed artifacts or incomplete runtime acceptance."""
import importlib.util
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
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
        result = {'status': 'passed', 'inputs': expected, 'boot_ids': ['a', 'b', 'c'],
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
                for suffix in ('combined.vmdk', 'combined.img.gz'):
                    (directory / ('boltwrt-4.1.1-x86-64-generic-squashfs-' + suffix)).write_bytes(target.encode())
            else:
                (directory / 'boltwrt-image').write_bytes(target.encode())
            record = {'status': 'passed', 'target': target, 'version': '4.1.1',
                      'source_commit': gate.source_commit(), 'firmware_artifact_id': '42', 'build_inputs_sha256': 'a' * 64,
                      'source_lock_sha256': gate.sha256(gate.ROOT / 'config/source-lock.json'),
                      'gate_tool_sha256': gate.sha256(spec.origin),
                      'firmware_files_sha256': gate.file_inventory(directory)}
            if target == 'x86-64':
                record['baseline_archive_sha256'] = gate.BASELINE['sha256']
                digest = gate.sha256(directory / 'boltwrt-4.1.1-x86-64-generic-squashfs-combined.vmdk')
                record['runtime'] = {
                    'fresh-bios': {'status': 'passed', 'result_sha256': 'b' * 64, 'inputs': {'source_sha256': digest}},
                    'upgrade-bios': {'status': 'passed', 'result_sha256': 'c' * 64, 'inputs': {'upgrade_sha256': digest}},
                }
            else:
                record['rax_fit_budget'] = {'checked': True}
            (receipts / (target + '.json')).write_text(json.dumps(record))
        gate.verify_release(firmware, receipts, '4.1.1')
        image = firmware / 'BoltWrt-Firmware_x86-64/boltwrt-4.1.1-x86-64-generic-squashfs-combined.vmdk'
        image.write_bytes(b'changed after acceptance')
        with self.assertRaisesRegex(ValueError, 'differ from accepted'):
            gate.verify_release(firmware, receipts, '4.1.1')
        image.write_bytes(b'x86-64')
        (firmware / 'BoltWrt-Firmware_unaccepted').mkdir()
        with self.assertRaisesRegex(ValueError, 'unexpected or missing'):
            gate.verify_release(firmware, receipts, '4.1.1')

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
