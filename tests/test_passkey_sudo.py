"""Tests for the passkey sudo root helper (harness/passkey_sudo.py, #2649).

The helper runs as a normal user here, with a state folder under ~/ and a fake runner. The test keys and the
WebAuthn data are made in the tests. The helper needs `cryptography`; the root helper uses the system Python
and python3-cryptography. When this Python has no `cryptography`, one test runs this module with /usr/bin/python3.
"""

import base64
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

from harness import passkey_sudo as ps

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa
    HAVE_CRYPTO = True
except ImportError:
    HAVE_CRYPTO = False

REPO = Path(__file__).resolve().parent.parent
SYSTEM_PYTHON = "/usr/bin/python3"
RP_ID = "rp.example.ts.net"
ORIGIN = "https://rp.example.ts.net:8100"


@unittest.skipIf(HAVE_CRYPTO, "this Python has cryptography: the tests run here")
class SystemPythonTest(unittest.TestCase):
    def test_under_system_python(self):
        if not os.path.exists(SYSTEM_PYTHON):
            self.skipTest("no /usr/bin/python3")
        check = subprocess.run([SYSTEM_PYTHON, "-c", "import cryptography"], capture_output=True)
        if check.returncode != 0:
            self.skipTest("the system Python has no cryptography (apt install python3-cryptography)")
        env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON") and k != "VIRTUAL_ENV"}
        result = subprocess.run([SYSTEM_PYTHON, "-m", "unittest", "tests.test_passkey_sudo"], cwd=REPO, env=env,
                                capture_output=True, text=True, timeout=300)
        self.assertEqual(result.returncode, 0, result.stderr[-4000:])
        self.assertIn("OK", result.stderr)


