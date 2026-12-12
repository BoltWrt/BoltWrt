"""Real Git/input drift must prevent re-labelling previously checked artifacts."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('inputs', Path(__file__).parents[1] / 'boltwrt_inputs.py')
inputs = importlib.util.module_from_spec(spec)
with patch.object(sys, 'path', [str(Path(spec.origin).parent), *sys.path]):
    spec.loader.exec_module(inputs)


class BuildInputTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        for name in ('config', 'scripts', 'logs', 'feeds/example'):
            (self.root / name).mkdir(parents=True)
        (self.root / '.gitignore').write_text('/logs\n/feeds\n/.config\n/bin\n/files\n/package/feeds\n')
        (self.root / 'config/source-lock.json').write_text('{}\n')
        cgi_patch = self.root / inputs.UWSGI_CGI_PATCH
        cgi_patch.parent.mkdir(parents=True)
        cgi_patch.write_bytes((Path(__file__).resolve().parents[2] / inputs.UWSGI_CGI_PATCH).read_bytes())
        (self.root / '.config').write_text('CONFIG_FIXTURE=y\n')
        (self.root / 'scripts/boltwrt-tool.py').write_text('# checked tool\n')
        (self.root / 'feeds/example/patched').write_text('known patch\n')
        prepared = {'source_lock_sha256': inputs.sha256(self.root / 'config/source-lock.json'),
                    'patched_files_sha256': {'feeds/example/patched': inputs.sha256(self.root / 'feeds/example/patched')}}
        (self.root / 'logs/prepare-sources.json').write_text(json.dumps(prepared))
        self.git('init', '-q')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.git('config', 'user.name', 'Build fixture')
        self.git('add', '.')
        self.git('commit', '-qm', 'fixture')
        output = self.root / 'bin/targets/x86/64'
        output.mkdir(parents=True)
        (output / 'boltwrt-fixture.img.gz').write_bytes(b'completed image fixture')

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.root), *args])

    def test_clean_release_roundtrip_and_record_binding(self):
        record = inputs.freeze(self.root, 'x86-64', 'v4.1.1')
        inputs.record_success(self.root, 'x86-64')
        actual, digest = inputs.validate(self.root, 'x86-64')
        self.assertEqual(record, actual)
        inputs.bind({'build_inputs_sha256': digest}, digest)
        with self.assertRaisesRegex(ValueError, 'different build inputs'):
            inputs.bind({'build_inputs_sha256': 'old'}, digest)

    def test_changed_commit_cannot_relabel_old_artifacts(self):
        inputs.freeze(self.root, 'x86-64')
        self.git('commit', '--allow-empty', '-qm', 'different source identity')
        with self.assertRaisesRegex(ValueError, 'changed since'):
            inputs.validate(self.root, 'x86-64')

    def test_config_tool_and_patch_changes_are_rejected(self):
        inputs.freeze(self.root, 'x86-64')
        for name in ('.config', 'scripts/boltwrt-tool.py', 'feeds/example/patched'):
            with self.subTest(name=name):
                path = self.root / name
                original = path.read_bytes()
                path.write_bytes(original + b'changed\n')
                with self.assertRaises(ValueError):
                    inputs.validate(self.root, 'x86-64')
                path.write_bytes(original)

    def test_required_cgi_patch_is_directly_bound_even_if_git_hides_a_change(self):
        record = inputs.freeze(self.root, 'x86-64')
        name = inputs.UWSGI_CGI_PATCH
        self.assertEqual(record['input_sha256'][name], inputs.sha256(self.root / name))
        self.git('update-index', '--assume-unchanged', name)
        path = self.root / name
        path.write_bytes(path.read_bytes() + b'changed patch\n')
        self.assertEqual(self.git('status', '--porcelain'), b'')
        with self.assertRaisesRegex(ValueError, 'changed since'):
            inputs.check_snapshot(self.root, 'x86-64')

    def test_required_cgi_patch_cannot_be_missing_or_a_symlink(self):
        inputs.freeze(self.root, 'x86-64')
        path = self.root / inputs.UWSGI_CGI_PATCH
        path.unlink()
        with self.assertRaisesRegex(ValueError, 'not a regular file.*cgi-preserve'):
            inputs.check_snapshot(self.root, 'x86-64')
        path.symlink_to(self.root / 'config/source-lock.json')
        with self.assertRaisesRegex(ValueError, 'not a regular file.*cgi-preserve'):
            inputs.freeze(self.root, 'x86-64')

    def test_release_rejects_dirty_but_local_build_records_exact_diff(self):
        path = self.root / 'scripts/boltwrt-tool.py'
        path.write_text('# local candidate\n')
        with self.assertRaisesRegex(ValueError, 'clean source'):
            inputs.freeze(self.root, 'x86-64', 'v4.1.1')
        record = inputs.freeze(self.root, 'x86-64')
        inputs.record_success(self.root, 'x86-64')
        self.assertTrue(record['dirty'])
        inputs.validate(self.root, 'x86-64')
        path.write_text('# another local candidate\n')
        with self.assertRaisesRegex(ValueError, 'changed since'):
            inputs.validate(self.root, 'x86-64')

    def test_untracked_source_content_is_bound_and_missing_freeze_fails(self):
        with self.assertRaisesRegex(ValueError, 'missing frozen'):
            inputs.validate(self.root, 'x86-64')
        path = self.root / 'new-source'
        path.write_text('first')
        inputs.freeze(self.root, 'x86-64')
        path.write_text('second')
        with self.assertRaisesRegex(ValueError, 'changed since'):
            inputs.validate(self.root, 'x86-64')

    def test_refreeze_cannot_relabel_existing_build_and_failed_make_revokes_success(self):
        inputs.freeze(self.root, 'x86-64')
        inputs.record_success(self.root, 'x86-64')
        self.git('commit', '--allow-empty', '-qm', 'new source')
        inputs.freeze(self.root, 'x86-64')
        with self.assertRaisesRegex(ValueError, 'not from a successful build'):
            inputs.validate(self.root, 'x86-64')
        inputs.record_success(self.root, 'x86-64')
        with patch.object(inputs, 'freeze'), patch.object(inputs.subprocess, 'run', side_effect=[subprocess.CompletedProcess([], 1), subprocess.CalledProcessError(1, 'make')]):
            with self.assertRaises(subprocess.CalledProcessError):
                inputs.build(self.root, 'x86-64')
        with self.assertRaisesRegex(ValueError, 'missing successful build'):
            inputs.validate(self.root, 'x86-64')

    def test_build_output_mutation_revokes_success(self):
        inputs.freeze(self.root, 'x86-64')
        inputs.record_success(self.root, 'x86-64')
        (self.root / 'bin/targets/x86/64/boltwrt-fixture.img.gz').write_bytes(b'changed image')
        with self.assertRaisesRegex(ValueError, 'not from a successful build'):
            inputs.validate(self.root, 'x86-64')

    def test_feed_business_source_changes_are_bound_even_outside_declared_patches(self):
        repo = self.root / 'feeds/example'
        def feed_git(*args):
            return subprocess.check_output(['git', '-C', str(repo), *args])
        feed_git('init', '-q')
        feed_git('config', 'user.email', 'fixture@example.invalid')
        feed_git('config', 'user.name', 'Feed fixture')
        (repo / 'business.lua').write_text('return 1\n')
        feed_git('add', '.')
        feed_git('commit', '-qm', 'locked feed')
        commit = feed_git('rev-parse', 'HEAD').decode().strip()
        lock = self.root / 'config/source-lock.json'
        lock.write_text(json.dumps({'feeds': {'example': {'commit': commit}}}))
        prepared_path = self.root / 'logs/prepare-sources.json'
        prepared = json.loads(prepared_path.read_text())
        prepared.update(source_lock_sha256=inputs.sha256(lock), feeds={'example': {'commit': commit}})
        prepared_path.write_text(json.dumps(prepared))
        inputs.freeze(self.root, 'x86-64')
        (repo / 'business.lua').write_text('return 2\n')
        with self.assertRaisesRegex(ValueError, 'changed since'):
            inputs.check_snapshot(self.root, 'x86-64')
        self.git('add', 'config/source-lock.json')
        self.git('commit', '-qm', 'lock feed')
        with self.assertRaisesRegex(ValueError, 'undeclared feed changes'):
            inputs.freeze(self.root, 'x86-64', 'v4.1.1')
        (repo / 'business.lua').write_text('return 1\n')
        (repo / 'patched').chmod(0o755)
        with self.assertRaisesRegex(ValueError, 'undeclared feed changes'):
            inputs.freeze(self.root, 'x86-64', 'v4.1.1')

    def test_ignored_rootfs_overlay_content_modes_and_links_are_bound(self):
        inputs.freeze(self.root, 'x86-64', 'v4.1.1')
        directory = self.root / 'files/etc'
        directory.mkdir(parents=True)
        hostname = directory / 'hostname'
        hostname.write_text('fixture-router\n')
        hostname.chmod(0o644)
        with self.assertRaisesRegex(ValueError, 'custom rootfs files overlay'):
            inputs.check_snapshot(self.root, 'x86-64')
        inputs.freeze(self.root, 'x86-64')
        hostname.chmod(0o600)
        with self.assertRaisesRegex(ValueError, 'changed since'):
            inputs.check_snapshot(self.root, 'x86-64')
        link = directory / 'config-link'
        link.symlink_to('/etc/config/network')
        inputs.freeze(self.root, 'x86-64')
        link.unlink()
        link.symlink_to('/etc/config/firewall')
        with self.assertRaisesRegex(ValueError, 'changed since'):
            inputs.check_snapshot(self.root, 'x86-64')

    def test_ignored_provider_symlink_cannot_redirect_the_build(self):
        providers = self.root / 'package/feeds/example'
        providers.mkdir(parents=True)
        link = providers / 'example'
        link.symlink_to(self.root / 'feeds/example', target_is_directory=True)
        prepared_path = self.root / 'logs/prepare-sources.json'
        prepared = json.loads(prepared_path.read_text())
        prepared['selected_providers'] = {'feeds/example': 'example'}
        prepared_path.write_text(json.dumps(prepared))
        inputs.freeze(self.root, 'x86-64')
        other = self.root / 'feeds/other'
        other.mkdir()
        link.unlink()
        link.symlink_to(other, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'provider differs'):
            inputs.check_snapshot(self.root, 'x86-64')
