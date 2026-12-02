#!/usr/bin/env python3
"""Accept exact downloaded build artifacts before they can become a release."""
import argparse
import importlib.util
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
from types import SimpleNamespace

from boltwrt_inputs import sha256
from boltwrt_product import TARGETS, source_lock
from boltwrt_version import version_from_tag

ROOT = Path(__file__).resolve().parents[1]
BASELINE = {
    'url': 'https://github.com/BoltWrt/BoltWrt/releases/download/v4.0.0/BoltWrt_x86-64_v4.0.0.tar.gz',
    'bytes': 570335990,
    'sha256': '9cb99f69be67bc3f517d4c51fecfc547a4f142298d58a748ec7814f6490432b3',
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def source_commit():
    return subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], text=True).strip()


def artifact_file(directory, name):
    require(isinstance(name, str) and PurePosixPath(name).name == name, 'invalid artifact filename')
    path = directory / name
    require(path.is_file() and not path.is_symlink(), 'missing/invalid artifact: ' + name)
    return path


def file_inventory(directory):
    entries = sorted(directory.iterdir())
    require(bool(entries), 'empty firmware artifact')
    return {path.name: sha256(artifact_file(directory, path.name)) for path in entries}


def checked_artifacts(directory, checks, target, version):
    delivery_path = checks / f'{target}-delivery.json'
    delivery = json.loads(delivery_path.read_text())
    require(delivery['target'] == target and delivery['version'] == version, 'delivery target/version mismatch')
    require(delivery['source_commit'] == source_commit(), 'delivery belongs to a different source commit')
    require(delivery['source_lock_sha256'] == sha256(ROOT / 'config/source-lock.json'), 'delivery source lock mismatch')
    inputs = checks / f'{target}-inputs.json'
    require(sha256(inputs) == delivery['build_inputs_sha256'], 'build input receipt mismatch')
    require(json.loads(inputs.read_text()) == delivery['build_inputs'], 'embedded build inputs differ')
    require(delivery['build_inputs']['source_commit'] == delivery['source_commit'], 'build source identity mismatch')
    state = json.loads((checks / f'{target}-build-state.json').read_text())
    require(state.get('status') == 'built' and state.get('build_inputs_sha256') == delivery['build_inputs_sha256'],
            'missing successful build for these inputs')
    for name, expected in state['artifacts_sha256'].items():
        require(sha256(artifact_file(directory, name)) == expected, 'artifact differs from successful build: ' + name)
    for name, info in delivery['images'].items():
        require(sha256(artifact_file(directory, name)) == info['sha256'], 'image hash mismatch: ' + name)
    software = delivery['software']
    require(software['build_inputs_sha256'] == delivery['build_inputs_sha256'], 'software checked different inputs')
    require(sha256(artifact_file(directory, software['rootfs'])) == software['rootfs_sha256'], 'rootfs hash mismatch')
    manifests = list(directory.glob('boltwrt-*.manifest'))
    require(len(manifests) == 1 and sha256(artifact_file(directory, manifests[0].name)) == software['manifest_sha256'],
            'candidate manifest mismatch')
    bundle = delivery['apk_bundle']
    require(sha256(artifact_file(directory, bundle['name'])) == bundle['sha256'], 'signed APK bundle mismatch')
    inventory = file_inventory(directory)
    require(set(inventory) == set(state['artifacts_sha256']) | {bundle['name']},
            'firmware artifact includes files outside the completed build and signed delivery')
    return delivery, inventory


def extract_one(archive, predicate, destination):
    """Copy one regular member, never archive paths, links or device entries."""
    with tarfile.open(archive, 'r:*') as stream:
        matches = [member for member in stream.getmembers() if predicate(PurePosixPath(member.name))]
        require(len(matches) == 1 and matches[0].isfile(), 'expected exactly one regular archive input')
        with stream.extractfile(matches[0]) as source, destination.open('xb') as output:
            shutil.copyfileobj(source, output)
    return destination