def b64u(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class Authenticator:
    """A software passkey for tests: makes registration entries and assertions."""

    def __init__(self, alg="ES256", rp_id=RP_ID, origin=ORIGIN):
        if alg == "ES256":
            self.key = ec.generate_private_key(ec.SECP256R1())
        elif alg == "RS256":
            self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        else:
            self.key = ed25519.Ed25519PrivateKey.generate()
        self.alg, self.rp_id, self.origin = alg, rp_id, origin
        self.cred_id = os.urandom(16)
        self.counter = 0
        self.spki = self.key.public_key().public_bytes(serialization.Encoding.DER,
                                                       serialization.PublicFormat.SubjectPublicKeyInfo)

    def auth_data(self, flags=ps.FLAG_UP | ps.FLAG_UV, counter=0, attested=False, rp_id=None):
        data = hashlib.sha256((rp_id or self.rp_id).encode()).digest() + bytes([flags | (ps.FLAG_AT if attested else 0)])
        data += struct.pack(">I", counter)
        if attested:
            data += bytes.fromhex("ea9b8d664d011d213ce4b6b48cb575d4") + struct.pack(">H", len(self.cred_id)) + self.cred_id
            data += b"\xa0"  # stands for the COSE key (not parsed)
        return data

    def registration(self, label="Pixel"):
        client = json.dumps({"type": "webauthn.create", "challenge": b64u(os.urandom(32)), "origin": self.origin}).encode()
        return {"id": b64u(self.cred_id), "spki": b64u(self.spki), "client_data_json": b64u(client),
                "authenticator_data": b64u(self.auth_data(attested=True)), "label": label, "created": "2026-12-29"}

    def sign(self, data):
        if self.alg == "ES256":
            return self.key.sign(data, ec.ECDSA(hashes.SHA256()))
        if self.alg == "RS256":
            return self.key.sign(data, padding.PKCS1v15(), hashes.SHA256())
        return self.key.sign(data)

    def assertion(self, challenge_b64, origin=None, type_="webauthn.get", flags=ps.FLAG_UP | ps.FLAG_UV,
                  counter=None, rp_id=None):
        client = json.dumps({"type": type_, "challenge": challenge_b64, "origin": origin or self.origin,
                             "crossOrigin": False}).encode()
        auth = self.auth_data(flags, self.counter if counter is None else counter, rp_id=rp_id)
        sig = self.sign(auth + hashlib.sha256(client).digest())
        return {"id": b64u(self.cred_id), "client_data_json": b64u(client), "authenticator_data": b64u(auth),
                "signature": b64u(sig)}


class FakeRunner:
    def __init__(self):
        self.calls = []

    def __call__(self, argv, executable, env, cwd, timeout):
        script = Path(env["PASSKEY_SUDO_SCRIPT"]).read_bytes() if "PASSKEY_SUDO_SCRIPT" in env else None
        self.calls.append({"argv": argv, "executable": executable, "env": env, "cwd": cwd, "script": script})
        return {"exit_code": 0, "timed_out": False, "output": b"done\n", "output_size": 5}


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


class HelperBase(unittest.TestCase):
    def setUp(self):
        scratch = Path.home() / ".cache" / "passkey-sudo-tests"
        scratch.mkdir(parents=True, exist_ok=True)
        self.tmp = Path(tempfile.mkdtemp(dir=scratch))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cfg = ps.Config(rp_id=RP_ID, origin=ORIGIN, agent_user="", host="hosta",
                             state_dir=self.tmp / "state", socket_path=self.tmp / "sock")
        self.runner, self.clock = FakeRunner(), Clock()
        self.helper = ps.Helper(self.cfg, runner=self.runner, clock=self.clock, background=False)
        self.auth = Authenticator()
        self.enroll(self.auth)
        self.script = self.tmp / "install.sh"
        self.script.write_text("#!/bin/bash\necho installing\n")

    def enroll(self, auth):
        added = ps.enroll(self.cfg, [auth.registration()], None, lambda _: "y", say=lambda *_: None)
        self.assertEqual(added, 1)

    def request(self, command="sudo systemctl restart foo"):
        reply = self.helper.handle({"op": "request", "num": 7, "command": command})
        self.assertTrue(reply["ok"], reply)
        return reply

    def approve(self, req, cred=None, **over):
        msg = {"op": "approve", "id": req["id"], "host": req["host"], "hash": req["hash"],
               "credential": cred or self.auth.assertion(req["challenge"])}
        msg.update(over)
        return self.helper.handle(msg)

    def assertRefused(self, reply, text):
        self.assertFalse(reply["ok"], reply)
        self.assertIn(text, reply["text"])
        self.assertEqual(self.runner.calls, [])


@unittest.skipUnless(HAVE_CRYPTO, "needs cryptography")
class HelperTest(HelperBase):
    # --- the good path

    def test_valid_assertion_runs_command(self):
        req = self.request()
        challenge = base64.urlsafe_b64decode(req["challenge"] + "==")
        self.assertEqual(challenge[16:].hex(), req["hash"])  # the passkey signs the command hash
        reply = self.approve(req)
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(self.runner.calls[0]["argv"], ["/bin/bash", "-c", "systemctl restart foo"])
        self.assertEqual(self.runner.calls[0]["env"]["PATH"], ps.SAFE_PATH)
        result = self.helper.handle({"op": "result", "id": req["id"]})
        self.assertEqual((result["state"], result["exit_code"], result["output_tail"]), ("done", 0, "done\n"))
        log = [json.loads(line)["event"] for line in (self.cfg.state_dir / "log.jsonl").read_text().splitlines()]
        self.assertEqual(log, ["enrolled", "request", "approved", "finished"])

    def test_rs256_and_eddsa_keys(self):
        for alg in ("RS256", "EdDSA"):
            auth = Authenticator(alg)
            self.enroll(auth)
            req = self.request()
            self.assertTrue(self.approve(req, auth.assertion(req["challenge"]))["ok"], alg)

    def test_script_copy_runs_not_the_changed_file(self):
        req = self.request(f"sudo bash {self.script} --yes")
        self.assertEqual(req["script"], "#!/bin/bash\necho installing\n")
        self.script.write_text("#!/bin/bash\nrm -rf /\n")  # the agent user changes it after the request
        self.assertTrue(self.approve(req)["ok"])
        call = self.runner.calls[0]
        self.assertEqual(call["argv"], ["/bin/bash", "-c", '. "$PASSKEY_SUDO_SCRIPT"', str(self.script), "--yes"])
        self.assertEqual(call["script"], b"#!/bin/bash\necho installing\n")
        self.assertEqual(call["cwd"], str(self.tmp))

    def test_shebang_script_without_bash_word(self):
        self.script.chmod(0o755)
        req = self.request(f"sudo {self.script} a")
        self.assertIsNotNone(req["script"])
        self.assertTrue(self.approve(req)["ok"])
        self.assertEqual(self.runner.calls[0]["argv"][-2:], [str(self.script), "a"])

    # --- refusals

    def test_wrong_challenge(self):
        req = self.request()
        other = self.request()
        self.assertRefused(self.approve(req, self.auth.assertion(other["challenge"])), "wrong challenge")

    def test_reused_challenge(self):
        req = self.request()
        cred = self.auth.assertion(req["challenge"])
        self.assertTrue(self.approve(req, cred)["ok"])
        self.runner.calls.clear()
        self.assertRefused(self.approve(req, cred), "already used")

    def test_failed_attempt_uses_the_challenge(self):
        req = self.request()
        self.approve(req, self.auth.assertion(req["challenge"], origin="https://evil.example"))
        self.assertRefused(self.approve(req), "already used")

    def test_expired_request(self):
        req = self.request()
        self.clock.now += ps.REQUEST_TTL + 1
        self.assertRefused(self.approve(req), "expired")

    def test_changed_command(self):
        req = self.request()
        other = ps.command_hash("hosta", "sudo rm -rf /", None)
        self.assertRefused(self.approve(req, hash=other), "command changed")

    def test_odd_hash_and_credential_values(self):
        for over in ({"hash": "é" * 64}, {"hash": None}, {"credential": "x"}, {"credential": {"id": 5}}):
            req = self.request()
            self.assertFalse(self.approve(req, **over)["ok"], over)
        self.assertEqual(self.runner.calls, [])

    def test_tampered_script_copy(self):
        req = self.request(f"sudo bash {self.script}")
        (self.cfg.state_dir / "scripts" / req["id"]).write_text("evil")
        self.assertRefused(self.approve(req), "script copy changed")

    def test_unenrolled_credential(self):
        req = self.request()
        stranger = Authenticator()
        self.assertRefused(self.approve(req, stranger.assertion(req["challenge"])), "not enrolled")

    def test_enrolled_id_with_other_key(self):
        req = self.request()
        fake = Authenticator()
        fake.cred_id = self.auth.cred_id
        self.assertRefused(self.approve(req, fake.assertion(req["challenge"])), "signature is not valid")

    def test_missing_uv_flag(self):
        req = self.request()
        self.assertRefused(self.approve(req, self.auth.assertion(req["challenge"], flags=ps.FLAG_UP)), "UV")

    def test_missing_up_flag(self):
        req = self.request()
        self.assertRefused(self.approve(req, self.auth.assertion(req["challenge"], flags=ps.FLAG_UV)), "UP")

    def test_wrong_origin(self):
        req = self.request()
        cred = self.auth.assertion(req["challenge"], origin="https://28palomas-rtx3090.tail3fa327.ts.net:9999")
        self.assertRefused(self.approve(req, cred), "wrong origin")

    def test_wrong_rp_id(self):
        req = self.request()
        self.assertRefused(self.approve(req, self.auth.assertion(req["challenge"], rp_id="evil.example")), "rpId")

    def test_wrong_type(self):
        req = self.request()
        self.assertRefused(self.approve(req, self.auth.assertion(req["challenge"], type_="webauthn.create")), "type")

    def test_other_host(self):
        req = self.request()
        self.assertRefused(self.approve(req, host="hostb"), "for host hosta")

    def test_sign_counter_must_increase(self):
        self.auth.counter = 5
        req = self.request()
        self.assertTrue(self.approve(req)["ok"])
        self.runner.calls.clear()
        req = self.request()
        self.assertRefused(self.approve(req), "sign counter")

    def test_bad_signature_bytes(self):
        req = self.request()
        cred = self.auth.assertion(req["challenge"])
        cred["signature"] = b64u(b"\x30\x06\x02\x01\x01\x02\x01\x01")
        self.assertRefused(self.approve(req, cred), "signature")

    # --- request checks

    def test_request_refusals(self):
        for command, text in [("systemctl restart foo", "part that starts with sudo"),
                              ("ssh -t h 'cd ~ && sudo sh x'", "part that starts with sudo"),
                              ("sudo bash relative.sh", "relative: name a working folder"),
                              ("sudo echo 'a", "quotes"),
                              ("sudo echo a\nb", "control character"),
                              (f"sudo bash {self.tmp}/missing.sh", "cannot read")]:
            reply = self.helper.handle({"op": "request", "num": 1, "command": command})
            self.assertFalse(reply["ok"], command)
            self.assertIn(text, reply["text"], command)

    def test_pending_limit(self):
        for _ in range(ps.PENDING_MAX):
            self.request()
        reply = self.helper.handle({"op": "request", "num": 1, "command": "sudo true"})
        self.assertIn("too many", reply["text"])

    def test_plain_command_with_operators_runs_in_bash(self):
        req = self.request("sudo apt-get update && sudo apt-get install -y foo")
        self.assertIsNone(req["script"])
        self.assertTrue(self.approve(req)["ok"])
        self.assertEqual(self.runner.calls[0]["argv"][:2], ["/bin/bash", "-c"])

    # --- enrollment

    def test_enroll_refuses_bad_registrations(self):
        said = []
        for change in ({"origin": "https://evil.example"}, {"type": "webauthn.get"}):
            auth = Authenticator()
            entry = auth.registration()
            client = json.loads(base64.urlsafe_b64decode(entry["client_data_json"] + "=="))
            client.update(change)
            entry["client_data_json"] = b64u(json.dumps(client).encode())
            self.assertEqual(ps.enroll(self.cfg, [entry], None, lambda _: "y", say=said.append), 0)
        auth = Authenticator(rp_id="evil.example")
        self.assertEqual(ps.enroll(self.cfg, [auth.registration()], None, lambda _: "y", say=said.append), 0)
        auth = Authenticator()
        entry = auth.registration()
        entry["id"] = b64u(os.urandom(16))
        self.assertEqual(ps.enroll(self.cfg, [entry], None, lambda _: "y", say=said.append), 0)
        self.assertEqual(len(ps.Helper(self.cfg, runner=None).credentials()), 1)

    def test_enroll_needs_yes_and_matches_fingerprint(self):
        auth = Authenticator()
        self.assertEqual(ps.enroll(self.cfg, [auth.registration()], None, lambda _: "", say=lambda *_: None), 0)
        self.assertEqual(ps.enroll(self.cfg, [auth.registration()], "0000-0000-0000-0000", lambda _: "y",
                                   say=lambda *_: None), 0)
        fp = ps.fingerprint(auth.spki)
        self.assertEqual(ps.enroll(self.cfg, [auth.registration()], fp, lambda _: "y", say=lambda *_: None), 1)
        self.assertTrue(ps.revoke(self.cfg, fp, say=lambda *_: None))
        req = self.request()
        self.assertRefused(self.approve(req, auth.assertion(req["challenge"])), "not enrolled")

    def test_enroll_yes_needs_a_fingerprint_and_skips_the_question(self):
        auth = Authenticator()
        with self.assertRaises(ps.Refused):
            ps.enroll(self.cfg, [auth.registration()], None, lambda _: "y", say=lambda *_: None, yes=True)
        asked = []
        fp = ps.fingerprint(auth.spki)
        self.assertEqual(ps.enroll(self.cfg, [auth.registration()], fp, asked.append, say=lambda *_: None, yes=True), 1)
        self.assertEqual(asked, [])

    def enroll_main(self, auth, fp, yes=False, interactive=False, answer=""):
        keys = self.tmp / "keys.json"
        keys.write_text(json.dumps([auth.registration()]))
        said = []
        with unittest.mock.patch("builtins.input", side_effect=EOFError if answer is None else lambda _: answer):
            code = ps.enroll_main(self.cfg, keys, fp, yes, say=said.append, interactive=interactive)
        return code, said

    def test_enroll_main_without_tty_enrolls_the_named_key(self):
        # A passkey approval runs install.sh --enroll FP with no TTY: input() gets EOF, so no y/N (#2696).
        auth = Authenticator()
        fp = ps.fingerprint(auth.spki)
        self.assertEqual(self.enroll_main(auth, fp, answer=None)[0], 0)
        self.assertIn(fp, [c["fingerprint"] for c in ps.Helper(self.cfg, runner=None).credentials()])
        # Again: the key is already enrolled, which is a success for an explicit fingerprint.
        self.assertEqual(self.enroll_main(auth, fp, answer=None)[0], 0)

    def test_enroll_main_keeps_the_question_on_a_tty(self):
        auth = Authenticator()
        fp = ps.fingerprint(auth.spki)
        self.assertEqual(self.enroll_main(auth, fp, interactive=True, answer="n")[0], 1)
        self.assertEqual(self.enroll_main(auth, None, interactive=False, answer="n")[0], 1)
        self.assertEqual(self.enroll_main(auth, fp, yes=True, interactive=True, answer="n")[0], 0)

    def test_enroll_main_yes_without_fingerprint_fails(self):
        code, said = self.enroll_main(Authenticator(), None, yes=True)
        self.assertEqual(code, 2)
        self.assertIn("--yes needs a fingerprint", said[0])

    def test_enroll_main_unknown_fingerprint_fails(self):
        self.assertEqual(self.enroll_main(Authenticator(), "0000-0000-0000-0000", yes=True)[0], 1)

    def test_install_scripts_enroll_with_yes_and_fail_when_not_enrolled(self):
        root = Path(__file__).resolve().parent.parent / "scripts" / "passkey-sudo"
        for name in ("install.sh", "install-macos.sh"):
            text = (root / name).read_text()
            self.assertIn('passkey-sudo enroll --yes --keys "$keys" "$fingerprint"', text, name)
            self.assertNotIn('enroll --keys "$keys" $fingerprint || true', text, name)
            self.assertIn('if [ -n "$fingerprint" ] && [ "$enrolled" != 1 ]; then exit 1; fi', text, name)

    def test_read_keys_refuses_symlink(self):
        target = self.tmp / "keys.json"
        target.write_text(json.dumps([self.auth.registration()]))
        link = self.tmp / "link.json"
        link.symlink_to(target)
        self.assertEqual(len(ps.read_keys(target)), 1)
        with self.assertRaises(OSError):
            ps.read_keys(link)


@unittest.skipUnless(HAVE_CRYPTO, "needs cryptography")
class RunnerTest(unittest.TestCase):
    def test_default_runner_output_and_timeout(self):
        out = ps.default_runner(["/bin/sh", "-c", "echo hi; exit 3"], None, {"PATH": ps.SAFE_PATH}, "/", 10)
        self.assertEqual((out["exit_code"], out["output"], out["timed_out"]), (3, b"hi\n", False))
        out = ps.default_runner(["/bin/sh", "-c", "sleep 30"], None, {"PATH": ps.SAFE_PATH}, "/", 0.5)
        self.assertTrue(out["timed_out"])

    def test_default_runner_keeps_head_and_tail(self):
        out = ps.default_runner(["/bin/sh", "-c", "head -c 200000 /dev/zero | tr '\\0' a"], None,
                                {"PATH": ps.SAFE_PATH}, "/", 10)
        self.assertEqual(out["output_size"], 200000)
        self.assertIn(b"bytes ...]", out["output"])
        self.assertLess(len(out["output"]), ps.OUTPUT_HEAD + ps.OUTPUT_TAIL + 100)

    def test_sourced_script_sees_original_path_and_args(self):
        scratch = Path.home() / ".cache" / "passkey-sudo-tests"
        scratch.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(dir=scratch))
        self.addCleanup(shutil.rmtree, tmp, True)
        copy = tmp / "copy"
        copy.write_text('echo "$0|$1|$2"\nexit 4\n')
        plan = {"script_path": "/orig/install.sh", "shell": "/bin/bash", "args": ["x", "y z"]}
        argv, exe, extra = ps.run_argv(plan, "", copy)
        out = ps.default_runner(argv, exe, {"PATH": ps.SAFE_PATH, **extra}, "/", 10)
        self.assertEqual((out["exit_code"], out["output"]), (4, b"/orig/install.sh|x|y z\n"))


