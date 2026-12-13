#!/usr/bin/env python3
"""Run one disposable x86 fresh or explicit official-baseline upgrade case.

Case directories contain private test credentials, backups and logs. Run as an
unprivileged container user; source images remain read-only and are copied by
qemu_runtime. Hardware flash and external proxy services are outside this test.
"""
import argparse
import hashlib
import html
import http.client
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import ssl
import subprocess
import sys
import time
from types import SimpleNamespace
import urllib.parse

import qemu_runtime as qemu
from apk_fixture import write_fixture

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from boltwrt_product import baseline, runtime_release, source_lock

GUEST = Path(__file__).with_name("guest")


class Case:
    def __init__(self, args):
        self.args = args
        self.results = {"status": "running", "candidate_release": args.release,
                        "baseline_release": args.baseline_release if args.upgrade_image else None,
                        "baseline_profile": args.fixture_profile if args.upgrade_image else None,
                        "boot_mode": "uefi" if args.efi_code else "bios", "service_intent": args.intent,
                        "steps": {}, "boot_ids": [],
                        "inputs": {"source_sha256": args.sha256, "upgrade_sha256": args.upgrade_sha256,
                                   "apk_sha256": qemu.digest(args.apk) if args.apk else None},
                        "tooling_sha256": {
                            "refresh_401.py": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                            "qemu_runtime.py": hashlib.sha256(Path(qemu.__file__).read_bytes()).hexdigest(),
                        }, "uploads": []}
        self.phase = "preflight"
        self.known = False
        self.launched = False
        self.password = secrets.token_urlsafe(24)
        self.fixture = "passwall-401.lua" if args.fixture_profile == "legacy-400" else "passwall-411.lua"
        self.candidate_manifest = self.manifest((args.upgrade_image or args.source).parent)
        self.candidate_packages = self.read_manifest(self.candidate_manifest)

    @staticmethod
    def read_manifest(path):
        assert path.is_file() and not path.is_symlink(), "manifest is missing or a symlink"
        packages = {}
        for line in path.read_text().splitlines():
            name, separator, version = line.partition(" - ")
            assert separator and name and version and name not in packages, "invalid manifest"
            packages[name] = version
        assert packages, "empty manifest"
        return packages

    @staticmethod
    def manifest(directory):
        manifests = list(directory.glob("boltwrt-*.manifest"))
        assert len(manifests) == 1, "keep exactly one built manifest beside the image"
        return manifests[0]

    def save(self):
        qemu.save(self.args.evidence / "result.json", self.results)

    def advanced(self):
        path = (self.args.advanced_module or Path(__file__).with_name("advanced_runtime.py")).resolve(strict=True)
        assert path.is_file(), "advanced runtime module is not a regular file"
        digest = qemu.digest(path)
        self.results["tooling_sha256"]["advanced_runtime"] = {"path": str(path), "sha256": digest,
            "origin": "external-acceptance-tool" if self.args.advanced_module else "source-checkout"}
        self.save()
        specification = importlib.util.spec_from_file_location("boltwrt_advanced_" + digest[:12], path)
        module = importlib.util.module_from_spec(specification)
        previous_path = sys.path[:]
        sys.modules[specification.name] = module
        sys.path.insert(0, str(path.parent))
        try:
            specification.loader.exec_module(module)
            module.run(self)
            assert qemu.digest(path) == digest, "advanced acceptance module changed during execution"
        finally:
            sys.path[:] = previous_path
            sys.modules.pop(specification.name, None)

    def step(self, label, command, *, payload=None, timeout=180):
        self.phase = label
        command = ("export BOLTWRT_TEST_RELEASE=" + shlex.quote(self.args.release) +
                   " BOLTWRT_TEST_KERNEL=" + shlex.quote(baseline()["kernel"]) +
                   " BOLTWRT_TEST_BASELINE_PROFILE=" + shlex.quote(self.args.fixture_profile) +
                   " BOLTWRT_TEST_PASSWALL_VERSION=" + shlex.quote(self.candidate_packages["luci-app-passwall2"]) + "\n" + command)
        result = self.ssh(command, payload=payload, timeout=timeout)
        (self.args.evidence / (label + ".log")).write_bytes(result.stdout + result.stderr)
        self.results["steps"][label] = {"returncode": result.returncode}
        self.save()
        if result.returncode:
            raise RuntimeError("guest step failed: " + label)
        print(label + ": passed", flush=True)
        return result.stdout

    def ssh(self, command, *, payload=None, timeout=30):
        return subprocess.run([
            "ssh", "-F", "/dev/null", "-i", str(self.args.case / "id_ed25519"),
            "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "LogLevel=ERROR",
            "-o", "StrictHostKeyChecking=" + ("yes" if self.known else "accept-new"),
            "-o", "UserKnownHostsFile=" + str(self.args.case / "known_hosts"),
            "-o", "ConnectTimeout=5", "-p", "2223", "root@127.0.0.1", command,
        ], input=payload, capture_output=True, timeout=timeout)

    def ready(self, release, previous=None):
        deadline = time.monotonic() + 900
        self._readiness_calls = getattr(self, '_readiness_calls', 0) + 1
        receipt = self.args.evidence / ('readiness-%02d.jsonl' % self._readiness_calls)
        attempts = 0
        # Dropbear starts before nginx and sysntpd. Waiting for SSH alone can
        # inspect an unfinished first boot before init's persistence sync.
        # sysntpd is S98; its service registration also exists when the retained
        # configuration intentionally disables NTP.
        command = """set -e
cat /proc/sys/kernel/random/boot_id
. /etc/openwrt_release
printf '%s\\n' "$DISTRIB_RELEASE"
ubus call system board >/dev/null
ubus call service list '{"name":"sysntpd"}' | jsonfilter -e '@.sysntpd' | grep -q .
if [ "$(uci -q get system.ntp.enabled)" != 0 ]; then pidof ntpd >/dev/null; fi
# S98 can register before S99 has even started. logd's ring is from this boot.
boot_log=$(logread) || exit 1
printf '%s\\n' "$boot_log" | grep -F 'procd: - init complete -' >/dev/null
lua - <<'LUA'
-- S99 service wrappers can still have delayed boot workers after SSH/S98.
-- Wait for their genuine completion before changing or checking services.
for path in require('nixio.fs').glob('/proc/[0-9]*/cmdline') do
    local f=io.open(path,'rb')
    if f then
        local command=f:read('*a');f:close()
        local argv={};for value in command:gmatch('[^%z]+') do argv[#argv+1]=value end
        for i,value in ipairs(argv) do
            if argv[i+1]=='boot' and
                (value:match('^/etc/rc%.d/S%d+passwall2$') or value:match('^/etc/rc%.d/S%d+passwall2_server$')
                 or value=='/etc/init.d/passwall2' or value=='/etc/init.d/passwall2_server') then os.exit(1) end
        end
    end
end
LUA
"""
        while time.monotonic() < deadline:
            attempts += 1
            item = {'attempt': attempts, 'elapsed_seconds': round(time.monotonic() - deadline + 900, 3)}
            try:
                result = self.ssh(command, timeout=12)
                lines = result.stdout.decode().splitlines()
                item.update(returncode=result.returncode, stdout=result.stdout.decode(errors='replace'),
                            stderr=result.stderr.decode(errors='replace'))
                with receipt.open('a') as stream:
                    stream.write(json.dumps(item) + '\n')
                if result.returncode == 0 and len(lines) == 2 and lines[1] == release and lines[0] != previous:
                    assert re.fullmatch(r"[0-9a-f-]{36}", lines[0])
                    self.known = True
                    self.results["boot_ids"].append(lines[0])
                    self.results.setdefault('private_readiness_evidence', {})[receipt.name] = {
                        'attempts': attempts, 'sha256': qemu.digest(receipt)}
                    self.save()
                    return lines[0]
            except (OSError, subprocess.TimeoutExpired) as error:
                item.update(error_type=type(error).__name__, error=str(error))
                with receipt.open('a') as stream:
                    stream.write(json.dumps(item) + '\n')
            time.sleep(2)
        self.results.setdefault('private_readiness_evidence', {})[receipt.name] = {
            'attempts': attempts, 'sha256': qemu.digest(receipt), 'status': 'failed_deadline'}
        self.save()
        raise TimeoutError("expected release and new boot did not become ready")

    def upload(self, local, remote):
        payload = Path(local).read_bytes()
        result = self.ssh("umask 077; cat > " + shlex.quote(remote), payload=payload, timeout=180)
        self.results["uploads"].append({"remote": remote, "bytes": len(payload),
                                        "sha256": hashlib.sha256(payload).hexdigest(),
                                        "returncode": result.returncode})
        self.save()
        if result.returncode:
            raise RuntimeError("fixture upload failed")

    def capture_runtime(self, label):
        # Guest /tmp is lost at reboot/QMP shutdown. These fixtures use private
        # test credentials; retain their configs, core logs and negative controls
        # beside the private case evidence, never in release artifacts.
        for name in ('capture-runtime.sh', 'capture-runtime.lua'):
            self.upload(GUEST / name, '/tmp/boltwrt-' + name)
        timed_out = None
        try:
            result = self.ssh('sh /tmp/boltwrt-capture-runtime.sh', timeout=60)
            output, errors, returncode = result.stdout, result.stderr, result.returncode
        except subprocess.TimeoutExpired as error:
            timed_out = error
            output, errors, returncode = error.stdout or b'', error.stderr or b'', None
        path = self.args.evidence / (label + "-native-runtime.tar.gz")
        path.write_bytes(output)
        stderr = self.args.evidence / (label + '-native-runtime.stderr')
        stderr.write_bytes(errors)
        self.results.setdefault("private_runtime_evidence", {})[path.name] = {
            "bytes": len(output), "sha256": hashlib.sha256(output).hexdigest(),
            'returncode': returncode, 'stderr': stderr.name,
            'stderr_sha256': hashlib.sha256(errors).hexdigest(),
        }
        if timed_out is not None:
            self.results['private_runtime_evidence'][path.name].update(
                error_type='TimeoutExpired', timeout_seconds=timed_out.timeout)
        self.save()
        if timed_out is not None:
            raise timed_out
        if returncode:
            raise RuntimeError("could not retain complete private native runtime evidence; raw streams preserved")

    def verify_packages(self, label, manifest=None):
        manifest = manifest or self.candidate_manifest
        expected = self.read_manifest(manifest)
        content = manifest.read_bytes()
        output = self.step(label, "apk --no-network --repositories-file /dev/null query --from installed --installed --format json --fields name,version '*'")
        packages = json.loads(output)
        actual = {package["name"]: package["version"] for package in packages}
        assert len(actual) == len(packages) and actual == expected, "running image package versions differ from its manifest"
        self.results["steps"][label].update(packages=len(actual), manifest_sha256=hashlib.sha256(content).hexdigest())
        self.save()

    def fixture_services(self, label, *, activate=False):
        if self.args.fixture_profile != "current-411":
            return
        action = "start" if self.args.intent == "enabled" else "stop"
        command = "set -eu\n"
        if activate:
            command += "if [ ! -r /tmp/boltwrt-fixture-dns.pid ] || ! kill -0 \"$(cat /tmp/boltwrt-fixture-dns.pid)\" 2>/dev/null; then sh /etc/rc.local; fi\n"
            command += "/etc/init.d/dnsmasq restart\n"
            command += f"/etc/init.d/haproxy {action}\n/etc/init.d/passwall2_server {action}\n/etc/init.d/passwall2 {action}\n"
        command += "for service in passwall2 passwall2_server; do\nif /etc/init.d/$service enabled; then state=enabled; else state=disabled; fi\n[ \"$state\" = " + shlex.quote(self.args.intent) + " ]\nprintf '%s=%s\\n' \"$service\" \"$state\"\ndone\n"
        if self.args.intent == "enabled":
            command += """success=0
for attempt in $(seq 1 180); do
    if body=$(curl --noproxy '' -sf --max-time 3 --socks5-hostname 127.0.0.1:19088 http://127.0.0.1:19443/ 2>/dev/null) && [ "$body" = boltwrt-upgrade-fixture ]; then success=1; break; fi
    sleep 2
done
[ "$success" = 1 ]
pidof xray
nft list table inet passwall2
"""
        else:
            command += "! pidof xray\n! pidof sing-box\n"
        command += """nslookup fixture.boltwrt.example.com 10.126.0.1 >/tmp/boltwrt-preserved-dns.log 2>&1
cat /tmp/boltwrt-preserved-dns.log
grep -A 5 'Name:[[:space:]]*fixture\\.boltwrt\\.example\\.com' /tmp/boltwrt-preserved-dns.log | grep -q '93\\.184\\.215\\.14'
"""
        self.step(label, command, timeout=900)

    def prepare_fixture(self, release):
        for name in ("prepare-312-fixture.sh", self.fixture):
            self.upload(GUEST / name, "/tmp/" + name)
        mode = "baseline" if self.args.upgrade_image else "candidate"
        self.step("prepare-common-original", shlex.join([
            "sh", "/tmp/prepare-312-fixture.sh", self.args.intent, release, mode]))
        self.step("prepare-passwall-original", "umask 077; BOLTWRT_TEST_PREPARE_RELEASE=" +
                  shlex.quote(release) + " lua /tmp/" + self.fixture + " prepare")
        if self.args.fixture_profile == "current-411":
            action = "enable" if self.args.intent == "enabled" else "disable"
            self.step("prepare-client-enable-intent", f"set -eu\n/etc/init.d/passwall2 {action}\n/etc/init.d/passwall2_server {action}\nprintf '%s\\n' \"$(uci -q get system.@system[0].hostname)\" > /proc/sys/kernel/hostname\n/etc/init.d/network reload", timeout=300)
            self.fixture_services("original-client-flow", activate=True)
        self.step("activate-fixture-certificate", "/etc/init.d/nginx reload")

    def exercise_candidate(self):
        # Preserve the stopped configuration, after releasing local ownership.
        # The success fixtures below intentionally exercise their own lifecycle.
        if self.args.fixture_profile == "current-411":
            self.step("suspend-preserved-services", """set -eu
/etc/init.d/passwall2 stop
/etc/init.d/passwall2_server stop
peer_pid=$(cat /tmp/boltwrt-fixture-dns.pid)
kill "$peer_pid"
for attempt in $(seq 1 10); do
    ! kill -0 "$peer_pid" 2>/dev/null && break
    sleep 1
done
! kill -0 "$peer_pid" 2>/dev/null
rm -f /tmp/boltwrt-fixture-dns.pid
mkdir /tmp/boltwrt-preserved-services
cp -p /etc/config/passwall2 /etc/config/passwall2_server /tmp/boltwrt-preserved-services/
uci set passwall2.@global[0].enabled=0
uci set passwall2_server.@global[0].enable=0
uci commit passwall2
uci commit passwall2_server
""")
        self.upload(GUEST / self.fixture, "/tmp/" + self.fixture)
        self.step("generate-core-configs", "umask 077; lua /tmp/" + self.fixture + " generate")
        self.upload(GUEST / "proxy-401.sh", "/tmp/proxy-401.sh")
        self.step("local-proxy-and-tls", "sh /tmp/proxy-401.sh", timeout=600)
        self.upload(GUEST / "client-init-401.sh", "/tmp/client-init-401.sh")
        manual = " --manual-start" if self.args.fixture_profile == "current-411" and self.args.intent == "disabled" else ""
        self.step("client-init-nft-dns-reload", "sh /tmp/client-init-401.sh" + manual, timeout=600)
        if self.args.apk:
            self.upload(self.args.apk, "/tmp/boltwrt-translation.apk")
            tampered = self.args.case / "tampered-signed-metadata.apk"
            proof = write_fixture(self.args.apk, tampered)
            qemu.save(self.args.evidence / "apk-tamper-fixture.json", proof)
            self.upload(tampered, "/tmp/boltwrt-translation-tampered.apk")
            self.upload(GUEST / "apk-trust-401.sh", "/tmp/apk-trust-401.sh")
            self.step("native-apk-trust", "sh /tmp/apk-trust-401.sh /tmp/boltwrt-translation.apk /tmp/boltwrt-translation-tampered.apk", timeout=300)
        if self.args.fixture_profile == "current-411":
            self.step("restore-preserved-services", """set -eu
cp -p /tmp/boltwrt-preserved-services/passwall2 /tmp/boltwrt-preserved-services/passwall2_server /etc/config/
rm -r /tmp/boltwrt-preserved-services
""")
            self.fixture_services("resumed-preserved-services", activate=True)

    def http(self, method, path, data=None, cookie=None):
        connection = http.client.HTTPSConnection("127.0.0.1", 8444, context=self.context, timeout=90)
        headers = {}
        if cookie:
            headers["Cookie"] = cookie
        if data is not None:
            data = urllib.parse.urlencode(data)
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        try:
            connection.request(method, path, data, headers)
            response = connection.getresponse()
            body = response.read()
            return response.status, {key.lower(): value for key,value in response.getheaders()}, body
        finally:
            connection.close()

    def web(self, label, *, upgraded, candidate=True):
        self.phase = label
        certificate_path = self.step(label + "-cert-path", "uci -q get nginx._lan.ssl_certificate").decode().strip()
        assert certificate_path.startswith(("/etc/", "/root/boltwrt-upgrade-fixture/"))
        result = self.ssh("cat " + shlex.quote(certificate_path))
        assert result.returncode == 0
        certificate = result.stdout.decode()
        der = ssl.PEM_cert_to_DER_cert(certificate)
        fingerprint = hashlib.sha256(der).hexdigest()
        expected = self.results.get("served_certificate_sha256")
        if expected:
            assert fingerprint == expected, "preserved certificate file changed"
        self.context = ssl.create_default_context(cadata=certificate)
        self.context.check_hostname = False  # Exact SSH-authenticated certificate; forwarded IP differs.
        deadline = time.monotonic() + 180
        while True:
            try:
                status, _, _ = self.http("GET", "/cgi-bin/luci/")
                if status in (200, 403):
                    break
            except (OSError, ssl.SSLError, http.client.HTTPException):
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError("LuCI HTTPS not ready")
            time.sleep(2)
        # The network handshake must serve the exact certificate, not merely a
        # different leaf signed by a trusted CA.
        import socket
        with socket.create_connection(("127.0.0.1", 8444), timeout=20) as raw:
            with self.context.wrap_socket(raw, server_hostname="127.0.0.1") as tls:
                assert hashlib.sha256(tls.getpeercert(binary_form=True)).hexdigest() == fingerprint
        status, headers, _ = self.http("POST", "/cgi-bin/luci/", {
            "luci_username": "root", "luci_password": self.password,
        })
        assert status in (302, 303) and "set-cookie" in headers, "actual root-password login failed"
        cookie = headers["set-cookie"].split(";", 1)[0]
        self.cookie = cookie
        base = "/cgi-bin/luci/admin/services/passwall2/"
        pages = ["/cgi-bin/luci/admin/status/overview", base + "settings", base + "app_update"]
        if not candidate:
            pages = pages[:1]
        if upgraded:
            pages += [base + "node_config/bw401_hysteria", base + "node_config/bw401_ss", base + "node_config/bw401_xray_tls", base + "server_config/bw401_vless", base + "acl_config/bw401_acl_global"]
        bodies = {}
        for number, page in enumerate(pages):
            code, _, body = self.http("GET", page, cookie=cookie)
            text = body.decode(errors="replace")
            assert code == 200 and 'name="luci_password"' not in text
            assert not any(error in text for error in ("Internal Server Error", "Unhandled exception", "Runtime error"))
            (self.args.evidence / f"{label}-page-{number}.html").write_bytes(body)
            bodies[page] = text
        assets = re.findall(r'(?:src|href)=["\']([^"\']*/luci-static/argon/[^"\']*)', bodies[pages[0]])
        assert assets, "Argon asset links absent"
        for asset in list(dict.fromkeys(assets))[:5]:
            code, _, body = self.http("GET", html.unescape(asset), cookie=cookie)
            assert code == 200 and body
        if candidate:
            app = bodies[base + "app_update"]
            token = re.search(r"var tokenStr = '([^']+)'", app)
            assert token and token[1] and "<%" not in token[1]
            update = base + "update_xray"
            code, _, _ = self.http("GET", update + "?task=progress&id=fixture", cookie=cookie)
            assert code in (400, 403, 405), "component mutation accepted GET"
            code, _, _ = self.http("POST", update, {"task": "progress", "id": "fixture"}, cookie=cookie)
            assert code in (400, 403), "component mutation accepted missing token"
            code, _, _ = self.http("POST", update, {"task": "progress", "id": "fixture", "token": "invalid"}, cookie=cookie)
            assert code in (400, 403), "component mutation accepted invalid token"
            code, _, body = self.http("POST", update, {"task": "progress", "id": "fixture", "token": token[1]}, cookie=cookie)
            assert code == 200 and isinstance(json.loads(body), dict), "valid component POST rejected"
        self.results["served_certificate_sha256"] = fingerprint
        self.results["steps"][label] = {"pages": len(pages), "argon_assets": min(5, len(set(assets))),
                                        "root_password_login": True, "tls_certificate_match": True,
                                        "component_post_security_checked": candidate}
        self.save()
        print(label + ": passed", flush=True)

    def verify_upgrade(self, label):
        self.verify_packages(label + "-packages")
        for name in ("verify-upgrade-fixture.sh", self.fixture):
            self.upload(GUEST / name, "/tmp/" + name)
        self.step(label + "-settings", f"sh /tmp/verify-upgrade-fixture.sh {self.args.intent} {self.args.release}")
        self.step(label + "-passwall", "lua /tmp/" + self.fixture + " verify")
        if self.args.fixture_profile == "legacy-400":
            self.step(label + "-acl-policy", "lua /tmp/passwall-401.lua acl")
        else:
            self.fixture_services(label + "-preserved-client-flow")
        if self.args.release == "4.0.1":
            self.step(label + "-migration-backup", """set -eu
    sysupgrade -l > /tmp/boltwrt-401-backup-list
    for name in passwall2 passwall2_server; do
        path=/etc/boltwrt/migrations/4.0.1/$name
        grep -Fx "$path" /tmp/boltwrt-401-backup-list >/dev/null
        [ "$(ls -ldn "$path" | awk '{print $1, $3, $4}')" = '-rw------- 0 0' ]
    done
    for path in /etc/boltwrt /etc/boltwrt/migrations /etc/boltwrt/migrations/4.0.1; do
        [ "$(ls -ldn "$path" | awk '{print $1, $3, $4}')" = 'drwx------ 0 0' ]
    done
    echo 'Private migration originals are included in ordinary sysupgrade backups.'
    """)
        else:
            self.step(label + "-no-migration-backup", """set -eu
for name in passwall2 passwall2_server; do
    [ ! -e /etc/boltwrt/migrations/4.0.1/$name ]
done
echo 'No persistent migration credential copies remain.'
""")
        state = self.step(label + "-identity-files", self.identity_command).decode()
        assert state == self.identity, "retained password/SSH identity changed"
        self.web(label + "-web", upgraded=True)

    def reboot_candidate(self):
        # Extended checks may themselves reboot the guest. Read its current
        # boot immediately before this reboot rather than reuse an older ID.
        previous = self.step("before-real-reboot-boot-id", "cat /proc/sys/kernel/random/boot_id").decode().strip()
        assert re.fullmatch(r"[0-9a-f-]{36}", previous), "invalid current boot ID"
        self.phase = "real-reboot"
        trigger = self.ssh("nohup /sbin/reboot >/dev/console 2>&1 </dev/null &")
        assert trigger.returncode in (0, 255)
        self.results["steps"]["real-reboot"] = {"trigger_returncode": trigger.returncode,
            "previous_boot_id": previous, "console_log": "serial.log"}
        self.save()
        return self.ready(self.args.release, previous=previous)

    def run(self):
        args = self.args
        os.umask(0o077)
        if args.upgrade_image:
            assert qemu.digest(args.upgrade_image) == args.upgrade_sha256
        if args.rollback_image:
            assert args.upgrade_image and qemu.digest(args.rollback_image) == args.rollback_sha256
        launch = SimpleNamespace(case=args.case, evidence=args.evidence, source=args.source,
                                 sha256=args.sha256, format="vmdk", fwtool=None, arch="x86_64",
                                 kernel=None, efi_code=args.efi_code, efi_vars=args.efi_vars,
                                 memory=args.memory, ssh_port=2223, http_port=8081,
                                 https_port=8444, restrict_network=True)
        self.phase = "launch"
        qemu.launch(launch)
        self.launched = True
        self.save()
        qemu.save(args.case / "credentials.json", {"username": "root", "password": self.password})
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(args.case / "id_ed25519")], check=True)
        public = (args.case / "id_ed25519.pub").read_text().strip()
        command = "umask 077; mkdir -p /etc/dropbear; printf '%s\\n' " + shlex.quote(public) + " >> /etc/dropbear/authorized_keys"
        self.phase = "bootstrap"
        result = qemu.execute_serial(SimpleNamespace(case=args.case, command=command, command_file=None,
            password_file=args.source_password_file, timeout=600, public_input=True,
            label="refresh-401-public-key-bootstrap"), bytearray())
        qemu.save(args.evidence / "bootstrap.json", result)
        assert result["returncode"] == 0
        source_release = args.baseline_release if args.upgrade_image else args.release
        boot = self.ready(source_release)
        self.step("set-test-password", "passwd root >/dev/null 2>&1", payload=(self.password + "\n") .encode() * 2)
        self.identity_command = "set -e; grep '^root:' /etc/shadow | sha256sum; sha256sum /etc/dropbear/authorized_keys; for path in /etc/dropbear/*_host_key; do [ ! -f \"$path\" ] || sha256sum \"$path\"; done"
        if args.upgrade_image:
            self.verify_packages("original-package-manifest", args.source_manifest)
            self.prepare_fixture(source_release)
            self.identity = self.step("original-identity-files", self.identity_command).decode()
            self.original_packages = self.step("original-package-inventory", "apk list --installed | LC_ALL=C sort")
            self.web("before-upgrade-web", upgraded=False, candidate=False)
            if args.fixture_profile == "current-411":
                code, _, body = self.http("GET", "/cgi-bin/luci/admin/services/passwall2/create_backup", cookie=self.cookie)
                assert code == 200 and body[:2] == b"\x1f\x8b", "original LuCI/BusyBox backup export failed"
                old_backup = args.case / "original-passwall2-backup.tar.gz"
                old_backup.write_bytes(body)
                self.results["original_passwall2_backup"] = {"bytes": len(body), "sha256": qemu.digest(old_backup),
                    "source_release": source_release, "passwall2_version": self.read_manifest(args.source_manifest)["luci-app-passwall2"],
                    "method": "official LuCI create_backup endpoint / native BusyBox tar"}
                self.save()
            self.step("backup-final-original", "sysupgrade -b /tmp/boltwrt-original-backup.tar.gz")
            backup = self.ssh("cat /tmp/boltwrt-original-backup.tar.gz", timeout=180)
            assert backup.returncode == 0
            original_backup = args.case / "original-backup.tar.gz"
            original_backup.write_bytes(backup.stdout)
            self.results["original_sysupgrade_backup"] = {"bytes": len(backup.stdout), "sha256": qemu.digest(original_backup)}
            self.save()
            self.upload(args.upgrade_image, "/tmp/boltwrt-401.img.gz")
            actual = self.step("uploaded-image-hash", "sha256sum /tmp/boltwrt-401.img.gz").decode().split()[0]
            assert actual == args.upgrade_sha256
            self.step("normal-sysupgrade-test", "sysupgrade -T /tmp/boltwrt-401.img.gz", timeout=180)
            self.phase = "normal-sysupgrade"
            trigger = self.ssh("nohup /sbin/sysupgrade /tmp/boltwrt-401.img.gz >/dev/console 2>&1 </dev/null &", timeout=30)
            assert trigger.returncode in (0, 255)
            self.results["steps"]["normal-sysupgrade"] = {"trigger_returncode": trigger.returncode,
                "command": "/sbin/sysupgrade /tmp/boltwrt-401.img.gz", "console_log": "serial.log"}
            self.save()
            boot = self.ready(args.release, previous=boot)
            self.verify_upgrade("after-upgrade")
            self.exercise_candidate()
            if args.advanced_runtime:
                self.advanced()
            self.capture_runtime("before-reboot")
        else:
            self.verify_packages("fresh-packages")
            self.upload(GUEST / "verify-fresh.sh", "/tmp/verify-fresh.sh")
            self.step("fresh-local", f"sh /tmp/verify-fresh.sh x86/64 {args.release}")
            self.web("fresh-web", upgraded=False)
            # Establish image defaults first, then use native current-schema
            # configuration for real traffic before and after the next boot.
            self.results["fresh_default_certificate_sha256"] = self.results.pop("served_certificate_sha256")
            self.prepare_fixture(args.release)
            self.web("fresh-functional-web", upgraded=True)
            self.exercise_candidate()
            if args.advanced_runtime:
                self.advanced()
            self.capture_runtime("before-reboot")
        boot = self.reboot_candidate()
        if args.upgrade_image:
            self.verify_upgrade("after-reboot")
        else:
            self.verify_packages("rebooted-fresh-packages")
            for name in ("verify-upgrade-fixture.sh", self.fixture):
                self.upload(GUEST / name, "/tmp/" + name)
            self.step("rebooted-fresh-local", f"set -e\nsh /tmp/verify-upgrade-fixture.sh {args.intent} {args.release} fresh-reboot\nlua /tmp/{self.fixture} verify")
            self.fixture_services("rebooted-fresh-preserved-client-flow")
            self.web("rebooted-fresh-web", upgraded=True)
        if args.rollback_image:
            self.upload(args.rollback_image, "/tmp/boltwrt-original.img.gz")
            self.upload(args.case / "original-backup.tar.gz", "/tmp/boltwrt-original-backup.tar.gz")
            digest = self.step("rollback-image-hash", "sha256sum /tmp/boltwrt-original.img.gz").decode().split()[0]
            assert digest == args.rollback_sha256
            self.step("normal-rollback-image-test", "sysupgrade -T /tmp/boltwrt-original.img.gz")
            self.phase = "normal-firmware-rollback"
            trigger = self.ssh("nohup /sbin/sysupgrade -f /tmp/boltwrt-original-backup.tar.gz /tmp/boltwrt-original.img.gz >/dev/console 2>&1 </dev/null &")
            assert trigger.returncode in (0,255)
            self.results["steps"]["normal-firmware-rollback"] = {"trigger_returncode": trigger.returncode,
                "command": "/sbin/sysupgrade -f /tmp/boltwrt-original-backup.tar.gz /tmp/boltwrt-original.img.gz",
                "console_log": "serial.log"}
            self.save()
            self.ready(args.baseline_release, previous=boot)
            self.step("rollback-rom-version", "sh -c '. /rom/etc/openwrt_release; test \"$DISTRIB_RELEASE\" = " + shlex.quote(args.baseline_release) + "'")
            for name in ("verify-upgrade-fixture.sh", self.fixture):
                self.upload(GUEST / name, "/tmp/" + name)
            self.step("rollback-settings", f"sh /tmp/verify-upgrade-fixture.sh {args.intent} {args.baseline_release}")
            self.step("rollback-passwall", "lua /tmp/" + self.fixture + " verify-rollback")
            self.fixture_services("rollback-preserved-client-flow")
            self.verify_packages("rollback-package-manifest", args.source_manifest)
            assert self.step("rollback-identity-files", self.identity_command).decode() == self.identity
            assert self.step("rollback-package-inventory", "apk list --installed | LC_ALL=C sort") == self.original_packages
            self.web("rollback-web", upgraded=False, candidate=False)
            self.results["normal_rollback_with_original_backup"] = True
        self.results["status"] = "passed"
        self.results["scope"] = "disposable x86 full-system QEMU; no hardware flash or external proxy peer"
        self.save()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("case", "evidence", "source"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--release", type=runtime_release, default=source_lock()["version"],
                        help="expected candidate release, independent of --baseline-release")
    parser.add_argument("--baseline-release", choices=("4.0.0", "4.1.1"), default="4.1.1")
    parser.add_argument("--fixture-profile", choices=("legacy-400", "current-411"),
                        help="must correspond to the actual baseline, never inferred from candidate version")
    parser.add_argument("--source-manifest", type=Path,
                        help="official baseline manifest; mandatory for an upgrade case")
    parser.add_argument("--advanced-runtime", action="store_true",
                        help="run the extended isolated functional checks before reboot")
    parser.add_argument("--advanced-module", type=Path,
                        help="explicit external acceptance module; its path/SHA256 are recorded separately")
    parser.add_argument("--keep-running-on-success", action="store_true",
                        help="leave a successful candidate guest running for additional isolated checks")
    parser.add_argument("--upgrade-image", type=Path)
    parser.add_argument("--upgrade-sha256")
    parser.add_argument("--intent", choices=("enabled", "disabled"), default="enabled")
    parser.add_argument("--source-password-file", type=Path)
    parser.add_argument("--efi-code", type=Path)
    parser.add_argument("--efi-vars", type=Path)
    parser.add_argument("--memory", type=int, default=1280)
    parser.add_argument("--apk", type=Path,
                        help="individually signed luci-i18n-passwall2-zh-cn APK from the delivery bundle")
    parser.add_argument("--rollback-image", type=Path,
                        help="optional original baseline image, matching --baseline-release and its backup")
    parser.add_argument("--rollback-sha256")
    args = parser.parse_args()
    args.advanced_runtime = args.advanced_runtime or args.advanced_module is not None
    if bool(args.upgrade_image) != bool(args.upgrade_sha256):
        parser.error("upgrade image and SHA256 must be provided together")
    expected_profile = "legacy-400" if args.baseline_release == "4.0.0" else "current-411"
    if args.fixture_profile and args.fixture_profile != expected_profile:
        parser.error("fixture profile does not match the declared baseline")
    args.fixture_profile = expected_profile if args.upgrade_image else "current-411"
    if args.upgrade_image and not args.source_manifest:
        parser.error("an upgrade requires the original baseline manifest")
    if bool(args.efi_code) != bool(args.efi_vars):
        parser.error("UEFI requires both CODE and VARS files")
    if bool(args.rollback_image) != bool(args.rollback_sha256) or (args.rollback_image and not args.upgrade_image):
        parser.error("rollback requires an upgrade case and the old image SHA256")
    if args.keep_running_on_success and args.rollback_image:
        parser.error("keep-running must leave the candidate, so it cannot be combined with rollback")
    case = Case(args)
    try:
        case.run()
        return 0
    except Exception as error:
        if args.evidence.is_dir():
            case.results.update(status="failed", phase=case.phase, error_type=type(error).__name__, error=str(error))
            if case.launched and case.known:
                try:
                    case.capture_runtime("failure")
                except (OSError, RuntimeError, subprocess.TimeoutExpired) as capture_error:
                    case.results['runtime_capture_error'] = {
                        'error_type': type(capture_error).__name__, 'error': str(capture_error)}
            case.save()
        print(json.dumps({"status": "failed", "phase": case.phase, "error_type": type(error).__name__}), flush=True)
        return 1
    finally:
        if case.launched and (args.case / "qmp.sock").exists():
            leave_running = args.keep_running_on_success and case.results.get("status") == "passed"
            if case.known:
                try:
                    synced = case.ssh("sync", timeout=20)
                    case.results["cleanup_sync_returncode"] = synced.returncode
                    case.save()
                except (OSError, subprocess.TimeoutExpired):
                    pass
            if leave_running:
                case.results["vm_left_running"] = True
                case.save()
            else:
                try:
                    qemu.quit_vm(SimpleNamespace(case=args.case))
                except (OSError, RuntimeError):
                    pass


if __name__ == "__main__":
    raise SystemExit(main())