def validate_case(result, expected_inputs, upgraded):
    require(result.get('status') == 'passed' and result.get('inputs') == expected_inputs,
            'runtime result is incomplete or belongs to different input bytes')
    require(len(set(result.get('boot_ids', []))) >= (3 if upgraded else 2), 'real boot/reboot evidence missing')
    required = ({'after-upgrade-packages', 'after-reboot-packages', 'client-init-nft-dns-reload',
                 'local-proxy-and-tls', 'native-apk-trust', 'after-upgrade-web', 'after-reboot-web'} if upgraded
                else {'fresh-packages', 'fresh-local', 'fresh-web', 'rebooted-fresh-packages',
                      'rebooted-fresh-local', 'rebooted-fresh-web'})
    steps = result.get('steps', {})
    require(required <= steps.keys(), 'mandatory runtime checks are missing')
    for name in required:
        require(steps[name].get('returncode', 0) == 0, 'mandatory runtime check failed: ' + name)
    if upgraded:
        require(result.get('normal_rollback_with_original_backup') is True, 'original-backup rollback was not accepted')


def run_x86(args, delivery):
    archive = args.baseline_archive
    require(archive is not None and archive.is_file() and archive.stat().st_size == BASELINE['bytes']
            and sha256(archive) == BASELINE['sha256'], 'official 4.0.0 baseline archive hash/size mismatch')
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=False)
    work.chmod(0o700)
    baseline = extract_one(archive, lambda name: name.name.endswith('-squashfs-combined.vmdk'), work / 'base.vmdk')
    rollback = extract_one(archive, lambda name: name.name.endswith('-squashfs-combined.img.gz'), work / 'base.img.gz')
    prefix = f'boltwrt-{args.release}-x86-64-generic-squashfs-'
    fresh = artifact_file(args.directory, prefix + 'combined.vmdk')
    upgrade = artifact_file(args.directory, prefix + 'combined.img.gz')
    apk = extract_one(args.directory / delivery['apk_bundle']['name'],
                      lambda name: name.parts[:1] == ('apk',) and name.name.startswith('luci-i18n-passwall2-zh-cn-')
                      and name.name.endswith('.apk'), work / 'translation.apk')
    runner = ROOT / 'tests/runtime/refresh_401.py'
    results = {}
    for label, source, upgraded in (('fresh-bios', fresh, False), ('upgrade-bios', baseline, True)):
        case, evidence = work / label, work / (label + '-evidence')
        command = [sys.executable, str(runner), '--case', str(case), '--evidence', str(evidence),
                   '--source', str(source), '--sha256', sha256(source), '--release', args.release]
        expected = {'source_sha256': sha256(source), 'upgrade_sha256': None, 'apk_sha256': None}
        if upgraded:
            expected.update(upgrade_sha256=sha256(upgrade), apk_sha256=sha256(apk))
            command += ['--upgrade-image', str(upgrade), '--upgrade-sha256', expected['upgrade_sha256'],
                        '--apk', str(apk), '--rollback-image', str(rollback), '--rollback-sha256', sha256(rollback)]
        try:
            subprocess.run(command, check=True, timeout=7200)
            result_path = evidence / 'result.json'
            result = json.loads(result_path.read_text())
            require(result.get('candidate_release') == args.release, 'runtime checked a different release')
            validate_case(result, expected, upgraded)
            results[label] = {'status': 'passed', 'inputs': expected, 'result_sha256': sha256(result_path)}
        finally:
            # Also stop a daemonized guest if the runner itself was terminated.
            if (case / 'qmp.sock').exists():
                sys.path.insert(0, str(ROOT / 'tests/runtime'))
                import qemu_runtime
                qemu_runtime.quit_vm(SimpleNamespace(case=case))
    return results