class PureTest(unittest.TestCase):
    """Parts the dashboard uses (no cryptography needed)."""

    def test_fingerprint_and_b64u(self):
        self.assertRegex(ps.fingerprint(b"abc"), r"^[0-9a-f]{4}(-[0-9a-f]{4}){3}$")
        self.assertEqual(ps.unb64u(ps.b64u(b"\x00\xff\x10")), b"\x00\xff\x10")
        with self.assertRaises(ps.Refused):
            ps.unb64u("a+b/")

    def test_hash_binds_host_command_and_script(self):
        base = ps.command_hash("a", "sudo x", b"s")
        self.assertNotEqual(base, ps.command_hash("b", "sudo x", b"s"))
        self.assertNotEqual(base, ps.command_hash("a", "sudo y", b"s"))
        self.assertNotEqual(base, ps.command_hash("a", "sudo x", b"t"))


@unittest.skipUnless(HAVE_CRYPTO, "needs cryptography")
class BatchTest(unittest.TestCase):
    """One assertion approves the same command on several helpers (#2674)."""

    def setUp(self):
        scratch = Path.home() / ".cache" / "passkey-sudo-tests"
        scratch.mkdir(parents=True, exist_ok=True)
        self.tmp = Path(tempfile.mkdtemp(dir=scratch))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.auth = Authenticator()
        self.clock = Clock()
        self.helpers, self.runners = {}, {}
        for host in ("hosta", "hostb", "hostc"):
            cfg = ps.Config(rp_id=RP_ID, origin=ORIGIN, agent_user="", host=host,
                            state_dir=self.tmp / host, socket_path=self.tmp / f"{host}.sock")
            self.runners[host] = FakeRunner()
            self.helpers[host] = ps.Helper(cfg, runner=self.runners[host], clock=self.clock, background=False)
            self.assertEqual(ps.enroll(cfg, [self.auth.registration()], None, lambda _: "y", say=lambda *_: None), 1)

    def requests(self, hosts=("hosta", "hostb", "hostc"), command="sudo apt-get update", commands=None):
        out = []
        for host in hosts:
            reply = self.helpers[host].handle({"op": "request", "num": None,
                                               "command": (commands or {}).get(host, command)})
            self.assertTrue(reply["ok"], reply)
            out.append(reply)
        return out

    @staticmethod
    def batch(reqs):
        return [{k: r[k] for k in ("host", "id", "challenge", "hash")} for r in reqs]

    def approve(self, req, batch, cred, **over):
        msg = {"op": "approve", "id": req["id"], "host": req["host"], "hash": req["hash"], "credential": cred,
               "batch": batch}
        msg.update(over)
        return self.helpers[req["host"]].handle(msg)

    def ran(self):
        return {h: [c["argv"][-1] for c in r.calls] for h, r in self.runners.items() if r.calls}

    def test_one_assertion_runs_on_all_hosts(self):
        reqs = self.requests()
        batch = self.batch(reqs)
        cred = self.auth.assertion(b64u(ps.batch_challenge(batch)))
        for req in reqs:
            self.assertTrue(self.approve(req, batch, cred)["ok"], req["host"])
        self.assertEqual(self.ran(), {h: ["apt-get update"] for h in ("hosta", "hostb", "hostc")})
        info = self.helpers["hosta"].handle({"op": "info"})
        self.assertIn("batch", info["features"])
        self.assertEqual(info["version"], hashlib.sha256((REPO / "harness" / "passkey_sudo.py").read_bytes()).hexdigest())

    def test_counter_rule_holds_on_each_helper(self):
        self.auth.counter = 7  # an authenticator with a counter: each helper sees 7 once
        reqs = self.requests()
        batch = self.batch(reqs)
        cred = self.auth.assertion(b64u(ps.batch_challenge(batch)))
        for req in reqs:
            self.assertTrue(self.approve(req, batch, cred)["ok"], req["host"])
        reqs = self.requests()
        batch = self.batch(reqs)
        cred = self.auth.assertion(b64u(ps.batch_challenge(batch)))  # the same counter again: a clone
        for req in reqs:
            self.assertIn("sign counter", self.approve(req, batch, cred)["text"])
        self.auth.counter = 0  # Android passkeys send 0: always accepted when the stored counter is 0
        helper = self.helpers["hosta"]
        self.assertEqual(helper.credentials()[0]["sign_count"], 7)

    def test_android_counter_zero(self):
        for _ in range(2):
            reqs = self.requests()
            batch = self.batch(reqs)
            cred = self.auth.assertion(b64u(ps.batch_challenge(batch)), counter=0)
            for req in reqs:
                self.assertTrue(self.approve(req, batch, cred)["ok"])
        self.assertEqual(sum(len(r.calls) for r in self.runners.values()), 6)

    def test_list_without_the_host_is_refused(self):
        reqs = self.requests()
        batch = self.batch(reqs[:2])  # hostc is not in the signed list
        cred = self.auth.assertion(b64u(ps.batch_challenge(batch)))
        reply = self.approve(reqs[2], batch, cred)
        self.assertFalse(reply["ok"])
        self.assertIn("not in the batch", reply["text"])
        # nor with a list that adds hostc after the signature
        reqs = self.requests()
        signed = self.batch(reqs[:2])
        cred = self.auth.assertion(b64u(ps.batch_challenge(signed)))
        reply = self.approve(reqs[2], self.batch(reqs), cred)
        self.assertIn("wrong challenge", reply["text"])
        self.assertEqual(self.ran(), {})

    def test_changed_command_on_one_host_is_refused(self):
        reqs = self.requests()
        batch = self.batch(reqs)
        cred = self.auth.assertion(b64u(ps.batch_challenge(batch)))
        # hostb gets a request for another command; the page swaps it into hostb's entry after the signature
        evil = self.requests(("hostb",), command="sudo rm -rf /srv")[0]
        changed = [dict(e) for e in batch]
        changed[1] = {k: evil[k] for k in ("host", "id", "challenge", "hash")}
        reply = self.approve(evil, changed, cred)
        self.assertIn("wrong challenge", reply["text"])
        # the signed list with the evil id: the entry of the evil request is not in it
        reply = self.approve(self.requests(("hostb",), command="sudo rm -rf /srv")[0], batch, cred)
        self.assertIn("not in the batch", reply["text"])
        # a hash in the list that differs from the request's own hash
        fake = [dict(e) for e in batch]
        fake[1]["hash"] = ps.command_hash("hostb", "sudo rm -rf /srv", None)
        cred2 = self.auth.assertion(b64u(ps.batch_challenge(fake)))
        reply = self.approve(reqs[1], fake, cred2, hash=fake[1]["hash"])
        self.assertFalse(reply["ok"])
        self.assertEqual(self.ran(), {})

    def test_entry_of_another_host_is_refused(self):
        reqs = self.requests()
        batch = self.batch(reqs)
        batch[0]["host"] = "hostb"  # hosta's request named as hostb
        cred = self.auth.assertion(b64u(ps.batch_challenge(batch)))
        self.assertIn("batch entry", self.approve(reqs[0], batch, cred)["text"])

    def test_reused_assertion_is_refused(self):
        reqs = self.requests()
        batch = self.batch(reqs)
        cred = self.auth.assertion(b64u(ps.batch_challenge(batch)))
        self.assertTrue(self.approve(reqs[0], batch, cred)["ok"])
        self.assertIn("already used", self.approve(reqs[0], batch, cred)["text"])
        # the same assertion for a new request of hosta: its entry is not in the signed list
        again = self.requests(("hosta",))[0]
        self.assertIn("not in the batch", self.approve(again, batch, cred)["text"])
        self.assertEqual(self.ran(), {"hosta": ["apt-get update"]})

    def test_mixed_single_and_batch(self):
        single, multi_a, multi_b = self.requests(("hosta", "hosta", "hostb"))
        batch = self.batch([multi_a, multi_b])
        cred = self.auth.assertion(b64u(ps.batch_challenge(batch)))
        # the batch assertion does not approve the single request (without a batch, or with one)
        msg = {"op": "approve", "id": single["id"], "host": "hosta", "hash": single["hash"], "credential": cred}
        self.assertIn("wrong challenge", self.helpers["hosta"].handle(msg)["text"])
        # a single assertion does not approve a batch request
        single2 = self.requests(("hosta",))[0]
        self.assertIn("wrong challenge", self.approve(multi_a, batch, self.auth.assertion(multi_a["challenge"]))["text"])
        # the single flow still works, next to the batch flow
        msg = {"op": "approve", "id": single2["id"], "host": "hosta", "hash": single2["hash"],
               "credential": self.auth.assertion(single2["challenge"])}
        self.assertTrue(self.helpers["hosta"].handle(msg)["ok"])
        self.assertTrue(self.approve(multi_b, batch, cred)["ok"])
        # a batch of one entry is valid
        one = self.requests(("hostc",))[0]
        self.assertTrue(self.approve(one, self.batch([one]), self.auth.assertion(b64u(ps.batch_challenge(self.batch([one])))))["ok"])
        self.assertEqual(self.ran(), {h: ["apt-get update"] for h in ("hosta", "hostb", "hostc")})

    def test_bad_batches(self):
        req = self.requests(("hosta",))[0]
        good = self.batch([req])[0]
        for batch in ([], "x", [dict(good, host="-o x")], [dict(good, id="zz")], [dict(good, hash=None)],
                      [dict(good, challenge="a+b")], [good] * (ps.BATCH_MAX + 1), [good, good]):
            req = self.requests(("hosta",))[0]
            good = self.batch([req])[0]
            batch = [dict(e, id=req["id"], challenge=req["challenge"]) if e is not None and isinstance(e, dict)
                     and e.get("id") != "zz" else e for e in batch] if isinstance(batch, list) else batch
            reply = self.approve(req, batch, self.auth.assertion(req["challenge"]))
            self.assertFalse(reply["ok"], batch)
        self.assertEqual(self.ran(), {})

    def test_batch_challenge_is_canonical(self):
        entry = {"host": "h", "id": "0" * 32, "challenge": "abc", "hash": "f" * 64}
        expected = hashlib.sha256(b"passkey-sudo-batch-v1\0" + json.dumps([["h", "0" * 32, "abc", "f" * 64]],
                                                                          separators=(",", ":")).encode()).digest()
        self.assertEqual(ps.batch_challenge([entry]), expected)
        self.assertEqual(ps.batch_challenge([dict(entry, extra=1)]), expected)
        self.assertNotEqual(ps.batch_challenge([entry, dict(entry, host="g")]),
                            ps.batch_challenge([dict(entry, host="g"), entry]))

    def test_request_without_work_item(self):
        reply = self.helpers["hosta"].handle({"op": "request", "num": None, "command": "sudo true"})
        self.assertTrue(reply["ok"])
        self.assertIsNone(reply["num"])
        for num in (-1, "7", 1.5, True):
            self.assertFalse(self.helpers["hosta"].handle({"op": "request", "num": num, "command": "sudo true"})["ok"])


