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
import unittest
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


@unittest.skipUnless(HAVE_CRYPTO, "needs cryptography")
class HelperTest(unittest.TestCase):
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

    # --- the good path

    def test_valid_assertion_runs_command(self):
        req = self.request()
        challenge = base64.urlsafe_b64decode(req["challenge"] + "==")
        self.assertEqual(challenge[16:].hex(), req["hash"])  # the passkey signs the command hash
        reply = self.approve(req)
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(self.runner.calls[0]["argv"], ["/bin/bash", "-c", "sudo systemctl restart foo"])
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
        for command, text in [("systemctl restart foo", "must start with sudo"),
                              ("sudo bash relative.sh", "absolute path"),
                              (f"sudo bash {self.script} && echo hi", "must be simple"),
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


if __name__ == "__main__":
    unittest.main()
