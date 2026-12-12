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
BASELINES = {
    '4.1.1': {
        'url': 'https://github.com/BoltWrt/BoltWrt/releases/download/v4.1.1/BoltWrt_x86-64_v4.1.1.tar.gz',
        'bytes': 604426890,
        'sha256': 'b298d65a2f2066d37d7109bd3d1b81421f4ab265917ab4c77705db0959049cb2',
        'source_commit': 'aa9618124ece6416b3a1462268192f44dd1eae93',
        'packages_commit': 'b5b79740ce96603615ecbbc3ac414858bf3425f8',
        'profile': 'current-411',
    },
    '4.0.0': {
        'url': 'https://github.com/BoltWrt/BoltWrt/releases/download/v4.0.0/BoltWrt_x86-64_v4.0.0.tar.gz',
        'bytes': 570335990,
        'sha256': '9cb99f69be67bc3f517d4c51fecfc547a4f142298d58a748ec7814f6490432b3',
        'profile': 'legacy-400',
    },
}
BASELINE = BASELINES['4.1.1']
X86_CASES = ('fresh-bios', 'fresh-uefi', 'upgrade-bios-enabled', 'upgrade-uefi-disabled',
             'upgrade-bios-disabled', 'upgrade-uefi-enabled', 'upgrade-historical-bios')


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


def validate_case(result, expected_inputs, upgraded, *, rollback_required=True):
    require(result.get('status') == 'passed' and result.get('inputs') == expected_inputs,
            'runtime result is incomplete or belongs to different input bytes')
    minimum_boots = (4 if rollback_required else 3) if upgraded else 2
    require(len(set(result.get('boot_ids', []))) >= minimum_boots, 'real boot/reboot evidence missing')
    required = ({'after-upgrade-packages', 'after-reboot-packages', 'after-upgrade-web', 'after-reboot-web'} if upgraded
                else {'fresh-packages', 'fresh-local', 'fresh-web', 'rebooted-fresh-packages',
                      'rebooted-fresh-local', 'rebooted-fresh-web'})
    required |= {'client-init-nft-dns-reload', 'local-proxy-and-tls', 'native-apk-trust'}
    steps = result.get('steps', {})
    require(required <= steps.keys(), 'mandatory runtime checks are missing')
    for name in required:
        require(steps[name].get('returncode', 0) == 0, 'mandatory runtime check failed: ' + name)
    if upgraded and rollback_required:
        require(result.get('normal_rollback_with_original_backup') is True, 'original-backup rollback was not accepted')


def checked_baseline(archive, version):
    info = BASELINES[version]
    require(archive is not None and archive.is_file() and not archive.is_symlink()
            and archive.stat().st_size == info['bytes'] and sha256(archive) == info['sha256'],
            f'official {version} baseline archive hash/size mismatch')
    return info


def efi_firmware(args):
    code, variables = args.efi_code, args.efi_vars
    require(bool(code) == bool(variables), 'UEFI requires matching CODE and VARS')
    if not code:
        for directory in ('/usr/share/OVMF', '/usr/share/ovmf'):
            for suffix in ('_4M', ''):
                candidate_code = Path(directory) / ('OVMF_CODE' + suffix + '.fd')
                candidate_vars = Path(directory) / ('OVMF_VARS' + suffix + '.fd')
                if candidate_code.is_file() and candidate_vars.is_file():
                    code, variables = candidate_code, candidate_vars
                    break
            if code:
                break
    require(code is not None and code.is_file() and variables.is_file(), 'missing OVMF CODE/VARS for mandatory UEFI cases')
    return code, variables