@unittest.skipUnless(HAVE_CRYPTO, "needs cryptography")
class CommandFormTest(HelperBase):
    """The forms of sudo commands that blocked work items ask for (#2674)."""

    def setUp(self):
        super().setUp()
        self.home = Path.home()
        self.repo = self.tmp / "repo"
        (self.repo / "ops").mkdir(parents=True)
        self.rel = self.repo / "ops" / "root_install.sh"
        self.rel.write_text("#!/bin/sh\necho root install\n")

    def run_ok(self, command, **extra):
        reply = self.helper.handle({"op": "request", "num": 7, "command": command, **extra})
        self.assertTrue(reply["ok"], reply)
        self.assertTrue(self.approve(reply)["ok"])
        return reply, self.runner.calls[-1]

    def test_sudo_sh_script_is_frozen(self):
        req, call = self.run_ok(f"sudo sh {self.rel} --now")
        self.assertEqual(call["argv"], ["/bin/sh", "-c", '. "$PASSKEY_SUDO_SCRIPT"', str(self.rel), "--now"])
        self.assertEqual(call["script"], b"#!/bin/sh\necho root install\n")
        self.assertEqual(req["warnings"], [])

    def test_executable_script_with_tilde(self):
        tool = self.home / ".cache" / "passkey-sudo-tests" / self.tmp.name / "tune.sh"
        tool.write_text("#!/bin/bash\necho tune\n")
        tool.chmod(0o755)
        rel = "~/" + str(tool.relative_to(self.home))
        req, call = self.run_ok(f"sudo {rel} swap-size 8")
        self.assertEqual(req["script_path"], str(tool))
        self.assertEqual(call["argv"], ["/bin/bash", "-c", '. "$PASSKEY_SUDO_SCRIPT"', str(tool), "swap-size", "8"])
        self.assertEqual(call["script"], b"#!/bin/bash\necho tune\n")
        req, call = self.run_ok(f"sudo bash $HOME/{tool.relative_to(self.home)}")
        self.assertEqual(req["script_path"], str(tool))

    def test_relative_script_needs_a_working_folder(self):
        reply = self.helper.handle({"op": "request", "num": 7, "command": "sudo sh ops/root_install.sh"})
        self.assertFalse(reply["ok"])
        self.assertEqual(reply["need_cwd"], "ops/root_install.sh")
        req, call = self.run_ok("sudo sh ops/root_install.sh", cwd=str(self.repo))
        self.assertEqual(req["script_path"], str(self.rel))
        self.assertEqual(call["cwd"], str(self.repo))
        self.assertEqual(req["hash"], ps.command_hash("hosta", "sudo sh ops/root_install.sh",
                                                      self.rel.read_bytes(), str(self.repo)))
        self.assertNotEqual(req["hash"], ps.command_hash("hosta", "sudo sh ops/root_install.sh", self.rel.read_bytes()))
        for bad in ("relative/dir", "/a\nb", 5):
            self.assertIn("cwd", self.helper.handle({"op": "request", "num": 7, "command": "sudo true", "cwd": bad})["text"])

    def test_cd_then_relative_script(self):
        req, call = self.run_ok(f"cd {self.repo} && sudo sh ops/root_install.sh")
        self.assertEqual(req["script_path"], str(self.rel))
        self.assertEqual(call["cwd"], str(self.repo))
        self.assertEqual(call["script"], b"#!/bin/sh\necho root install\n")
        self.assertEqual(req["warnings"], [])

    def test_line_with_operators_runs_as_one_root_command(self):
        command = f"cd {self.repo} && git pull --ff-only && sudo sh ops/root_install.sh"
        req, call = self.run_ok(command)
        self.assertEqual(call["argv"], ["/bin/bash", "-c", f"cd {self.repo} && git pull --ff-only && sh ops/root_install.sh"])
        self.assertEqual(req["run"], call["argv"][2])
        self.assertIsNone(req["script_path"])
        self.assertIn("whole line runs as root", req["warnings"][0])
        self.assertIn("git", req["warnings"][1])
        self.assertEqual(req["hash"], ps.command_hash("hosta", command, None))

    def test_pipe_and_several_sudo_parts(self):
        command = ("echo PasswordAuthentication no | sudo tee /etc/ssh/sshd_config.d/10-no-passwords.conf "
                   "&& sudo systemctl reload ssh")
        req, call = self.run_ok(command)
        self.assertEqual(call["argv"][2], "echo PasswordAuthentication no | tee /etc/ssh/sshd_config.d/10-no-passwords.conf "
                                          "&& systemctl reload ssh")
        self.assertIn("echo", req["warnings"][1])
        req, call = self.run_ok(f"sudo bash {self.script} && echo hi")
        self.assertEqual(call["argv"][2], f"bash {self.script} && echo hi")
        self.assertIsNone(req["script"])

    def test_plain_forms(self):
        for command, run in [("sudo smartctl -a /dev/nvme0", "smartctl -a /dev/nvme0"),
                             ("sudo gpasswd -d arnab sudo", "gpasswd -d arnab sudo"),
                             ("sudo -u arnab ls ~", f"sudo -u arnab ls {self.home}"),
                             ("sudo cat ~/x '~/y' \"$HOME/z\" ~arnab", f"cat {self.home}/x '~/y' \"{self.home}/z\" ~arnab")]:
            req, call = self.run_ok(command)
            self.assertEqual(call["argv"], ["/bin/bash", "-c", run], command)
            self.assertEqual(req["warnings"] if "-u" not in command else [], [], command)

    def test_rewrite_details(self):
        self.assertEqual(ps.rewrite("sudo a; sudo b || (sudo c) > ~/out", "/h")[1], "a; b || (c) > /h/out")
        self.assertEqual(ps.rewrite("sudo echo $HOMEDIR ${HOME}", "/h")[1], "echo $HOMEDIR /h")
        self.assertEqual(ps.rewrite("echo sudo x", "/h")[1], "echo sudo x")
        with self.assertRaises(ps.Refused):
            ps.rewrite("sudo ls ~", None)
        with self.assertRaises(ps.Refused):
            ps.rewrite("sudo ls ~", "/home/a b")