def accept(args):
    require(re.fullmatch(r'[1-9][0-9]*', args.artifact_id or '') is not None, 'missing current firmware artifact ID')
    require(not args.output.exists(), 'acceptance output already exists; use a new attempt')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    result = {'schema': 1, 'status': 'failed', 'target': args.target, 'version': args.release,
              'source_commit': source_commit(), 'firmware_artifact_id': args.artifact_id,
              'source_lock_sha256': sha256(ROOT / 'config/source-lock.json'),
              'gate_tool_sha256': sha256(Path(__file__))}
    try:
        delivery, inventory = checked_artifacts(args.directory, args.checks, args.target, args.release)
        result.update(firmware_files_sha256=inventory, build_inputs_sha256=delivery['build_inputs_sha256'])
        if args.target == 'x86-64':
            result['runtime'] = run_x86(args, delivery)
            result['baseline_archive_sha256'] = BASELINE['sha256']
            result['scope'] = 'x86 BIOS fresh boot/reboot, configuration-preserving upgrade, DNS reload, local proxy, APK trust and original-backup rollback'
        else:
            spec = importlib.util.spec_from_file_location('verify', ROOT / 'scripts/boltwrt-verify.py')
            verify = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(verify)
            result['rax_fit_budget'] = verify.check_rax_fit_budget(args.directory, args.release)
            result['scope'] = 'RAX downloaded artifact hashes and FIT budgets; source/payload checks ran during build; no RAX hardware boot'
        require(file_inventory(args.directory) == inventory, 'candidate artifacts changed during acceptance')
        result['status'] = 'passed'
    finally:
        # No guest logs, disks, backups, passwords or private fixtures are public.
        args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')


def verify_release(directory, receipts, version):
    require({path.name for path in directory.iterdir()} == {"BoltWrt-Firmware_" + target for target in TARGETS},
            "unexpected or missing release target directory")
    require({path.name for path in receipts.glob('*.json')} == {target + '.json' for target in TARGETS},
            'release requires exactly one acceptance receipt for each product target')
    for target in TARGETS:
        result = json.loads((receipts / (target + '.json')).read_text())
        require(result.get('status') == 'passed' and result.get('target') == target and result.get('version') == version,
                'missing or failed target acceptance')
        require(result.get('source_commit') == source_commit()
                and result.get('source_lock_sha256') == sha256(ROOT / 'config/source-lock.json')
                and result.get('gate_tool_sha256') == sha256(Path(__file__)), 'acceptance source/tooling mismatch')
        require(re.fullmatch(r'[1-9][0-9]*', result.get('firmware_artifact_id', '')) is not None
                and re.fullmatch(r'[0-9a-f]{64}', result.get('build_inputs_sha256', '')) is not None,
                'acceptance is not bound to a build artifact and frozen inputs')
        if target == 'x86-64':
            runtime = result.get('runtime', {})
            require(set(runtime) == {'fresh-bios', 'upgrade-bios'}
                    and result.get('baseline_archive_sha256') == BASELINE['sha256'],
                    'mandatory x86 fresh/upgrade acceptance is missing')
            for case in runtime.values():
                require(case.get('status') == 'passed' and re.fullmatch(r'[0-9a-f]{64}', case.get('result_sha256', '')),
                        'runtime acceptance did not complete')
            prefix = f'boltwrt-{version}-x86-64-generic-squashfs-'
            require(runtime['fresh-bios']['inputs']['source_sha256'] == result['firmware_files_sha256'][prefix + 'combined.vmdk']
                    and runtime['upgrade-bios']['inputs']['upgrade_sha256'] == result['firmware_files_sha256'][prefix + 'combined.img.gz'],
                    'runtime inputs differ from the released firmware')
        else:
            require(bool(result.get('rax_fit_budget')), 'RAX artifact structure acceptance is missing')
        require(result.get('firmware_files_sha256') == file_inventory(directory / ('BoltWrt-Firmware_' + target)),
                'release firmware bytes differ from accepted artifacts')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('accept', 'verify-release', 'baseline-url'))
    parser.add_argument('--target', choices=TARGETS)
    parser.add_argument('--directory', type=Path)
    parser.add_argument('--checks', type=Path)
    parser.add_argument('--receipts', type=Path)
    parser.add_argument('--artifact-id')
    parser.add_argument('--baseline-archive', type=Path)
    parser.add_argument('--work', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--release-tag', default='')
    args = parser.parse_args()
    args.release = version_from_tag(args.release_tag) if args.release_tag else source_lock()['version']
    if args.command == 'baseline-url':
        print(BASELINE['url'])
    elif args.command == 'verify-release':
        require(args.directory and args.receipts, 'provide firmware and receipt directories')
        verify_release(args.directory, args.receipts, args.release)
    else:
        require(args.target and args.directory and args.checks and args.work and args.output, 'incomplete acceptance inputs')
        accept(args)


if __name__ == '__main__':
    main()
