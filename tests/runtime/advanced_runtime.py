#!/usr/bin/env python3
"""Real backup HTTP transactions and SmartDNS probes in a disposable QEMU guest.

Called by refresh_401.Case before its real reboot. Private evidence and original
credentials never belong in delivery archives. Browser tests can run in a second
container sharing only the QEMU container's network namespace and this private
evidence directory. No source-only check is counted as a firmware result.
"""
import base64
import gzip
import hashlib
import http.client
import io
import json
import math
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import tarfile
import time
import urllib.parse

HERE = Path(__file__).resolve().parent
BASE = "/cgi-bin/luci/admin/services/passwall2/"
NAMES = ("etc/config/passwall2", "etc/config/passwall2_server", "usr/share/passwall2/domains_excluded")
CHUNK = 65536


def digest(data):
    return hashlib.sha256(data).hexdigest()


def backup_error(result, *messages):
    assert result.get("status") == "error", "invalid backup request was accepted"
    assert result.get("message") in messages, "unexpected backup rejection: " + repr(result)
    return result["message"]


def archive(entries):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as tf:
        for name, value, kind in entries:
            entry = tarfile.TarInfo(name)
            entry.mode = 0o600
            if kind:
                entry.type, entry.linkname = kind
                tf.addfile(entry)
            else:
                entry.size = len(value)
                tf.addfile(entry, io.BytesIO(value))
    return gzip.compress(out.getvalue(), mtime=0)


def contents(data):
    result = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        for member in tf.getmembers():
            name = member.name.removeprefix("./")
            if member.isdir():
                assert name.rstrip("/") in ("etc", "etc/config", "usr", "usr/share", "usr/share/passwall2")
                continue
            assert name in NAMES and name not in result and member.isfile(), "unexpected backup member"
            assert member.size <= 20 * 1024 * 1024
            result[name] = tf.extractfile(member).read()
    assert set(result) == set(NAMES), "export did not include all three configuration files"
    return result


