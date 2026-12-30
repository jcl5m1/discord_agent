"""The Ubuntu autoinstall USB wizard: config, boot menu, image choice and disk safety.

    .venv/bin/python -m unittest tests.test_ubuntu_usb
"""

import base64
import hashlib
import importlib.util
import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parent.parent / "scripts/ubuntu/make-autoinstall-usb.py"
spec = importlib.util.spec_from_file_location("make_autoinstall_usb", SCRIPT)
usb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(usb)


def answers(**kw):
    return {"hostname": "box-1", "timezone": "Etc/UTC", "disk_serial": "ABC123", "username": "me",
            "password": "pw", "ssh_keys": ["ssh-ed25519 AAAA me"], "ssid": 'My "net": #1',
            "wifi_password": 'p"w: #\\1234', "wifi_iface": "", "tailscale_key": "tskey-auth-x", **kw}


def config(**kw):
    return usb.make_config(answers(**kw), "id1")["autoinstall"]


class ConfigTests(unittest.TestCase):
    def test_sha512_crypt_vectors(self):
        # From: openssl passwd -6 -salt saltstring
        self.assertEqual(usb.sha512_crypt("Hello world!", "saltstring"),
                         "$6$saltstring$svn8UoSVapNtMuq1ukKS4tPQd8iKwSMHWjl/O817G3uBnIFNjnQJuesI68u4OTLiBFdcbYEdFCoEOfaS35inz1")
        self.assertRegex(usb.sha512_crypt("x"), r"^\$6\$[./\w]{16}\$[./\w]{86}$")

    def test_disk_is_matched_by_serial(self):
        c = config()
        self.assertEqual(c["storage"], {"layout": {"name": "direct", "match": {"serial": "*ABC123*"}}})
        self.assertNotIn("interactive-sections", c)

    def test_no_serial_asks_on_screen(self):
        c = config(disk_serial="")
        self.assertNotIn("storage", c)          # never choose a disk to erase by itself
        self.assertEqual(c["interactive-sections"], ["storage"])

    def test_wifi(self):
        c = config()
        self.assertEqual(c["network"]["wifis"][usb.WIFI_PLACEHOLDER]["access-points"],
                         {'My "net": #1': {"password": 'p"w: #\\1234'}})
        self.assertEqual(c["packages"], ["wpasupplicant"])
        named = config(wifi_iface="wlp4s0")
        self.assertIn("wlp4s0", named["network"]["wifis"])
        self.assertNotIn("early-commands", named)
        wired = config(ssid="")
        self.assertNotIn("wifis", wired["network"])
        self.assertEqual(wired["packages"], [])

    def test_find_wifi_command_fills_in_the_name(self):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            (t / "net/wlp9s0/phy80211").mkdir(parents=True)
            (t / "net/enp1s0").mkdir()
            f = t / "autoinstall.yaml"
            f.write_text(json.dumps({"autoinstall": config()}, indent=1))
            # Same command, on test paths; -i.bak works with both GNU and BSD sed.
            cmd = usb.FIND_WIFI.replace("/sys/class/net", f"{t}/net").replace("/autoinstall.yaml", str(f))
            subprocess.run(["sh", "-c", cmd.replace("sed -i ", "sed -i.bak ")], check=True)
            self.assertEqual(list(json.loads(f.read_text())["autoinstall"]["network"]["wifis"]), ["wlp9s0"])

    def test_tailscale_files(self):
        late = config()["late-commands"]
        self.assertEqual(late[0], "touch /target/etc/autoinstalled-id1")
        script = next(re.match(r"echo (\S+) ", c).group(1) for c in late if c.endswith("sbin/tailscale-firstboot")
                      and c.startswith("echo"))
        subprocess.run(["bash", "-n"], input=base64.b64decode(script), check=True)
        self.assertEqual(len(config(tailscale_key="")["late-commands"]), 1)

    def test_write_config(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            (root / "boot/grub").mkdir(parents=True)
            (root / "boot/grub/grub.cfg").write_text("old")
            (root / "md5sum.txt").write_text("aa  ./casper/vmlinuz\nbb  ./boot/grub/grub.cfg\n")
            usb.write_config(root, answers())
            first = (root / "boot/grub/grub.cfg").read_text()
            self.assertEqual((root / "md5sum.txt").read_text(),
                             f"aa  ./casper/vmlinuz\n{hashlib.md5(first.encode()).hexdigest()}  ./boot/grub/grub.cfg\n")
            build = re.search(r"/etc/(autoinstalled-\w+)", first).group(1)
            self.assertIn(build, (root / "autoinstall.yaml").read_text())
            usb.write_config(root, answers())    # a new stick may install the same machine again
            self.assertNotIn(build, (root / "boot/grub/grub.cfg").read_text())


class ImageTests(unittest.TestCase):
    def test_pick_iso_takes_the_newest_point_release(self):
        sums = "".join(f"{c * 64} *ubuntu-26.04{v}-{k}-amd64.iso\n" for c, v, k in
                       [("a", "", "live-server"), ("b", ".2", "live-server"), ("c", ".10", "live-server"),
                        ("d", ".11", "desktop")])
        self.assertEqual(usb.pick_iso(sums), ("26.04.10", "ubuntu-26.04.10-live-server-amd64.iso", "c" * 64))

    def test_ubuntu_version_needs_a_complete_image(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            self.assertEqual(usb.ubuntu_version(root), "")
            for p in (".disk/info", "boot/grub/grub.cfg", "casper/vmlinuz", "casper/initrd", "EFI/boot/bootx64.efi"):
                (root / p).parent.mkdir(parents=True, exist_ok=True)
                (root / p).write_text('Ubuntu-Server 26.04.1 LTS "Resolute Raccoon"')
            self.assertEqual(usb.ubuntu_version(root), "")
            (root / "md5sum.txt").write_text("")
            self.assertEqual(usb.ubuntu_version(root), "26.04.1")


class DiskTests(unittest.TestCase):
    def test_mac_files_are_removed(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            (root / "casper").mkdir()
            (root / ".disk").mkdir()
            for f in ("casper/a.squashfs", "casper/._a.squashfs", "._casper", ".disk/info"):
                (root / f).write_text("x")
            usb.remove_mac_files(root)
            self.assertEqual({str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()},
                             {"casper/a.squashfs", ".disk/info"})

    def test_linux_lists_only_usb_disks(self):
        part = lambda **k: {"name": "x1", "size": 1, "model": None, "tran": None, "type": "part",
                            "label": None, "fstype": None, "mountpoint": None, **k}
        disk = lambda name, tran, size=8 * 10 ** 9, **k: {"name": name, "size": size, "model": "M ", "tran": tran,
                                                         "type": "disk", "label": None, "fstype": None,
                                                         "mountpoint": None, **k}
        tree = {"blockdevices": [disk("sda", "sata"), disk("nvme0n1", "nvme"), disk("sdd", "usb", 0),
                                 disk("sdc", "usb", children=[part(label="PHOTOS", mountpoint="/media/p")])]}
        with mock.patch.object(usb, "MAC", False), \
                mock.patch.object(usb, "output", return_value=json.dumps(tree).encode()):
            self.assertEqual(usb.usb_disks(), [{"dev": "/dev/sdc", "size": 8 * 10 ** 9, "name": "M",
                                                "volumes": ["PHOTOS"], "mounts": ["/media/p"]}])

    def test_erase_needs_the_exact_words(self):
        d = {"dev": "/dev/sdc", "size": 8 * 10 ** 9, "name": "M", "volumes": ["PHOTOS"], "mounts": []}
        with mock.patch("builtins.print"):
            for typed in ("", "y", "yes", "erase sda", "erase"):
                with mock.patch("builtins.input", return_value=typed), self.assertRaises(SystemExit):
                    usb.confirm_erase(d)
            with mock.patch("builtins.input", return_value="erase sdc"):
                usb.confirm_erase(d)
            with self.assertRaises(SystemExit):
                usb.confirm_erase({**d, "size": 10 ** 9})


if __name__ == "__main__":
    unittest.main()