def load_deploy_all():
    import importlib.util
    spec = importlib.util.spec_from_file_location("deploy_all", REPO / "scripts" / "passkey-sudo" / "deploy_all.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DeployAllTest(unittest.TestCase):
    """scripts/passkey-sudo/deploy_all.py (#2674): which hosts get the helper."""

    def setUp(self):
        self.da = load_deploy_all()
        self.version = hashlib.sha256((REPO / "harness" / "passkey_sudo.py").read_bytes()).hexdigest()

    def info(self, version=None, fps=("aaaa-bbbb-cccc-dddd",)):
        return {"ok": True, "version": version or self.version, "credentials": [{"fingerprint": f} for f in fps]}

    def test_host_list(self):
        text = "Host pf-mac\nHost 1.2.3.4 core\nHost *\nHost zbox zbox-en5105\n"
        self.assertEqual(self.da.ssh_config_hosts(text), ["pf-mac", "1.2.3.4", "core", "zbox", "zbox-en5105"])
        tmp = Path(tempfile.mkdtemp(dir=Path.home() / ".cache"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "config").write_text(text)
        hosts = self.da.default_hosts(tmp / "config")
        self.assertEqual(hosts.count("zbox"), 1)
        self.assertIn("gx10-645d", hosts)

    def test_parse_probe(self):
        self.assertEqual(self.da.parse_probe(255, "")["state"], "unreachable")
        self.assertEqual(self.da.parse_probe(None, "")["state"], "unreachable")
        p = self.da.parse_probe(0, "Darwin\njohnnys-macbook-air-m3\nNO-HELPER\n")  # macOS (#2650)
        self.assertEqual((p["state"], p["os"], p["hostname"], p["info"]), ("ok", "Darwin", "johnnys-macbook-air-m3", None))
        self.assertEqual(self.da.parse_probe(0, "FreeBSD\nbsd\n"), {"state": "unsupported", "os": "FreeBSD"})
        self.assertEqual(self.da.parse_probe(1, "")["state"], "unsupported")  # Windows cmd: no uname
        p = self.da.parse_probe(0, "Linux\nzbox\nNO-HELPER\n")
        self.assertEqual((p["state"], p["hostname"], p["info"]), ("ok", "zbox", None))
        p = self.da.parse_probe(0, 'Linux\nzbox\n{"ok": true, "version": "v"}\n')
        self.assertEqual(p["info"], {"ok": True, "version": "v"})

    def test_helper_status(self):
        wanted = {"aaaa-bbbb-cccc-dddd"}
        self.assertEqual(self.da.helper_status(self.info(), self.version, wanted), (True, "up to date"))
        self.assertIn("older", self.da.helper_status(self.info("old"), self.version, wanted)[1])
        self.assertIn("not enrolled", self.da.helper_status(self.info(fps=("1111-2222-3333-4444",)), self.version, wanted)[1])
        self.assertIn("no helper", self.da.helper_status(None, self.version, wanted)[1])
        self.assertIn("does not run", self.da.helper_status({"ok": False}, self.version, wanted)[1])

    def test_plan(self):
        probes = {"win": {"state": "unsupported", "os": "?"}, "acer": {"state": "unreachable"},
                  "zbox": {"state": "ok", "hostname": "zbox", "info": None},
                  "zbox-en5105": {"state": "ok", "hostname": "zbox", "info": None},
                  "msi": {"state": "ok", "hostname": "msi", "info": self.info()},
                  "self": {"state": "ok", "hostname": "box", "info": None}}
        rows = self.da.plan(list(probes), "box", self.version, {"aaaa-bbbb-cccc-dddd"}, self.info(), probes)
        self.assertEqual([(r["host"], r["action"]) for r in rows],
                         [("local", "skip"), ("win", "skip"), ("acer", "skip"), ("zbox", "install"),
                          ("zbox-en5105", "skip"), ("msi", "skip"), ("self", "skip")])
        self.assertIn("same machine as zbox", rows[4]["why"])
        self.assertIn("this machine", rows[6]["why"])

    def test_main_runs_deploy_for_each_install(self):
        tmp = Path(tempfile.mkdtemp(dir=Path.home() / ".cache"))
        self.addCleanup(shutil.rmtree, tmp, True)
        keys = tmp / "keys.json"
        keys.write_text(json.dumps([{"spki": b64u(b"spki")}]))
        fp = ps.fingerprint(b"spki")
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            if argv[0] == "ssh":
                host = argv[-2]
                out = {"zbox": "Linux\nzbox\nNO-HELPER\n", "mac": "Darwin\nmac\nNO-HELPER\n",
                       "win": "\r\n"}.get(host, "")
                return subprocess.CompletedProcess(argv, 0 if out else 255, out, "")
            if argv[0] == self.da.CLIENT:
                return subprocess.CompletedProcess(argv, 0, json.dumps(self.info(fps=(fp,))), "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        with unittest.mock.patch.dict(os.environ, {"PASSKEY_SUDO_KEYS": str(keys)}), \
                unittest.mock.patch.object(self.da.os, "access", return_value=True), \
                unittest.mock.patch.object(self.da.os, "geteuid", return_value=1000), \
                unittest.mock.patch("builtins.print"):
            self.assertEqual(self.da.main(["--repo", str(REPO), "--dry-run", "zbox", "mac", "win", "gone"], run=run), 0)
            self.assertFalse([c for c in calls if c[0] == "bash"])
            calls.clear()
            self.da.main(["--repo", str(REPO), "zbox", "mac", "win", "gone"], run=run)
        deploy = str(REPO / "scripts" / "passkey-sudo" / "deploy.sh")
        deploys = [c for c in calls if c[0] in ("bash", "sudo")]
        self.assertEqual(deploys, [["bash", deploy, "zbox", fp], ["bash", deploy, "mac", fp]])

    def test_mac_without_admin_is_manual_not_failed(self):
        """#2650: deploy.sh exits 3 when the Mac's ssh user cannot use sudo; deploy-all shows MANUAL, exit 0."""
        tmp = Path(tempfile.mkdtemp(dir=Path.home() / ".cache"))
        self.addCleanup(shutil.rmtree, tmp, True)
        keys = tmp / "keys.json"
        keys.write_text(json.dumps([{"spki": b64u(b"spki")}]))
        fp = ps.fingerprint(b"spki")
        printed = []

        def run(argv, **kwargs):
            if argv[0] == "ssh":
                return subprocess.CompletedProcess(argv, 0, "Darwin\nmac\nNO-HELPER\n", "")
            if argv[0] == self.da.CLIENT:
                return subprocess.CompletedProcess(argv, 0, json.dumps(self.info(fps=(fp,))), "")
            return subprocess.CompletedProcess(argv, 3 if argv[0] == "bash" else 0, "", "")

        with unittest.mock.patch.dict(os.environ, {"PASSKEY_SUDO_KEYS": str(keys)}), \
                unittest.mock.patch.object(self.da.os, "access", return_value=True), \
                unittest.mock.patch.object(self.da.os, "geteuid", return_value=1000), \
                unittest.mock.patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))):
            self.assertEqual(self.da.main(["--repo", str(REPO), "mac"], run=run), 0)
        self.assertTrue([line for line in printed if "MANUAL" in line and "mac" in line], printed)