class Advanced:
    def __init__(self, case):
        self.case = case
        self.output = case.args.evidence / "advanced"
        self.output.mkdir(mode=0o700)
        self.remote = "/root/bwa-" + secrets.token_hex(4)
        self.report = {"status": "running", "scope": "disposable full-system guest, authenticated HTTPS, local peers",
                       "tools_sha256": {name: digest((HERE / name).read_bytes()) for name in
                                        ("advanced_runtime.py", "browser_runtime.cjs", "guest/advanced-state.lua", "guest/advanced-peer.lua")},
                       "checks": {}, "http": [], "fixtures": {}}
        self.counter = 0
        self.upload_ids = set()
        self.original_saved = False

    def save(self):
        (self.output / "result.json").write_text(json.dumps(self.report, sort_keys=True, indent=2) + "\n")

    def command(self, label, command, timeout=180, payload=None):
        self.case.phase = "advanced-" + label
        result = self.case.ssh("set -eu\numask 077\n" + command, timeout=timeout, payload=payload)
        (self.output / (label + ".log")).write_bytes(result.stdout + result.stderr)
        assert result.returncode == 0, "advanced guest check failed: " + label
        return result.stdout

    def check(self, name, **details):
        self.report["checks"][name] = {"status": "passed", **details}
        self.save()
        print("advanced: " + name + " passed", flush=True)

    def request(self, label, method, route, session=None, fields=None, raw=None):
        headers = {}
        if session:
            headers["Cookie"] = session[0]
        body = raw
        if fields is not None:
            body = urllib.parse.urlencode(fields).encode()
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        connection = http.client.HTTPSConnection("127.0.0.1", 8444, context=self.case.context, timeout=180)
        try:
            connection.request(method, route, body, headers)
            response = connection.getresponse()
            status, response_headers, content = response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()
        self.counter += 1
        stem = f"http-{self.counter:03}-{label}"
        (self.output / (stem + ".body")).write_bytes(content)
        # Bodies/cookies/tokens remain in the private evidence tree only.
        self.report["http"].append({"label": label, "method": method, "route": route, "status": status,
                                   "request_bytes": len(body or b""), "response_bytes": len(content),
                                   "response_sha256": digest(content), "body": stem + ".body"})
        self.save()
        return status, {k.lower(): v for k, v in response_headers.items()}, content

    def login(self, label):
        status, headers, _ = self.request(label, "POST", "/cgi-bin/luci/", fields={
            "luci_username": "root", "luci_password": self.case.password})
        assert status in (302, 303) and "set-cookie" in headers
        cookie = headers["set-cookie"].split(";", 1)[0]
        code, _, body = self.request(label + "-token", "GET", BASE + "app_update", session=(cookie, ""))
        token = re.search(rb"var tokenStr = '([^']+)'", body)
        assert code == 200 and token and b"<%" not in token[1]
        return cookie, token[1].decode()

    def snapshot(self, label, root=None):
        return json.loads(self.command(label, "lua /tmp/advanced-state.lua snapshot" +
                                       (" " + shlex.quote(root) if root else "")))

    def state(self, label):
        return self.command(label, "/etc/init.d/passwall2 status").decode().strip()

    def backup_live_state(self, label):
        semantic = self.snapshot(label + "-semantic")
        output = self.command(label + "-files-sha256", "sha256sum " + " ".join("/" + name for name in NAMES))
        hashes = {}
        for line in output.decode().splitlines():
            value, name = line.split(None, 1)
            assert re.fullmatch("[0-9a-f]{64}", value) and name.startswith("/")
            hashes[name[1:]] = value
        assert set(hashes) == set(NAMES), "incomplete backup source hashes"
        return {"semantic": semantic, "files_sha256": hashes, "service_status": self.state(label + "-service")}

    def settled(self, label, stopped=False):
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            result = self.case.ssh("/etc/init.d/passwall2 status", timeout=15)
            text = result.stdout.decode().strip()
            match = re.fullmatch(r"requested=(\d+) completed=(\d+) result=(\d+) mode=(\w+) config_sha256=([0-9a-f]*)", text)
            if (match and match[1] == match[2] and match[3] == "0"
                    and (match[4] == "stop" if stopped else match[4] in ("start", "restart"))):
                (self.output / (label + ".log")).write_bytes(result.stdout + result.stderr)
                return text
            time.sleep(1)
        raise TimeoutError("service request did not settle: " + label)

    def flow(self, label, stopped=False):
        command = "lua /tmp/advanced-state.lua dns 53\n"
        if stopped:
            command += "if busybox pgrep -f '^/tmp/etc/passwall2/bin/' >/dev/null; then exit 1; fi\n"
        else:
            command += "[ \"$(curl -fsS --max-time 12 --socks5-hostname 127.0.0.1:19088 http://127.0.0.1:19811/)\" = BOLTWRT_ADVANCED_LOCAL_PEER ]\n"
        command += "nft -a list ruleset\ncat /var/lock/passwall2.request\ncat /var/lock/passwall2.result\n"
        self.command(label, command, timeout=60)

    def chunk(self, label, data, index, session, upload_id="", count=None, size=None):
        fields = {"token": session[1], "upload_id": upload_id, "chunk_index": index,
                  "total_chunks": count if count is not None else math.ceil(len(data) / CHUNK),
                  "total_size": size if size is not None else len(data),
                  "chunk": base64.b64encode(data[index * CHUNK:(index + 1) * CHUNK]).decode()}
        status, _, body = self.request(label, "POST", BASE + "restore_backup", session=session, fields=fields)
        assert status == 200, "authenticated restore HTTP request rejected"
        value = json.loads(body)
        if value.get("upload_id"):
            assert re.fullmatch("[a-f0-9]{32}", value["upload_id"])
            self.upload_ids.add(value["upload_id"])
        return value

    def restore(self, label, data, session, accepted=True, running=None):
        self.report["fixtures"][label] = {"bytes": len(data), "sha256": digest(data)}
        (self.output / (label + ".tar.gz")).write_bytes(data)
        upload_id = ""
        for index in range(math.ceil(len(data) / CHUNK)):
            result = self.chunk(label + f"-{index}", data, index, session, upload_id)
            if result.get("status") == "error":
                assert not accepted, result.get("message", "restore failed")
                return result
            assert result.get("status") == "success" and result.get("upload_id")
            assert not upload_id or result["upload_id"] == upload_id
            upload_id = result["upload_id"]
            final = index + 1 == math.ceil(len(data) / CHUNK)
            assert result.get("complete") is final
            if not final:
                assert result.get("next_chunk") == index + 1
        assert accepted, "invalid archive was accepted"
        if running is not None:
            assert result.get("resume_client") is running, "restore did not retain local client intent"
        return result

    def export(self, label, session):
        status, headers, data = self.request(label, "POST", BASE + "create_backup", session=session,
                                            fields={"token": session[1]})
        assert status == 200 and headers.get("x-backup-filename", "").endswith(".tar.gz")
        contents(data)
        (self.output / (label + ".tar.gz")).write_bytes(data)
        self.report["fixtures"][label] = {"bytes": len(data), "sha256": digest(data), "source": "candidate BusyBox tar via LuCI HTTPS"}
        return data

    def setup(self):
        for name in ("advanced-state.lua", "advanced-peer.lua"):
            self.case.upload(HERE / "guest" / name, "/tmp/" + name)
        self.command("preflight-save", "[ \"$(id -u)\" = 0 ] && [ -d /rom ]\nmkdir -m 700 " + self.remote + "\n" +
                     "for p in etc/config/passwall2 etc/config/passwall2_server etc/config/dhcp etc/config/smartdns usr/share/passwall2/domains_excluded etc/smartdns/custom.conf; do\n" +
                     "mkdir -p " + self.remote + "/original/\"${p%/*}\"; cp -p /\"$p\" " + self.remote + "/original/\"$p\"; done\n" +
                     "if [ -f /var/lock/passwall2.request ]; then sed -n '2p' /var/lock/passwall2.request > " + self.remote + "/intent; else printf 'stop\\n' > " + self.remote + "/intent; fi\n" +
                     "if [ \"$(uci -q get passwall2_server.@global[0].enable)\" = 1 ]; then touch " + self.remote + "/server-was-enabled; fi\n" +
                     "if pidof smartdns >/dev/null; then touch " + self.remote + "/smartdns-was-running; fi\n" +
                     "apk --no-network --repositories-file /dev/null query --from installed --installed --format json --fields name,version '*'\n" +
                     "sha256sum /www/luci-static/resources/view/smartdns/smartdns.js /usr/lib/lua/luci/passwall2/backup.lua\n")
        self.original_saved = True
        saved = self.case.ssh("tar -czf - -C " + self.remote + "/original .", timeout=90)
        assert saved.returncode == 0
        (self.output / "original-private-configs.tar.gz").write_bytes(saved.stdout)
        self.command("prepare-local-peers", "/etc/init.d/passwall2 stop\n/etc/init.d/passwall2_server stop\n" +
                     "lua /tmp/advanced-state.lua configure\n" +
                     "dnsmasq -k -C /dev/null --no-resolv --no-hosts --bind-interfaces --listen-address=127.0.0.1 --port=20153 --user=root --group=root --log-queries --log-facility=- --address=/bwa.boltwrt.example.com/198.18.0.44 > " + self.remote + "/upstream-dns.log 2>&1 & echo $! > " + self.remote + "/dns.pid\n" +
                     "lua /tmp/advanced-peer.lua " + self.remote + "/http-requests.log > " + self.remote + "/http.log 2>&1 & echo $! > " + self.remote + "/http.pid\n" +
                     "cat > " + self.remote + "/socks.json <<'JSON'\n" + json.dumps({"log": {"loglevel": "debug"}, "inbounds": [{"listen": "127.0.0.1", "port": 19810, "protocol": "socks", "settings": {"auth": "noauth", "udp": True}}], "outbounds": [{"protocol": "freedom"}]}) + "\nJSON\n" +
                     "xray run -config " + self.remote + "/socks.json > " + self.remote + "/socks.log 2>&1 & echo $! > " + self.remote + "/socks.pid\n" +
                     "sleep 2\nuci set dhcp.@dnsmasq[0].server='127.0.0.1#20153'\n" +
                     "uci set dhcp.@dnsmasq[0].noresolv='1'\nuci set dhcp.@dnsmasq[0].dns_redirect='1'\n" +
                     "uci commit dhcp\n/etc/init.d/dnsmasq restart\n/etc/init.d/passwall2 start\n", timeout=240)
        self.settled("initial-running")
        self.flow("initial-flow")

    def backup(self):
        session, other = self.login("session-a"), self.login("session-b")
        assert session != other, "independent root logins did not create independent sessions"
        stable = self.snapshot("backup-initial-snapshot")
        for method, route, sess, fields in (
            ("GET", "create_backup", session, None), ("GET", "restore_backup", session, None),
            ("POST", "restore_backup", None, {"token": "invalid"}),
            ("POST", "restore_backup", session, {}),
            ("POST", "restore_backup", session, {"token": "invalid"}),
        ):
            status, _, _ = self.request("security-" + str(self.counter), method, BASE + route, sess, fields)
            assert status in (400, 403, 405), "backup accepted an unauthenticated/unsafe request"
        status, _, _ = self.request("body-limit", "POST", BASE + "restore_backup", session, raw=b"x=" + b"a" * 100001)
        assert status == 413, "backup request-body limit was not enforced"
        self.check("backup-http-auth-post-csrf-body-limit")
        data = self.export("candidate-single-export", session)
        assert len(data) < CHUNK
        normal = [(name, value, None) for name, value in contents(data).items()]
        sentinels = self.command("archive-outside-before", "printf 'BWA-GUARD\\n' > /tmp/bwa-guard\nsha256sum /tmp/bwa-guard /etc/shadow /etc/config/network")
        invalid = {
            "invalid-gzip": b"invalid gzip\n",
            "truncated-gzip": data[:-8],
            "traversal": archive(normal + [("../bwa-guard", b"bad", None)]),
            "absolute": archive(normal + [("/tmp/bwa-guard", b"bad", None)]),
            "unknown": archive(normal + [("etc/shadow", b"bad", None)]),
            "duplicate": archive(normal + [normal[0]]),
            "symlink": archive([(NAMES[0], b"", (tarfile.SYMTYPE, "/etc/shadow"))]),
            "hardlink": archive([(NAMES[0], b"", (tarfile.LNKTYPE, "/etc/shadow"))]),
            "invalid-uci": archive([(NAMES[0], b"config global 'unterminated\n", None)]),
            "contents-limit": archive([(NAMES[0], b"A" * (21 * 1024 * 1024), None)]),
            "expanded-limit": archive([(NAMES[0], b"A" * (25 * 1024 * 1024), None)]),
        }
        invalid_messages = {
            "invalid-gzip": ("Invalid or oversized compressed backup",),
            "truncated-gzip": ("Invalid or oversized compressed backup",),
            "traversal": ("Unsupported backup entry",),
            "absolute": ("Unsafe backup path",),
            "unknown": ("Unsupported backup entry",),
            "duplicate": ("Duplicate backup entry",),
            "symlink": ("Unsupported backup entry",),
            "hardlink": ("Unsupported backup entry",),
            "invalid-uci": ("Invalid UCI configuration in backup",),
            "contents-limit": ("Backup contents are too large",),
            # The shell's 512/1024-byte ulimit blocks determine which of these
            # two real guards rejects the 25 MiB expansion first.
            "expanded-limit": ("Invalid or oversized compressed backup", "Expanded backup is too large"),
        }
        invalid_errors = {}
        state = self.state("before-invalid-archives")
        for label, bad in invalid.items():
            result = self.restore(label, bad, session, accepted=False)
            invalid_errors[label] = backup_error(result, *invalid_messages[label])
            assert self.snapshot(label + "-unchanged") == stable
            assert self.state(label + "-request-unchanged") == state
        assert self.command("archive-outside-after", "sha256sum /tmp/bwa-guard /etc/shadow /etc/config/network") == sentinels
        self.flow("after-invalid-flow")
        self.check("backup-invalid-archive-matrix", cases=list(invalid), errors=invalid_errors)
        # Retain the original request: its invalid count precedes the size guard.
        rejected = self.chunk("upload-size-limit", data, 0, session, count=161, size=10 * 1024 * 1024 + 1)
        backup_error(rejected, "Invalid chunk count")
        rejected = self.chunk("upload-total-size-limit", data, 0, session, count=160, size=10 * 1024 * 1024 + 1)
        backup_error(rejected, "Invalid backup size")
        rejected = self.chunk("upload-inconsistent-size", data, 0, session, count=2)
        backup_error(rejected, "Inconsistent upload size")
        rejected = self.chunk("upload-invalid-id", data, 0, session, "invalid")
        backup_error(rejected, "Invalid upload ID")
        # A single-chunk archive's index 1 is out of range. The valid nonzero
        # first-index case below uses the actual three-chunk BusyBox export.
        rejected = self.chunk("upload-does-not-start-at-zero", data, 1, session)
        backup_error(rejected, "Inconsistent upload size")
        self.command("mutate-single", "uci set passwall2.bwa_socks.remarks='changed synthetic configuration'\nuci set passwall2_server.@global[0].bwa_marker='changed-server'\nuci commit passwall2\nuci commit passwall2_server\nprintf 'changed.invalid\\n' > /usr/share/passwall2/domains_excluded")
        self.restore("candidate-single-restore", data, session, running=True)
        self.settled("single-restore-settled")
        assert self.snapshot("single-restore-semantic") == stable
        self.flow("single-restore-flow")
        self.check("backup-single-running-semantic-credentials-and-domains")
        foreign = contents(data)
        keys = ("dnsmasq_servers", "dnsmasq_dns_redirect", "dnsmasq_noresolv", "dnsmasq_resolvfile",
                "dnsmasq_runtime_resolvfile", "dnsmasq_restart_pending")
        # Insert into the actual first global section, preserving the rest of
        # the exported configuration and its synthetic test credentials.
        source = foreign[NAMES[0]].decode()
        for key in keys:
            source = re.sub(r"(?m)^\s*(?:option|list)\s+" + re.escape(key) + r"\s[^\n]*\n", "", source)
        marker = re.search(r"(?m)^config global(?:\s[^\n]*)?\n", source)
        assert marker, "export has no global configuration section"
        injected = "".join("\toption " + key + " 'BWA-FOREIGN-OWNERSHIP'\n" for key in keys)
        foreign[NAMES[0]] = (source[:marker.end()] + injected + source[marker.end():]).encode()
        self.restore("foreign-dns-ownership", archive([(name, value, None) for name, value in foreign.items()]), session, running=True)
        self.settled("foreign-ownership-settled")
        assert self.snapshot("foreign-ownership-semantic") == stable
        self.command("foreign-ownership-not-adopted", "if uci export passwall2 | grep -F 'BWA-FOREIGN-OWNERSHIP'; then exit 1; fi")
        self.flow("foreign-ownership-restored-flow")
        self.check("backup-uploaded-six-dns-runtime-fields-not-adopted")
        # A real BusyBox export with incompressible valid domain labels crosses
        # two 64 KiB boundaries, without relying on a synthetic tar success fixture.
        domains = b"".join((secrets.token_hex(24) + ".bwa.invalid\n").encode() for _ in range(6000))
        self.command("set-multipart-domains", "cat > /usr/share/passwall2/domains_excluded", payload=domains)
        multi = self.export("candidate-multipart-export", session)
        assert 2 * CHUNK < len(multi) < 3 * CHUNK, "BusyBox export must contain exactly three chunks"
        exported = self.backup_live_state("multipart-expected")
        expected = exported["semantic"]
        self.multipart_expected = expected
        assert contents(multi)[NAMES[2]] == domains
        # Only synthetic remarks/marker/domains change. Native UCI commits do
        # not queue a service reload or alter the live peer's credentials.
        marker = "bwa-pending-" + secrets.token_hex(8)
        self.command("mutate-multipart-live", "uci set passwall2.bwa_socks.remarks=" + shlex.quote(marker + " client") +
                     "\nuci set passwall2_server.@global[0].bwa_marker=" + shlex.quote(marker + " server") +
                     "\nuci commit passwall2\nuci commit passwall2_server\nprintf '%s\\n' " + shlex.quote(marker + ".invalid") +
                     " > /usr/share/passwall2/domains_excluded")
        before = self.backup_live_state("multipart-pending-before-upload")
        for name, semantic_name in zip(NAMES, ("passwall2", "passwall2_server", "domains_excluded")):
            assert before["semantic"][semantic_name] != expected[semantic_name], "live backup source did not differ: " + name
            assert before["files_sha256"][name] != exported["files_sha256"][name]
        assert before["service_status"] == exported["service_status"], "native fixture commits queued a service action"
        self.flow("multipart-pending-before-upload-flow")

        def unchanged(label):
            self.flow(label + "-flow")
            assert self.backup_live_state(label) == before, "upload changed live configuration or service before its final chunk"

        rejected = self.chunk("multipart-new-upload-not-zero", multi, 1, session)
        backup_error(rejected, "Upload must start with the first chunk")
        first = self.chunk("multipart-first", multi, 0, session)
        assert first["status"] == "success" and first["complete"] is False and first["next_chunk"] == 1
        upload_id = first["upload_id"]
        unchanged("multipart-after-chunk-0")
        unchanged_chunks = [0]
        backup_error(self.chunk("multipart-duplicate", multi, 0, session, upload_id), "Unexpected upload chunk")
        backup_error(self.chunk("multipart-other-session", multi, 1, other, upload_id), "Upload belongs to another session")
        backup_error(self.chunk("multipart-wrong-metadata", multi, 1, session, upload_id, count=4), "Inconsistent upload size")
        # Same ID, real count/size, and the valid final chunk's bytes: this must
        # reach the transaction's next-index guard rather than size validation.
        backup_error(self.chunk("multipart-wrong-order", multi, 2, session, upload_id), "Unexpected upload chunk")
        unchanged("multipart-after-rejected-chunks")
        count = math.ceil(len(multi) / CHUNK)
        for index in range(1, count):
            result = self.chunk("multipart-next-" + str(index), multi, index, session, upload_id)
            final = index + 1 == count
            assert result["status"] == "success" and result["upload_id"] == upload_id and result["complete"] is final
            if not final:
                assert result["next_chunk"] == index + 1
                unchanged("multipart-after-chunk-" + str(index))
                unchanged_chunks.append(index)
        assert result.get("resume_client") is True
        self.settled("multipart-settled")
        restored = self.backup_live_state("multipart-restored")
        assert restored["semantic"] == expected
        self.flow("multipart-restored-flow")
        self.check("backup-real-64k-multipart-session-order-final-only", chunks=count, bytes=len(multi),
                   exported_files_sha256=exported["files_sha256"], pending_files_sha256=before["files_sha256"],
                   restored_files_sha256=restored["files_sha256"], pending_service_status=before["service_status"],
                   unchanged_after_chunks=unchanged_chunks)
        # A bind-mounted destination is still a regular file at preflight, but
        # Linux rejects rename with EBUSY after the client file was replaced.
        self.command("bind-server-for-rename-failure", "mount -o bind /etc/config/passwall2_server /etc/config/passwall2_server")
        try:
            result = self.restore("real-rename-failure", data, session, accepted=False)
            assert result["status"] == "error"
        finally:
            self.command("unbind-server", "umount /etc/config/passwall2_server")
        self.settled("rename-failure-resumed")
        assert self.snapshot("rename-failure-original-retained") == expected
        self.flow("rename-failure-resumed-flow")
        self.check("backup-real-filesystem-replacement-failure-rollback")
        self.command("explicit-user-stop", "/etc/init.d/passwall2 stop")
        self.settled("explicit-stop-settled", stopped=True)
        self.restore("stopped-client-restore", data, session, running=False)
        self.settled("stopped-restore-settled", stopped=True)
        self.command("stopped-restore-observation", "sleep 3\n[ \"$(sed -n '2p' /var/lock/passwall2.request)\" = stop ]\nif busybox pgrep -f '^/tmp/etc/passwall2/bin/' >/dev/null; then exit 1; fi")
        assert self.snapshot("stopped-restore-semantic") == stable
        self.flow("stopped-restore-direct-dns", stopped=True)
        self.check("backup-preserved-explicit-runtime-stop")
        old = self.case.args.case / "original-passwall2-backup.tar.gz"
        if old.is_file():
            old_bytes = old.read_bytes()
            old_entries = contents(old_bytes)
            self.command("old-backup-expected-directories", "mkdir -p " + self.remote + "/expected/etc/config " + self.remote + "/expected/usr/share/passwall2")
            for name, value in old_entries.items():
                self.command("old-backup-expected-" + Path(name).name, "cat > " + self.remote + "/expected/" + name, payload=value)
            old_expected = self.snapshot("old-backup-expected", self.remote + "/expected")
            self.restore("official-baseline-busybox-restore", old_bytes, session, running=False)
            self.settled("old-backup-restore-settled", stopped=True)
            assert self.snapshot("old-backup-restored-semantic") == old_expected
            self.check("backup-official-baseline-busybox-via-candidate-luci", bytes=len(old_bytes), sha256=digest(old_bytes))
        else:
            self.report["checks"]["backup-official-baseline-busybox-via-candidate-luci"] = {"status": "not_run", "reason": "fresh case has no original baseline backup"}
        # Two unfinished uploads are allowed. Expiry uses each transaction's
        # own metadata; cleanup touches only this test's validated random IDs.
        first = self.chunk("allocation-first", multi, 0, session)
        second = self.chunk("allocation-second", multi, 0, session)
        assert first["status"] == second["status"] == "success"
        assert self.chunk("allocation-limit", multi, 0, session)["status"] == "error"
        for identifier in (first["upload_id"], second["upload_id"]):
            self.command("expire-" + identifier, "lua /tmp/advanced-state.lua expire " + identifier)
        third = self.chunk("allocation-after-expiry", multi, 0, session)
        assert third["status"] == "success"
        self.command("expired-reclaimed", "[ ! -e /tmp/passwall2-backups/" + first["upload_id"] + " ]\n[ ! -e /tmp/passwall2-backups/" + second["upload_id"] + " ]")
        self.check("backup-unfinished-upload-limit-and-expiry")

    def smartdns(self):
        self.command("prepare-smartdns", "/etc/init.d/passwall2 stop\nlua /tmp/advanced-state.lua configure\n" +
                     "uci set smartdns.@smartdns[0].enabled='1'\nuci set smartdns.@smartdns[0].port='6053'\n" +
                     "uci set smartdns.@smartdns[0].auto_set_dnsmasq='1'\nuci set smartdns.@smartdns[0].speed_check_mode='none'\n" +
                     "uci set smartdns.@smartdns[0].dualstack_ip_selection='0'\nuci commit smartdns\n" +
                     "printf '\\naddress /bwa.boltwrt.example.com/198.18.0.44\\n' >> /etc/smartdns/custom.conf\n" +
                     "/etc/init.d/smartdns restart\nsleep 2\npidof smartdns\nuci -q get dhcp.@dnsmasq[0].server\nlua /tmp/advanced-state.lua dns 6053\nlua /tmp/advanced-state.lua dns 53\n" +
                     "sha256sum /www/luci-static/resources/view/smartdns/smartdns.js /usr/lib/lua/luci/passwall2/backup.lua\n" +
                     "find /usr/lib/lua/luci/i18n -maxdepth 1 -name 'smartdns.*.lmo' -exec sha256sum {} \\;\n", timeout=240)
        config = {"case": str(self.case.args.case), "evidence": str(self.case.args.evidence),
                  "certificate_sha256": self.case.results["served_certificate_sha256"],
                  "expected_dns_address": "198.18.0.44", "dns_name": "bwa.boltwrt.example.com", "remote": self.remote,
                  "backup_upload_fixture": str(self.output / "candidate-multipart-export.tar.gz")}
        served = self.command("installed-smartdns-js", "cat /www/luci-static/resources/view/smartdns/smartdns.js")
        assert b"Unable to query service status" in served and b"res[1] && res[1].servers" in served
        config["served_js_sha256"] = digest(served)
        self.command("installed-smartdns-error-translations", "grep -alF '无法查询服务状态' /usr/lib/lua/luci/i18n/smartdns.*.lmo\n" +
                     "grep -alF '無法查詢服務狀態' /usr/lib/lua/luci/i18n/smartdns.*.lmo")
        config_path = self.output / "browser-input.json"
        config_path.write_text(json.dumps(config, indent=2) + "\n")
        self.save()
        print("ADVANCED_BROWSER_READY " + str(config_path), flush=True)
        command = os.environ.get("BOLTWRT_BROWSER_COMMAND")
        if command:
            subprocess.run(shlex.split(command) + [str(config_path), str(self.output / "browser")], check=True, timeout=900)
        else:
            deadline = time.monotonic() + int(os.environ.get("BOLTWRT_ADVANCED_BROWSER_WAIT", "900"))
            while time.monotonic() < deadline:
                path = self.output / "browser" / "result.json"
                if path.exists():
                    result = json.loads(path.read_text())
                    if result.get("status") in ("passed", "failed"):
                        break
                time.sleep(1)
            else:
                raise TimeoutError("external Chromium runner did not finish; use browser_runtime.cjs with browser-input.json")
        path = self.output / "browser" / "result.json"
        result = json.loads(path.read_text())
        assert result.get("status") == "passed", "real SmartDNS browser acceptance failed"
        assert result.get("certificate_sha256") == config["certificate_sha256"]
        assert result.get("input_sha256") == digest(config_path.read_bytes())
        self.command("smartdns-final-real-dns", "pidof smartdns\nlua /tmp/advanced-state.lua dns 6053\nlua /tmp/advanced-state.lua dns 53")
        assert self.snapshot("browser-backup-restored-semantic") == self.multipart_expected
        download = Path(result["backup_download"]["path"])
        assert digest(download.read_bytes()) == result["backup_download"]["sha256"]
        contents(download.read_bytes())
        self.check("backup-real-browser-download-and-64k-upload-restored-uci")
        self.check("smartdns-real-browser-rpc-errors-delayed-dhcp-and-dns", browser_result_sha256=digest(path.read_bytes()))

    def reboot_restored_configuration(self):
        previous = self.command("backup-reboot-before-id", "cat /proc/sys/kernel/random/boot_id").decode().strip()
        self.command("backup-reboot-sync", "sync")
        trigger = self.case.ssh("nohup /sbin/reboot > /tmp/advanced-reboot.log 2>&1 </dev/null &", timeout=20)
        assert trigger.returncode in (0, 255)
        current = self.case.ready(self.case.args.release, previous=previous)
        assert current != previous
        # Preserve the natural boot's processes, queue and logs before any
        # fixture peer is relaunched or any explicit firmware service action.
        self.case.capture_runtime("backup-restored-natural-boot")
        capture_case = getattr(self.case, "parent", self.case)
        capture_name = "backup-restored-natural-boot-native-runtime.tar.gz"
        natural_capture = {"path": str(capture_case.args.evidence / capture_name),
                           **capture_case.results["private_runtime_evidence"][capture_name]}
        for name in ("advanced-state.lua", "advanced-peer.lua"):
            self.case.upload(HERE / "guest" / name, "/tmp/" + name)
        assert self.snapshot("restored-configuration-after-real-reboot") == self.multipart_expected
        natural_status = self.settled("backup-reboot-natural-service-settled")
        self.command("backup-reboot-natural-core", "busybox pgrep -af '^/tmp/etc/passwall2/bin/xray([[:space:]]|$)'\n" +
                     "cat /var/lock/passwall2.request\ncat /var/lock/passwall2.result\n")
        # Test peers are volatile processes. Start them again after proving the
        # restored UCI/credentials/domains survived boot; they are not firmware
        # services and must never be installed as persistent startup hooks.
        self.command("restart-volatile-local-peers", "dnsmasq -k -C /dev/null --no-resolv --no-hosts --bind-interfaces --listen-address=127.0.0.1 --port=20153 --user=root --group=root --log-queries --log-facility=- --address=/bwa.boltwrt.example.com/198.18.0.44 > " + self.remote + "/upstream-dns-reboot.log 2>&1 & echo $! > " + self.remote + "/dns.pid\n" +
                     "lua /tmp/advanced-peer.lua " + self.remote + "/http-requests.log > " + self.remote + "/http-reboot.log 2>&1 & echo $! > " + self.remote + "/http.pid\n" +
                     "xray run -config " + self.remote + "/socks.json > " + self.remote + "/socks-reboot.log 2>&1 & echo $! > " + self.remote + "/socks.pid\n" +
                     "sleep 2\n", timeout=240)
        assert self.state("backup-reboot-after-peer-start-service") == natural_status
        self.flow("restored-backup-after-real-reboot-flow")
        self.check("backup-restored-uci-credentials-domains-and-flow-after-real-reboot", boot_ids=[previous, current],
                   natural_service_status=natural_status, natural_runtime_capture=natural_capture,
                   explicit_client_service_action_before_flow=False)

    def cleanup(self):
        if not self.original_saved:
            return
        ids = " ".join("/tmp/passwall2-backups/" + value for value in sorted(self.upload_ids))
        self.command("restore-original-test-fixture", "/etc/init.d/passwall2 stop\n/etc/init.d/passwall2_server stop\n/etc/init.d/smartdns stop\n" +
                     "for f in " + self.remote + "/*.pid; do [ ! -f \"$f\" ] || kill \"$(cat \"$f\")\" 2>/dev/null || true; done\n" +
                     "for p in etc/config/passwall2 etc/config/passwall2_server etc/config/dhcp etc/config/smartdns usr/share/passwall2/domains_excluded etc/smartdns/custom.conf; do cp -p " + self.remote + "/original/\"$p\" /\"$p\"; done\n" +
                     ("rm -rf -- " + ids + "\n" if ids else "") +
                     "/etc/init.d/dnsmasq restart\n" +
                     "if [ -f " + self.remote + "/smartdns-was-running ]; then /etc/init.d/smartdns start; fi\n" +
                     "if [ -f " + self.remote + "/server-was-enabled ]; then /etc/init.d/passwall2_server start; else /etc/init.d/passwall2_server stop; fi\n" +
                     "if [ \"$(cat " + self.remote + "/intent)\" != stop ]; then /etc/init.d/passwall2 start; fi\n" +
                     "sync\n", timeout=240)
        collected = self.case.ssh("tar -czf - -C " + self.remote + " .", timeout=90)
        assert collected.returncode == 0
        (self.output / "guest-private-evidence.tar.gz").write_bytes(collected.stdout)


def run(case):
    os.umask(0o077)
    suite = Advanced(case)
    try:
        suite.setup()
        suite.backup()
        suite.smartdns()
        suite.reboot_restored_configuration()
        suite.report["status"] = "passed"
    except Exception as error:
        suite.report.update(status="failed", phase=case.phase, error_type=type(error).__name__, error=str(error))
        raise
    finally:
        try:
            suite.cleanup()
        except Exception as error:
            suite.report.update(status="failed", cleanup_error_type=type(error).__name__, cleanup_error=str(error))
            suite.save()
            raise
        finally:
            suite.save()
            case.results["advanced_runtime"] = {"status": suite.report["status"],
                                                 "result_sha256": digest((suite.output / "result.json").read_bytes())}
            case.save()
