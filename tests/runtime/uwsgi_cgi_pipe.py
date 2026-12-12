#!/usr/bin/env python3
"""Compile actual prepared uWSGI functions and exercise real Linux pipe failures."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def function(path, name):
    source = path.read_text()
    matches = list(re.finditer(r'(?m)^(?:static )?int ' + re.escape(name) + r'\(', source))
    if len(matches) != 1:
        raise ValueError('expected one actual source function: ' + name)
    start = matches[0].start()
    end = source.index('\n}\n', start) + 3
    return source[start:end]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root', required=True, type=Path,
                        help='actual uWSGI source with official and product patches already applied')
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--cc', default='cc')
    args = parser.parse_args()
    if sys.platform != 'linux':
        parser.error('this mandatory native group requires Linux; it cannot pass as a skip')
    root = args.source_root.resolve(strict=True)
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    sources = {'io': root / 'core/io.c', 'wait': root / 'core/writer.c',
               'cgi': root / 'plugins/cgi/cgi_plugin.c'}
    actual = [function(sources['io'], 'uwsgi_is_again'),
              function(sources['wait'], 'uwsgi_simple_wait_write_hook'),
              function(sources['io'], 'uwsgi_write_true_nb'),
              function(sources['cgi'], 'uwsgi_cgi_post_pipe_closed')]
    template = Path(__file__).with_name('guest') / 'uwsgi-cgi-pipe.c'
    marker = '/* BOLTWRT_ACTUAL_FUNCTIONS */'
    body = template.read_text()
    if body.count(marker) != 1:
        raise ValueError('native harness must have exactly one source insertion point')
    generated = output / 'actual-uwsgi-pipe.c'
    generated.write_text(body.replace(marker, '\n\n'.join(actual)))
    binary = output / 'actual-uwsgi-pipe'
    commands = [[args.cc, '-std=c99', '-O2', '-Wall', '-Wextra', '-Werror',
                 str(generated), '-o', str(binary)], [str(binary)]]
    result = {'scope': 'actual_source_functions_and_real_Linux_pipes_not_full_CGI_or_firmware',
              'sources_sha256': {str(path): digest(path) for path in sources.values()},
              'template_sha256': digest(template), 'generated_sha256': digest(generated),
              'functions': ['uwsgi_is_again', 'uwsgi_simple_wait_write_hook',
                            'uwsgi_write_true_nb', 'uwsgi_cgi_post_pipe_closed'],
              'commands': [], 'status': 'failed'}
    for index, command in enumerate(commands):
        executed = subprocess.run(command, text=True, capture_output=True, timeout=60 if index == 0 else 15)
        (output / f'command-{index}.stdout').write_text(executed.stdout)
        (output / f'command-{index}.stderr').write_text(executed.stderr)
        result['commands'].append({'argv': command, 'returncode': executed.returncode})
        (output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
        if executed.returncode:
            raise SystemExit(executed.returncode)
    checks = [json.loads(line) for line in executed.stdout.splitlines()]
    if len(checks) != 6 or any(item.get('status') != 'passed' for item in checks):
        raise ValueError('incomplete actual pipe checks')
    result.update(status='passed', cases=checks, binary_sha256=digest(binary))
    (output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