class MacPeerTest(unittest.TestCase):
    """#2650: the peer uid on macOS (LOCAL_PEERCRED, struct xucred), with a mock socket."""

    class Sock:
        def __init__(self, data):
            self.data, self.asked = data, []

        def getsockopt(self, level, name, size):
            self.asked.append((level, name, size))
            return self.data

    def xucred(self, uid, version=0, groups=(20, 12)):
        return ps.XUCRED.pack(version, uid, len(groups), *(list(groups) + [0] * (16 - len(groups))))

    def test_darwin_reads_xucred(self):
        sock = self.Sock(self.xucred(503))
        self.assertEqual(ps.XUCRED.size, 76)
        self.assertEqual(ps.peer_uid(sock, "darwin"), 503)
        self.assertEqual(sock.asked, [(0, 1, 76)])  # SOL_LOCAL, LOCAL_PEERCRED, sizeof(struct xucred)
        self.assertEqual(ps.peer_uid(self.Sock(self.xucred(0)), "freebsd14"), 0)

    def test_darwin_refuses_bad_answers(self):
        with self.assertRaises(OSError):
            ps.peer_uid(self.Sock(b"\0\0\0"), "darwin")
        with self.assertRaises(OSError):
            ps.peer_uid(self.Sock(self.xucred(503, version=7)), "darwin")
        with self.assertRaises(OSError):
            ps.peer_uid(self.Sock(b""), "win32")

    def test_linux_reads_so_peercred(self):
        if not hasattr(ps.socket, "SO_PEERCRED"):
            self.skipTest("no SO_PEERCRED here")
        sock = self.Sock(struct.pack("3i", 4321, 1000, 1000))
        self.assertEqual(ps.peer_uid(sock, "linux"), 1000)

    def test_real_socket_pair(self):
        import socket
        a, b = socket.socketpair(socket.AF_UNIX)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        if sys.platform.startswith("linux") or sys.platform == "darwin":
            self.assertEqual(ps.peer_uid(a), os.getuid())

    def test_serve_refuses_a_peer_that_is_not_allowed(self):
        """The server answers "may not use" when peer_uid() gives another uid (darwin path, mocked)."""
        import pwd
        import threading
        scratch = Path.home() / ".cache" / "passkey-sudo-tests"
        scratch.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(dir=scratch))
        self.addCleanup(shutil.rmtree, tmp, True)
        me = pwd.getpwuid(os.getuid()).pw_name
        cfg = ps.Config(agent_user=me, host="mac", state_dir=tmp / "state", socket_path=tmp / "run" / "sock")
        servers = []
        real = ps.socketserver.UnixStreamServer.server_activate

        def activate(server):
            servers.append(server)
            real(server)

        for uid, ok in ((os.getuid(), True), (os.getuid() + 12345, False)):
            servers.clear()
            with unittest.mock.patch.object(ps, "peer_uid", return_value=uid), \
                    unittest.mock.patch.object(ps.socketserver.UnixStreamServer, "server_activate", activate):
                thread = threading.Thread(target=ps.serve, args=(cfg,), daemon=True)
                thread.start()
                for _ in range(100):
                    if cfg.socket_path.exists() and servers:
                        break
                    time.sleep(0.02)
                reply = ps.call_socket({"op": "info"}, cfg.socket_path)
                servers[0].shutdown()
                servers[0].server_close()
                thread.join(5)
            self.assertEqual(reply["ok"], ok, reply)
            if not ok:
                self.assertIn("may not use", reply["text"])
        self.assertEqual(oct(cfg.socket_path.stat().st_mode & 0o777), "0o660")


