"""Freeze build inputs once and bind later checks to that exact source state."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess

from boltwrt_product import TARGETS
from boltwrt_version import version_from_tag

UWSGI_CGI_PATCH = 'config/patches/uwsgi/100-cgi-preserve-early-response.patch'


def sha256(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args])


def untracked_files(root):
    result = {}
    for raw in git(root, 'ls-files', '--others', '--exclude-standard', '-z').split(b'\0'):
        if raw:
            name = raw.decode()
            path = root / name
            if path.is_symlink() or not path.is_file():
                raise ValueError('untracked source is not a regular file: ' + name)
            result[name] = sha256(path)
    return result


def feed_inputs(root, lock, prepared, formal):
    records = prepared.get('feeds', {})
    if set(records) != set(lock.get('feeds', {})):
        raise ValueError('prepared feeds differ from the current source lock')
    repositories = {}
    for name, info in records.items():
        if not name.isidentifier() or info['commit'] != lock['feeds'][name]['commit']:
            raise ValueError('prepared feed identity mismatch: ' + name)
        repositories['feeds/' + name] = info['commit']
        children = lock.get('submodules', {}).get(name, {})
        if info.get('submodules', {}) != children:
            raise ValueError('prepared submodule identity mismatch: ' + name)
        for path, commit in children.items():
            if Path(path).is_absolute() or '..' in Path(path).parts:
                raise ValueError('unsafe locked submodule path')
            repositories['feeds/' + name + '/' + path] = commit
    result = {}
    for relative, expected in repositories.items():
        repo = root / relative
        if repo.is_symlink() or git(repo, 'rev-parse', 'HEAD').decode().strip() != expected:
            raise ValueError('actual feed/submodule commit differs from lock: ' + relative)
        changed = {raw.decode() for raw in git(repo, 'diff', '--name-only', '-z', '--ignore-submodules=dirty', 'HEAD').split(b'\0') if raw}
        declared = {name.removeprefix(relative + '/') for name in prepared.get('patched_files_sha256', {})
                    if name.startswith(relative + '/')}
        untracked = untracked_files(repo)
        if formal and (changed - declared or untracked or git(repo, 'diff', '--cached', '--name-only')
                       or git(repo, 'diff', '--summary', '--ignore-submodules=dirty', 'HEAD')):
            raise ValueError('tagged build has undeclared feed changes: ' + relative)
        result[relative] = {'commit': expected,
                            'diff_sha256': hashlib.sha256(git(repo, 'diff', '--binary', '--ignore-submodules=dirty', 'HEAD', '--')).hexdigest(),
                            'untracked_sha256': untracked}
    return result


def provider_inputs(root, prepared):
    # Reuse the preparation guard without registering feeds or applying patches.
    spec = importlib.util.spec_from_file_location('input_prepare_guard', Path(__file__).with_name('boltwrt-prepare.py'))
    prepare = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(prepare)
    allowed, result = {}, {}
    for source, feed in prepared.get('selected_providers', {}).items():
        if (not isinstance(source, str) or Path(source).is_absolute() or '..' in Path(source).parts
                or not isinstance(feed, str) or not feed.isidentifier()):
            raise ValueError('invalid prepared provider path')
        link = root / 'package/feeds' / feed / Path(source).name
        expected = (root / source).resolve(strict=True)
        if not link.is_symlink() or link.resolve(strict=True) != expected:
            raise ValueError('build-visible provider differs from preparation: ' + str(link))
        allowed[link] = {expected}
        result[str(link.relative_to(root))] = source
    prepare.verify_package_tree(root, allowed)
    return result


def overlay_inputs(root, formal):
    directory = root / 'files'
    if directory.is_symlink():
        raise ValueError('custom rootfs files directory must not be a symlink')
    if not directory.exists():
        return {}
    if not directory.is_dir():
        raise ValueError('custom rootfs files must be a directory')
    if formal and any(directory.iterdir()):
        raise ValueError('tagged product builds cannot include a custom rootfs files overlay')
    result = {}
    for path in sorted(directory.rglob('*')):
        info = path.lstat()
        entry = {'mode': stat.S_IMODE(info.st_mode), 'mtime_ns': info.st_mtime_ns}
        if path.is_symlink():
            entry.update(type='symlink', target=os.readlink(path))
        elif stat.S_ISREG(info.st_mode):
            entry.update(type='file', sha256=sha256(path))
        elif stat.S_ISDIR(info.st_mode):
            entry.update(type='directory')
        else:
            raise ValueError('unsupported special file in rootfs overlay')
        result[str(path.relative_to(directory))] = entry
    return result


def snapshot(root, target, release_tag=''):
    root = Path(root).resolve(strict=True)
    if target not in TARGETS:
        raise ValueError('unknown product target')
    prepared_path = root / 'logs/prepare-sources.json'
    prepared = json.loads(prepared_path.read_text())
    lock = json.loads((root / 'config/source-lock.json').read_text())
    lock_hash = sha256(root / 'config/source-lock.json')
    if prepared['source_lock_sha256'] != lock_hash:
        raise ValueError('source preparation does not match the current lock')
    status = git(root, 'status', '--porcelain=v1', '--untracked-files=all').decode()
    if release_tag:
        version_from_tag(release_tag)
        if status:
            raise ValueError('a tagged release requires a clean source worktree')
    untracked = untracked_files(root)
    feeds = feed_inputs(root, lock, prepared, bool(release_tag))
    providers = provider_inputs(root, prepared)
    overlay = overlay_inputs(root, bool(release_tag))
    files = {'.config', 'config/source-lock.json', 'logs/prepare-sources.json', UWSGI_CGI_PATCH}
    files.update(str(path.relative_to(root)) for path in (root / 'scripts').glob('boltwrt*') if path.is_file())
    files.update(prepared.get('patched_files_sha256', {}))
    for name, expected in prepared.get('patched_files_sha256', {}).items():
        if Path(name).is_absolute() or '..' in Path(name).parts or sha256(root / name) != expected:
            raise ValueError('prepared patch changed: ' + name)
    digests = {}
    for name in sorted(files):
        path = root / name
        if path.is_symlink() or not path.is_file():
            raise ValueError('build input is not a regular file: ' + name)
        digests[name] = sha256(path)
    return {'schema': 1, 'target': target, 'release_tag': release_tag,
            'source_commit': git(root, 'rev-parse', 'HEAD').decode().strip(),
            'source_tree': git(root, 'rev-parse', 'HEAD^{tree}').decode().strip(),
            'dirty': bool(status), 'status': status,
            'tracked_diff_sha256': hashlib.sha256(git(root, 'diff', '--binary', 'HEAD', '--')).hexdigest(),
            'untracked_sha256': untracked, 'feeds': feeds, 'providers': providers,
            'rootfs_overlay': overlay, 'input_sha256': digests}


def record_path(root, target):
    return Path(root) / f'logs/boltwrt/{target}-inputs.json'


def freeze(root, target, release_tag=''):
    record = snapshot(root, target, release_tag)
    path = record_path(root, target)
    path.parent.mkdir(parents=True, exist_ok=True)
    # An explicit freeze starts a new build. Checks never create or refresh it.
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(record, indent=2, sort_keys=True) + '\n')
    temporary.replace(path)
    return record


def check_snapshot(root, target):
    path = record_path(root, target)
    if not path.is_file() or path.is_symlink():
        raise ValueError('missing frozen build inputs; run boltwrt_inputs.py freeze before building')
    recorded = json.loads(path.read_text())
    if snapshot(root, target, recorded.get('release_tag', '')) != recorded:
        raise ValueError('source/configuration/tooling changed since the build input freeze; rebuild before verification')
    return recorded, sha256(path)


def build_outputs(root, target):
    directory = Path(root) / 'bin/targets' / TARGETS[target]['directory']
    outputs = {}
    for path in sorted(directory.glob('boltwrt-*')):
        if path.name.endswith(('-build.json', '-SHA256SUMS', '-installed-packages.tar.gz')):
            continue
        if path.is_symlink() or not path.is_file():
            raise ValueError('build output is not a regular artifact: ' + path.name)
        outputs[path.name] = sha256(path)
    if not outputs:
        raise ValueError('successful build produced no firmware artifacts')
    return outputs


def record_success(root, target):
    _, input_hash = check_snapshot(root, target)
    state = {'schema': 1, 'status': 'built', 'build_inputs_sha256': input_hash,
             'artifacts_sha256': build_outputs(root, target)}
    path = record_path(root, target).with_name(target + '-build-state.json')
    path.write_text(json.dumps(state, indent=2, sort_keys=True) + '\n')


def build(root, target, release_tag='', jobs=1):
    if jobs < 1:
        raise ValueError('build jobs must be positive')
    freeze(root, target, release_tag)
    # Invalidate even a previous successful attempt with identical inputs. A
    # failed incremental build must not regain acceptance from an older run.
    state = record_path(root, target).with_name(target + '-build-state.json')
    state.unlink(missing_ok=True)
    result = subprocess.run(['make', f'-j{jobs}', 'CONFIG_AUTOREMOVE=y'], cwd=root)
    if result.returncode:
        subprocess.run(['make', '-j1', 'V=s', 'CONFIG_AUTOREMOVE=y'], cwd=root, check=True)
    record_success(root, target)


def validate(root, target):
    recorded, input_hash = check_snapshot(root, target)
    path = record_path(root, target).with_name(target + '-build-state.json')
    if not path.is_file() or path.is_symlink():
        raise ValueError('missing successful build state; run boltwrt_inputs.py build')
    state = json.loads(path.read_text())
    if (state.get('status') != 'built' or state.get('build_inputs_sha256') != input_hash
            or state.get('artifacts_sha256') != build_outputs(root, target)):
        raise ValueError('firmware artifacts are not from a successful build of these frozen inputs')
    return recorded, input_hash


def bind(record, input_hash):
    if record.get('build_inputs_sha256') != input_hash:
        raise ValueError('artifact checks belong to different build inputs')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('freeze', 'build', 'check'))
    parser.add_argument('--build-root', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--target', required=True, choices=TARGETS)
    parser.add_argument('--release-tag', default='')
    parser.add_argument('--jobs', type=int, default=os.cpu_count() or 1)
    args = parser.parse_args()
    if args.command == 'freeze':
        freeze(args.build_root, args.target, args.release_tag)
    elif args.command == 'build':
        build(args.build_root, args.target, args.release_tag, args.jobs)
    else:
        validate(args.build_root, args.target)
    print(f'{args.target}: build inputs {args.command} passed')


if __name__ == '__main__':
    main()