def run_x86(args, delivery):
    checked_baseline(args.baseline_archive, '4.1.1')
    checked_baseline(args.historical_baseline_archive, '4.0.0')
    code, variables = efi_firmware(args)
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=False)
    work.chmod(0o700)
    baselines = {}
    for version, archive in (('4.1.1', args.baseline_archive), ('4.0.0', args.historical_baseline_archive)):
        info = {'manifest': extract_one(archive, lambda name: name.name.endswith('.manifest'),
                                        work / (version + '.manifest'))}
        for mode in (('bios', 'uefi') if version == '4.1.1' else ('bios',)):
            suffix = 'combined-efi' if mode == 'uefi' else 'combined'
            info[mode] = {
                'disk': extract_one(archive, lambda name: name.name.endswith('-squashfs-' + suffix + '.vmdk'),
                                    work / (version + '-' + mode + '.vmdk')),
                'image': extract_one(archive, lambda name: name.name.endswith('-squashfs-' + suffix + '.img.gz'),
                                     work / (version + '-' + mode + '.img.gz')),
            }
        baselines[version] = info
    prefix = f'boltwrt-{args.release}-x86-64-generic-squashfs-'
    apk = extract_one(args.directory / delivery['apk_bundle']['name'],
                      lambda name: name.parts[:1] == ('apk',) and name.name.startswith('luci-i18n-passwall2-zh-cn-')
                      and name.name.endswith('.apk'), work / 'translation.apk')
    runner = ROOT / 'tests/runtime/refresh_401.py'
    results = {}
    for number, label in enumerate(X86_CASES):
        upgraded = label.startswith('upgrade-')
        mode = 'uefi' if 'uefi' in label else 'bios'
        version = '4.0.0' if label == 'upgrade-historical-bios' else '4.1.1'
        intent = 'disabled' if label.endswith('-disabled') else 'enabled'
        rollback_required = label in ('upgrade-bios-enabled', 'upgrade-historical-bios')
        suffix = 'combined-efi' if mode == 'uefi' else 'combined'
        fresh = artifact_file(args.directory, prefix + suffix + '.vmdk')
        upgrade = artifact_file(args.directory, prefix + suffix + '.img.gz')
        source = baselines[version][mode]['disk'] if upgraded else fresh
        # Keep private QMP/serial socket paths short, regardless of case labels.
        case, evidence = work / ('c' + str(number)), work / ('e' + str(number))
        command = [sys.executable, str(runner), '--case', str(case), '--evidence', str(evidence),
                   '--source', str(source), '--sha256', sha256(source), '--release', args.release,
                   '--apk', str(apk), '--intent', intent]
        expected = {'source_sha256': sha256(source), 'upgrade_sha256': None, 'apk_sha256': sha256(apk)}
        if mode == 'uefi':
            command += ['--efi-code', str(code), '--efi-vars', str(variables)]
        if upgraded:
            expected['upgrade_sha256'] = sha256(upgrade)
            command += ['--upgrade-image', str(upgrade), '--upgrade-sha256', expected['upgrade_sha256'],
                        '--baseline-release', version, '--fixture-profile', BASELINES[version]['profile'],
                        '--source-manifest', str(baselines[version]['manifest'])]
            if rollback_required:
                rollback = baselines[version][mode]['image']
                command += ['--rollback-image', str(rollback), '--rollback-sha256', sha256(rollback)]
        try:
            subprocess.run(command, check=True, timeout=14400)
            result_path = evidence / 'result.json'
            result = json.loads(result_path.read_text())
            require(result.get('candidate_release') == args.release and result.get('boot_mode') == mode
                    and result.get('service_intent') == intent, 'runtime checked a different release/mode/intent')
            if upgraded:
                require(result.get('baseline_release') == version
                        and result.get('baseline_profile') == BASELINES[version]['profile'],
                        'runtime used the wrong baseline/configuration profile')
                require('original-package-manifest' in result.get('steps', {}), 'official baseline package inventory was not checked')
                if version == '4.1.1':
                    backup = result.get('original_passwall2_backup', {})
                    require(backup.get('source_release') == version and backup.get('bytes', 0) > 0
                            and re.fullmatch(r'[0-9a-f]{64}', backup.get('sha256', '')) is not None,
                            'original official-version PassWall2 backup was not exported')
                    require({'after-upgrade-preserved-client-flow', 'after-reboot-preserved-client-flow'} <= result['steps'].keys(),
                            'original client enable/disable intent was not checked with runtime evidence')
            validate_case(result, expected, upgraded, rollback_required=rollback_required)
            results[label] = {'status': 'passed', 'inputs': expected, 'result_sha256': sha256(result_path),
                              'boot_mode': mode, 'service_intent': intent,
                              'baseline_release': version if upgraded else None,
                              'rollback_verified': rollback_required}
        finally:
            if (case / 'qmp.sock').exists():
                sys.path.insert(0, str(ROOT / 'tests/runtime'))
                import qemu_runtime
                qemu_runtime.quit_vm(SimpleNamespace(case=case))
    return results