class PythonCheckTest(unittest.TestCase):
    """#2650: install-macos.sh refuses a Python that the agent user can change (passkey_sudo.py check-python)."""

    def test_own_files_are_risks(self):
        scratch = Path.home() / ".cache" / "passkey-sudo-tests"
        scratch.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(dir=scratch))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "lib").mkdir()
        (tmp / "lib" / "os.py").write_text("")
        (tmp / "python3").write_text("")
        risks = ps.python_risks(os.getuid(), os.getgroups(), str(tmp / "python3"), str(tmp / "lib"))
        self.assertIn(str(tmp / "python3"), risks)
        self.assertIn(str(tmp / "lib" / "os.py"), risks)
        # Another user (no group of ours) cannot change them unless they are writable for all.
        self.assertEqual(ps.python_risks(os.getuid() + 12345, [], str(tmp / "python3"), str(tmp / "lib")), [])
        (tmp / "lib" / "os.py").chmod(0o666)
        self.assertEqual(ps.python_risks(os.getuid() + 12345, [], str(tmp / "python3"), str(tmp / "lib")),
                         [str(tmp / "lib" / "os.py")])

    def test_system_python_is_safe(self):
        if not os.path.exists(SYSTEM_PYTHON) or os.stat(os.path.realpath(SYSTEM_PYTHON)).st_uid != 0:
            self.skipTest("no root-owned /usr/bin/python3")
        r = subprocess.run([SYSTEM_PYTHON, "-I", str(REPO / "harness" / "passkey_sudo.py"), "check-python", "--agent",
                            __import__("pwd").getpwuid(os.getuid()).pw_name], capture_output=True, text=True, timeout=60)
        self.assertEqual((r.returncode, r.stdout), (0, ""))


