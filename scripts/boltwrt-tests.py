#!/usr/bin/env python3
"""Run mandatory source or built-native checks; skipped tests cannot pass CI."""
import argparse
import os
from pathlib import Path
import shutil
import sys
import unittest


def cases(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from cases(test)
        else:
            yield test


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--native-images', action='store_true')
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    if args.native_images:
        ptgen = os.environ.get('BOLTWRT_PTGEN') or str(root / 'staging_dir/host/bin/ptgen')
        if not Path(ptgen).is_file() or not os.access(ptgen, os.X_OK) or not shutil.which('qemu-img'):
            parser.error('native image checks require the built ptgen and qemu-img')
        os.environ['BOLTWRT_PTGEN'] = ptgen
    suite = unittest.defaultTestLoader.discover(str(root / 'scripts/tests'), pattern='test_*.py')
    selected = [test for test in cases(suite)
                if (test.__class__.__name__ == 'DiskChecks') == args.native_images]
    if not selected:
        parser.error('no mandatory tests selected')
    result = unittest.TextTestRunner(verbosity=2).run(unittest.TestSuite(selected))
    if result.skipped:
        print('Mandatory test group contained skipped tests', file=sys.stderr)
    return 0 if result.wasSuccessful() and not result.skipped else 1


if __name__ == '__main__':
    raise SystemExit(main())