def accept(args):
    local = args.command == 'accept-local'
    if local:
        require(not args.artifact_id, 'local acceptance must not claim a GitHub artifact ID')
    else:
        require(re.fullmatch(r'[1-9][0-9]*', args.artifact_id or '') is not None, 'missing current firmware artifact ID')
    require(not args.output.exists(), 'acceptance output already exists; use a new attempt')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    result = {'schema': 2, 'status': 'failed', 'target': args.target, 'version': args.release,
              'source_commit': source_commit(),
              'source_lock_sha256': sha256(ROOT / 'config/source-lock.json'),
              'gate_tool_sha256': sha256(Path(__file__))}
    try:
        delivery, inventory = checked_artifacts(args.directory, args.checks, args.target, args.release)
        result.update(firmware_files_sha256=inventory, build_inputs_sha256=delivery['build_inputs_sha256'])
        if local:
            result['build_origin'] = {
                'kind': 'local', 'build_inputs_sha256': delivery['build_inputs_sha256'],
                'build_state_sha256': sha256(args.checks / f'{args.target}-build-state.json'),
                'delivery_sha256': sha256(args.checks / f'{args.target}-delivery.json'),
            }
        else:
            result['firmware_artifact_id'] = args.artifact_id
            result['build_origin'] = {'kind': 'github-actions', 'artifact_id': args.artifact_id}
        if args.target == 'x86-64':
            result['runtime'] = run_x86(args, delivery)
            result['baseline_archive_sha256'] = BASELINE['sha256']
            result['historical_baseline_archive_sha256'] = BASELINES['4.0.0']['sha256']
            result['baseline'] = dict(BASELINE, release='4.1.1')
            result['scope'] = 'x86 BIOS/UEFI fresh boot/reboot, official 4.1.1 upgrades with enabled/disabled clients, historical 4.0.0 migration, local DNS/proxy, signed APK trust and original-backup rollback'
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
        require(result.get('build_origin') == {'kind': 'github-actions', 'artifact_id': result.get('firmware_artifact_id')}
                and re.fullmatch(r'[1-9][0-9]*', result.get('firmware_artifact_id', '')) is not None
                and re.fullmatch(r'[0-9a-f]{64}', result.get('build_inputs_sha256', '')) is not None,
                'acceptance is not bound to a build artifact and frozen inputs')
        if target == 'x86-64':
            runtime = result.get('runtime', {})
            require(set(runtime) == set(X86_CASES) and result.get('baseline_archive_sha256') == BASELINE['sha256']
                    and result.get('historical_baseline_archive_sha256') == BASELINES['4.0.0']['sha256'],
                    'mandatory x86 fresh/upgrade acceptance is missing')
            for case in runtime.values():
                require(case.get('status') == 'passed' and re.fullmatch(r'[0-9a-f]{64}', case.get('result_sha256', '')),
                        'runtime acceptance did not complete')
            prefix = f'boltwrt-{version}-x86-64-generic-squashfs-'
            for label, case in runtime.items():
                suffix = 'combined-efi' if 'uefi' in label else 'combined'
                key = 'upgrade_sha256' if label.startswith('upgrade-') else 'source_sha256'
                extension = '.img.gz' if label.startswith('upgrade-') else '.vmdk'
                require(case['inputs'][key] == result['firmware_files_sha256'][prefix + suffix + extension],
                        'runtime inputs differ from the released firmware')
                if label in ('upgrade-bios-enabled', 'upgrade-historical-bios'):
                    require(case.get('rollback_verified') is True, 'mandatory original-backup rollback missing')
        else:
            require(bool(result.get('rax_fit_budget')), 'RAX artifact structure acceptance is missing')
        require(result.get('firmware_files_sha256') == file_inventory(directory / ('BoltWrt-Firmware_' + target)),
                'release firmware bytes differ from accepted artifacts')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('accept', 'accept-local', 'verify-release', 'baseline-url'))
    parser.add_argument('--target', choices=TARGETS)
    parser.add_argument('--directory', type=Path)
    parser.add_argument('--checks', type=Path)
    parser.add_argument('--receipts', type=Path)
    parser.add_argument('--artifact-id')
    parser.add_argument('--baseline-archive', type=Path)
    parser.add_argument('--historical-baseline-archive', type=Path)
    parser.add_argument('--baseline-release', choices=BASELINES, default='4.1.1',
                        help='selects baseline-url only; acceptance always retains both required baselines')
    parser.add_argument('--efi-code', type=Path)
    parser.add_argument('--efi-vars', type=Path)
    parser.add_argument('--work', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--release-tag', default='')
    args = parser.parse_args()
    args.release = version_from_tag(args.release_tag) if args.release_tag else source_lock()['version']
    if args.command == 'baseline-url':
        print(BASELINES[args.baseline_release]['url'])
    elif args.command == 'verify-release':
        require(args.directory and args.receipts, 'provide firmware and receipt directories')
        verify_release(args.directory, args.receipts, args.release)
    else:
        require(args.target and args.directory and args.checks and args.work and args.output, 'incomplete acceptance inputs')
        accept(args)


if __name__ == '__main__':
    main()