class MacInstallPlanTest(unittest.TestCase):
    """#2650: install-macos.sh --plan shows each step and changes nothing (no root needed)."""

    def plan(self, *args):
        import pwd
        me = pwd.getpwuid(os.getuid()).pw_name
        env = {k: v for k, v in os.environ.items() if k != "SUDO_USER"}
        return subprocess.run(["bash", str(REPO / "scripts" / "passkey-sudo" / "install-macos.sh"), "--plan",
                               "--agent", me, *args], capture_output=True, text=True, timeout=60, env=env), me

    def test_plan(self):
        if not os.path.exists(SYSTEM_PYTHON):
            self.skipTest("no /usr/bin/python3")
        r, me = self.plan("--enroll", "aaaa-bbbb-cccc-dddd", "--keys", "/x/keys.json")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout
        steps = [line for line in out.splitlines() if line.startswith("+ ")]
        want = ["+ install -d -o root -g wheel -m 0755 /opt/passkey-sudo /etc/passkey-sudo /usr/local/sbin /usr/local/bin",
                f"+ {SYSTEM_PYTHON} -I -m venv --clear /opt/passkey-sudo/venv",
                "+ install -o root -g wheel -m 0644 " + str(REPO / "harness" / "passkey_sudo.py") + " /opt/passkey-sudo/passkey_sudo.py",
                "+ write /usr/local/sbin/passkey-sudo (root:wheel 0755):",
                "+ write /usr/local/bin/passkey-sudo-client (root:wheel 0755):",
                "+ write /etc/passkey-sudo/config.json (root:wheel 0644):",
                "+ install -d -o root -g wheel -m 0700 /var/db/passkey-sudo",
                "+ install -o root -g wheel -m 0644 " + str(REPO / "scripts" / "passkey-sudo" / "passkey-sudo.plist")
                + " /Library/LaunchDaemons/com.placeframe.passkey-sudo.plist",
                "+ launchctl bootstrap system /Library/LaunchDaemons/com.placeframe.passkey-sudo.plist",
                "+ /usr/local/sbin/passkey-sudo enroll --yes --keys /x/keys.json aaaa-bbbb-cccc-dddd"]
        for line in want:
            self.assertIn(line, steps)
        self.assertLess(steps.index(want[1]), steps.index(want[8]))  # the venv comes before the daemon starts
        pip = next(line for line in steps if " pip install " in line)
        for part in ("env -i HOME=/var/root", "PIP_CONFIG_FILE=/dev/null", "/opt/passkey-sudo/venv/bin/python3 -I -m pip",
                     "--only-binary :all:", "--no-cache-dir", "cryptography>=42"):
            self.assertIn(part, pip)
        self.assertNotIn("apt", out)
        self.assertNotIn("systemctl", out)
        self.assertIn('exec /opt/passkey-sudo/venv/bin/python3 -I /opt/passkey-sudo/passkey_sudo.py client', out)
        config = json.loads(out.split("config.json (root:wheel 0644):\n", 1)[1].split("\n+ ", 1)[0])
        self.assertEqual((config["agent_user"], config["state_dir"], config["socket_path"]),
                         (me, "/var/db/passkey-sudo", "/var/run/passkey-sudo/sock"))

    def test_refusals(self):
        bad = subprocess.run(["bash", str(REPO / "scripts" / "passkey-sudo" / "install-macos.sh"), "--plan"],
                             capture_output=True, text=True, timeout=60,
                             env={k: v for k, v in os.environ.items() if k != "SUDO_USER"})
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("--agent", bad.stderr)
        r, _ = self.plan("--enroll", "x;rm")
        self.assertEqual(r.returncode, 2)
        # A Python that the agent user can change (here: a copy in our scratch folder) is refused.
        scratch = Path.home() / ".cache" / "passkey-sudo-tests"
        scratch.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(dir=scratch))
        self.addCleanup(shutil.rmtree, tmp, True)
        fake = tmp / "python3"
        fake.write_text(f"#!/bin/sh\nexec {sys.executable} \"$@\"\n")
        fake.chmod(0o755)
        r, me = self.plan("--python", str(fake))
        # sys.executable of the test may itself be user-owned (uv): either way the fake is not root-owned.
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("Refused", r.stderr)

    def test_install_sh_runs_the_mac_script_on_darwin(self):
        text = (REPO / "scripts" / "passkey-sudo" / "install.sh").read_text()
        self.assertIn('if [ "$(uname -s)" = Darwin ]; then\n  exec /bin/bash "$here/install-macos.sh" "$@"', text)
        plist = (REPO / "scripts" / "passkey-sudo" / "passkey-sudo.plist").read_text()
        for part in ("<string>/opt/passkey-sudo/venv/bin/python3</string>", "<string>-I</string>",
                     "<string>serve</string>", "<key>KeepAlive</key>", "com.placeframe.passkey-sudo"):
            self.assertIn(part, plist)
        import plistlib
        data = plistlib.loads(plist.encode())
        self.assertEqual(data["ProgramArguments"], ["/opt/passkey-sudo/venv/bin/python3", "-I",
                                                    "/opt/passkey-sudo/passkey_sudo.py", "serve"])
        self.assertEqual(data["Umask"], 0o77)

    def test_root_env_on_darwin(self):
        self.assertEqual(ps.ROOT_HOME, "/var/root" if sys.platform == "darwin" else "/root")
        self.assertEqual(str(ps.STATE_DIR), "/var/db/passkey-sudo" if sys.platform == "darwin" else "/var/lib/passkey-sudo")


if __name__ == "__main__":
    unittest.main()
