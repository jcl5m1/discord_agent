#!/usr/bin/env python3
"""Make a USB stick that installs Ubuntu Server on a machine with no questions.

    python3 scripts/ubuntu/make-autoinstall-usb.py

The wizard asks for the machine name, login, Wi-Fi and Tailscale key. If the
stick has no Ubuntu Server image, it erases the stick (after you confirm),
downloads the newest LTS image, checks it, and copies it. Then it writes
autoinstall.yaml and a boot menu. After the install the machine joins Wi-Fi and
the tailnet by itself, with SSH by key only. Runs on macOS and Linux; standard
library only.

WARNING: the finished stick erases the target disk without a question when you
give the disk's serial number. The stick also holds the Wi-Fi password and the
Tailscale key: delete autoinstall.yaml after the install.

Options:  --iso <file>     use this Ubuntu Server ISO instead of a download
          --rebuild        make the stick again even if it has Ubuntu on it
          --no-agent-key   do not authorize the harness agent key
"""

import argparse
import base64
import getpass
import hashlib
import json
import os
import platform
import plistlib
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

LABEL = "UBUNTU-SERV"
RELEASES = "https://releases.ubuntu.com"
LTS_LIST = "https://changelogs.ubuntu.com/meta-release-lts"
CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "discord_agent/ubuntu"
MIN_STICK = 4 * 10 ** 9
MAC = platform.system() == "Darwin"

# Agent public key (28palomas-rtx3090 harness), as in enable-agent-ssh.ps1. No secret.
AGENT_KEY = ("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIG9un/arOQYElXlcGecEgIPH/3lE3+yhXTeeg2eK0wj4 "
             "agent@28palomas-rtx3090")

FIRSTBOOT = """#!/bin/bash
# Written by make-autoinstall-usb.py: install Tailscale once, then remove the key.
set -euo pipefail
KEY=/etc/tailscale-firstboot.key
export DEBIAN_FRONTEND=noninteractive
# DPkg::Lock::Timeout does not cover the package list lock, so retry here.
retry() { for _ in $(seq 60); do "$@" && return 0; sleep 5; done; return 1; }
if ! command -v tailscale >/dev/null; then
  . /etc/os-release
  B=https://pkgs.tailscale.com/stable/ubuntu/$VERSION_CODENAME
  curl -fsSL "$B.noarmor.gpg" -o /usr/share/keyrings/tailscale-archive-keyring.gpg
  curl -fsSL "$B.tailscale-keyring.list" -o /etc/apt/sources.list.d/tailscale.list
  retry apt-get -o DPkg::Lock::Timeout=300 update
  retry apt-get -o DPkg::Lock::Timeout=300 install -y tailscale
fi
systemctl enable --now tailscaled
tailscale up --auth-key="file:$KEY" --timeout=60s
rm -f "$KEY"
systemctl disable tailscale-firstboot.service
"""

UNIT = """[Unit]
Description=Install Tailscale and join the tailnet (retries until it works)
Wants=network-online.target
After=network-online.target
ConditionPathExists=/etc/tailscale-firstboot.key
StartLimitIntervalSec=0
[Service]
Type=oneshot
ExecStart=/usr/local/sbin/tailscale-firstboot
Restart=on-failure
RestartSec=30
TimeoutStartSec=20min
[Install]
WantedBy=multi-user.target
"""

# netplan cannot match Wi-Fi cards by type, so the installer fills in the name.
# Subiquity reads /autoinstall.yaml again after the early-commands.
WIFI_PLACEHOLDER = "WIFI_IFACE"
FIND_WIFI = ("for d in /sys/class/net/*/phy80211; do [ -e \"$d\" ] || continue; i=${d%/phy80211}; "
             f"sed -i \"s/{WIFI_PLACEHOLDER}/${{i##*/}}/\" /autoinstall.yaml; break; done")


# ---------------------------------------------------------------- config

def sha512_crypt(password, salt=None, rounds=5000):
    """crypt(3) $6$ hash. macOS LibreSSL and Python 3.13+ have no function for it."""
    abc = "./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    salt = salt or "".join(secrets.choice(abc) for _ in range(16))
    pw, sa = password.encode(), salt.encode()
    fill = lambda d, n: (d * (n // 64 + 1))[:n]
    b = hashlib.sha512(pw + sa + pw).digest()
    a = hashlib.sha512(pw + sa + fill(b, len(pw)))
    n = len(pw)
    while n:
        a.update(b if n & 1 else pw)
        n >>= 1
    c = a.digest()
    p = fill(hashlib.sha512(pw * len(pw)).digest(), len(pw))
    s = fill(hashlib.sha512(sa * (16 + c[0])).digest(), len(sa))
    for i in range(rounds):
        h = hashlib.sha512(p if i & 1 else c)
        if i % 3:
            h.update(s)
        if i % 7:
            h.update(p)
        h.update(c if i & 1 else p)
        c = h.digest()
    out, order = "", (0, 21, 42)
    for _ in range(21):
        v = c[order[0]] << 16 | c[order[1]] << 8 | c[order[2]]
        for _ in range(4):
            out += abc[v & 63]
            v >>= 6
        order = (order[1] + 1, order[2] + 1, order[0] + 1)
    return f"$6${salt}${out}{abc[c[63] & 63]}{abc[c[63] >> 6]}"


def target_file(path, text, mode):
    data = base64.b64encode(text.encode()).decode()
    return [f"install -m {mode} /dev/null /target{path}", f"echo {data} | base64 -d > /target{path}"]


def make_config(a, build_id):
    """a: the wizard's answers. Returns the autoinstall document."""
    net = {"version": 2, "ethernets": {
        "wired": {"match": {"name": "e*"}, "dhcp4": True, "optional": True}}}
    doc = {
        "version": 1,
        "locale": "en_US.UTF-8",
        "keyboard": {"layout": "us"},
        "timezone": a["timezone"],
        "source": {"id": "ubuntu-server-minimal"},
        "network": net,
        "identity": {"hostname": a["hostname"], "username": a["username"],
                     "password": sha512_crypt(a["password"])},
        "ssh": {"install-server": True, "allow-pw": False, "authorized-keys": a["ssh_keys"]},
        # Only packages that are on the stick: anything else fails without internet.
        "packages": [],
        # The boot menu looks for this file, so the stick does not install twice.
        "late-commands": [f"touch /target/etc/autoinstalled-{build_id}"],
    }
    if a["ssid"]:
        name = a["wifi_iface"] or WIFI_PLACEHOLDER
        net["wifis"] = {name: {"dhcp4": True, "optional": True,
                               "access-points": {a["ssid"]: {"password": a["wifi_password"]}}}}
        doc["packages"].append("wpasupplicant")
        if not a["wifi_iface"]:
            doc["early-commands"] = [FIND_WIFI]
    if a["disk_serial"]:
        doc["storage"] = {"layout": {"name": "direct", "match": {"serial": f"*{a['disk_serial']}*"}}}
    else:
        doc["interactive-sections"] = ["storage"]
    if a["tailscale_key"]:
        doc["late-commands"] += (
            target_file("/etc/tailscale-firstboot.key", a["tailscale_key"] + "\n", "600")
            + target_file("/usr/local/sbin/tailscale-firstboot", FIRSTBOOT, "755")
            + target_file("/etc/systemd/system/tailscale-firstboot.service", UNIT, "644")
            + ["curtin in-target -- systemctl enable tailscale-firstboot.service"])
    return {"autoinstall": doc}


def make_grub(hostname, unattended, build_id):
    title = (f"UNATTENDED INSTALL of {hostname}: ERASES ITS DISK" if unattended
             else f"Install {hostname} (asks for the disk)")
    return f"""set timeout=5
set default=0
loadfont unicode
set menu_color_normal=white/black
set menu_color_highlight=black/light-gray

# After the install, start the installed system. Do not install again.
search --no-floppy --file --set=done /etc/autoinstalled-{build_id}
if [ -n "$done" ]; then
menuentry "Start the installed Ubuntu" {{
    search --no-floppy --file --set=esp /EFI/ubuntu/shimx64.efi
    chainloader ($esp)/EFI/ubuntu/shimx64.efi
}}
fi
menuentry "{title}" {{
    set gfxpayload=keep
    linux  /casper/vmlinuz autoinstall noprompt ---
    initrd /casper/initrd
}}
menuentry "UEFI Firmware Settings" {{
    fwsetup
}}
"""


def save(path, text):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())


def write_config(root, answers):
    build_id = secrets.token_hex(6)
    grub = make_grub(answers["hostname"], bool(answers["disk_serial"]), build_id)
    # JSON is valid YAML, so passwords and names need no special quoting.
    save(root / "autoinstall.yaml", json.dumps(make_config(answers, build_id), indent=1) + "\n")
    save(root / "boot/grub/grub.cfg", grub)
    digest = hashlib.md5(grub.encode()).hexdigest()
    sums = (root / "md5sum.txt").read_text().splitlines()
    save(root / "md5sum.txt", "".join(
        (f"{digest}  ./boot/grub/grub.cfg" if line.endswith("./boot/grub/grub.cfg") else line) + "\n"
        for line in sums))


# ---------------------------------------------------------------- questions

def ask(prompt, default="", check=None, hint="", secret=False, twice=False):
    while True:
        label = f"  {prompt}" + (f" [{default}]" if default else "") + ": "
        value = getpass.getpass(label) if secret else input(label).strip()
        value = value or default
        if check and not check(value):
            print(f"    ! {hint}")
        elif twice and getpass.getpass("  Again: ") != value:
            print("    ! The two entries are different. Try again.")
        else:
            return value


def yes(prompt, default=True):
    value = input(f"  {prompt} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    return default if not value else value.startswith("y")


def local_timezone():
    link = os.path.realpath("/etc/localtime")
    return link.split("zoneinfo/", 1)[1] if "zoneinfo/" in link else "Etc/UTC"


def ask_answers(agent_key=True):
    a = {}
    print("\nMachine")
    a["hostname"] = ask("Name", check=lambda v: re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?", v),
                        hint="Use letters, digits and hyphens (63 at most).")
    a["timezone"] = ask("Timezone", local_timezone())
    print("  Disk to erase: on the machine, run  lsblk -dno NAME,SIZE,MODEL,SERIAL")
    a["disk_serial"] = ask("Disk serial (blank = pick the disk on the machine's screen)",
                           check=lambda v: not v or re.fullmatch(r"[\w.-]{4,}", v),
                           hint="Use the serial number only: 4 or more letters, digits, '.', '_' or '-'.")
    print("\nLogin")
    a["username"] = ask("User name", getpass.getuser(), lambda v: re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", v),
                        "Use lowercase letters, digits, '_' and '-'.")
    a["password"] = ask("Password (console and sudo)", check=bool, hint="Cannot be empty.", secret=True, twice=True)
    keys = [p for p in (Path.home() / ".ssh" / f"id_{k}.pub" for k in ("ed25519", "ecdsa", "rsa")) if p.exists()]
    is_key = lambda v: (f := Path(v).expanduser()).is_file() and f.read_text().startswith(("ssh-", "ecdsa-", "sk-"))
    path = ask("SSH public key file", str(keys[0]) if keys else "", is_key, "Not a public key file.")
    a["ssh_keys"] = [Path(path).expanduser().read_text().strip()]
    if agent_key and yes("Also let the harness agent key log in (agent@28palomas-rtx3090)?"):
        a["ssh_keys"].append(AGENT_KEY)
    print("\nNetwork (wired ports always use DHCP)")
    a["ssid"] = ask("Wi-Fi name (SSID), blank = wired only", check=lambda v: len(v.encode()) <= 32,
                    hint="32 bytes at most.")
    a["wifi_password"] = a["wifi_iface"] = ""
    if a["ssid"]:
        a["wifi_password"] = ask("Wi-Fi password", check=lambda v: 8 <= len(v) <= 63,
                                 hint="Must have 8 to 63 characters.", secret=True, twice=True)
        a["wifi_iface"] = ask("Wi-Fi interface name, for example wlp4s0 (blank = find it)",
                              check=lambda v: re.fullmatch(r"[\w.-]{0,15}", v), hint="Not an interface name.")
    print("  Tailscale key: https://login.tailscale.com/admin/settings/keys (one-time use, not ephemeral)")
    a["tailscale_key"] = ask("Tailscale auth key, blank = no Tailscale", secret=True,
                             check=lambda v: not v or v.startswith("tskey-auth-"), hint="Starts with tskey-auth-")
    return a


# ---------------------------------------------------------------- disks

def run(*cmd, **kw):
    return subprocess.run([str(c) for c in cmd], check=True, **kw)


def output(*cmd):
    return run(*cmd, stdout=subprocess.PIPE).stdout


def usb_disks():
    """USB disks only: [{dev, size, name, volumes, mounts}]. Never an internal disk."""
    disks = []
    if MAC:
        for d in plistlib.loads(output("diskutil", "list", "-plist", "external", "physical"))["AllDisksAndPartitions"]:
            info = plistlib.loads(output("diskutil", "info", "-plist", d["DeviceIdentifier"]))
            if info.get("BusProtocol") != "USB" or info.get("Internal"):
                continue
            parts = d.get("Partitions", []) or [d]
            disks.append({"dev": d["DeviceIdentifier"], "size": d["Size"], "name": info.get("MediaName", "").strip(),
                          "volumes": [p.get("VolumeName") or p.get("Content") or "?" for p in parts],
                          "mounts": [p["MountPoint"] for p in parts if p.get("MountPoint")]})
        return disks
    cols = "NAME,SIZE,MODEL,TRAN,TYPE,LABEL,FSTYPE,MOUNTPOINT"
    for d in json.loads(output("lsblk", "-J", "-b", "-o", cols))["blockdevices"]:
        if d["tran"] != "usb" or d["type"] != "disk" or not int(d["size"] or 0):
            continue
        parts = d.get("children") or [d]
        disks.append({"dev": "/dev/" + d["name"], "size": int(d["size"]), "name": (d["model"] or "").strip(),
                      "volumes": [p["label"] or p["fstype"] or "?" for p in parts],
                      "mounts": [p["mountpoint"] for p in parts if p["mountpoint"]]})
    return disks


def ubuntu_version(root):
    """'26.04.1' for a stick that has a writable Ubuntu Server image, else ''."""
    try:
        text = (Path(root) / ".disk/info").read_text()
    except OSError:
        return ""
    m = re.match(r"Ubuntu-Server (\d+\.\d+(?:\.\d+)?)", text)
    needed = ("boot/grub/grub.cfg", "casper/vmlinuz", "casper/initrd", "EFI/boot/bootx64.efi", "md5sum.txt")
    ok = m and all((Path(root) / p).exists() for p in needed) and os.access(root, os.W_OK)
    return m.group(1) if ok else ""


def describe(d):
    return f"{d['dev']}  {d['size'] / 1e9:.0f} GB  {d['name'] or 'USB disk'}  contains: {', '.join(d['volumes'])}"


def choose_disk(disks):
    if not disks:
        sys.exit("No USB disk found. Plug in a stick (4 GB or more) and run this again.")
    print("\nUSB disks")
    for i, d in enumerate(disks, 1):
        version = next(filter(None, map(ubuntu_version, d["mounts"])), "")
        print(f"  {i}  {describe(d)}" + (f"  (Ubuntu Server {version})" if version else ""))
    n = ask("Which one", "1" if len(disks) == 1 else "",
            lambda v: v.isdigit() and 1 <= int(v) <= len(disks), "Enter a number from the list.")
    return disks[int(n) - 1]


def confirm_erase(d):
    if d["size"] < MIN_STICK:
        sys.exit(f"{d['dev']} is too small: it needs 4 GB or more.")
    name = d["dev"].rsplit("/", 1)[-1]
    print(f"\n  ALL DATA ON THIS DISK WILL BE LOST:\n  {describe(d)}")
    if input(f"  Type  erase {name}  to continue: ").strip() != f"erase {name}":
        sys.exit("Stopped. Nothing was changed.")


def format_stick(dev):
    """One FAT32 partition, which UEFI can start and the wizard can write to. Returns the mount point."""
    if MAC:
        run("diskutil", "eraseDisk", "FAT32", LABEL, "MBRFormat", dev, stdout=subprocess.DEVNULL)
        return Path(plistlib.loads(output("diskutil", "info", "-plist", f"{dev}s1"))["MountPoint"])
    print("  sudo is needed to format and mount the stick.")
    for p in json.loads(output("lsblk", "-J", "-o", "NAME,MOUNTPOINT", dev))["blockdevices"][0].get("children", []):
        if p["mountpoint"]:
            run("sudo", "umount", f"/dev/{p['name']}")
    run("sudo", "wipefs", "-aq", dev)
    run("sudo", "sfdisk", "-q", dev, input=b"label: dos\n,,0c,*\n")
    run("sudo", "udevadm", "settle")
    part = "/dev/" + json.loads(output("lsblk", "-J", "-o", "NAME", dev))["blockdevices"][0]["children"][0]["name"]
    run("sudo", "mkfs.vfat", "-F", "32", "-n", LABEL, part, stdout=subprocess.DEVNULL)
    mount = Path(tempfile.mkdtemp(prefix="ubuntu-usb-"))
    run("sudo", "mount", "-o", f"uid={os.getuid()},gid={os.getgid()},umask=077", part, mount)
    return mount


def remove_mac_files(root):
    """macOS adds a ._name file next to each file. Casper could take ._x.squashfs for a system image."""
    for folder, _, files in os.walk(root):
        for f in files:
            if f.startswith("._"):
                os.unlink(os.path.join(folder, f))


def eject(d, root):
    remove_mac_files(root)
    if MAC:
        run("diskutil", "eject", d["dev"], stdout=subprocess.DEVNULL)
    else:
        run("sync")
        run("sudo", "umount", root)


# ---------------------------------------------------------------- image

def fetch_text(url):
    with urllib.request.urlopen(url, timeout=30) as r:
        return r.read().decode()


def newest_lts():
    """('26.04.1', iso name, sha256) of the newest LTS server image."""
    versions = re.findall(r"^Version: (\d+\.\d+)", fetch_text(LTS_LIST), re.M)
    series = max(versions, key=lambda v: tuple(map(int, v.split("."))))
    return pick_iso(fetch_text(f"{RELEASES}/{series}/SHA256SUMS"))


def pick_iso(sums):
    found = re.findall(r"^([0-9a-f]{64}) [ *](ubuntu-([\d.]+)-live-server-amd64\.iso)$", sums, re.M)
    if not found:
        raise SystemExit("No Ubuntu Server image in the release list.")
    digest, name, version = max(found, key=lambda f: tuple(map(int, f[2].split("."))))
    return version, name, digest


def file_hash(path, algorithm):
    h = hashlib.new(algorithm)
    with open(path, "rb") as f:
        while block := f.read(4 << 20):
            h.update(block)
    return h.hexdigest()


def get_iso(version, name, digest):
    CACHE.mkdir(parents=True, exist_ok=True)
    iso, part = CACHE / name, CACHE / (name + ".part")
    if not iso.exists():
        print(f"\nDownloading {name} to {CACHE} (about 3 GB; run again to resume)")
        series = ".".join(version.split(".")[:2])
        run("curl", "-fL", "--retry", "5", "-C", "-", "-#", "-o", part, f"{RELEASES}/{series}/{name}")
        part.replace(iso)
    print("Checking the image (sha256)")
    if file_hash(iso, "sha256") != digest:
        iso.unlink()
        sys.exit("The checksum is wrong. The bad file was deleted; run this again.")
    return iso


def copy_iso(iso, root):
    """Copy the image's files to the stick. FAT32 has no symlinks; the installer does not need them."""
    print("Copying the image to the stick (some minutes)")
    if MAC:
        links = [line.split(" -> ")[0].split()[-1]
                 for line in output("tar", "-tvf", iso).decode().splitlines() if line.startswith("l")]
        skip = [arg for link in links for arg in ("--exclude", "^" + link.removeprefix("./"))]
        run("tar", "-xf", iso, "-C", root, "--no-same-owner", "--no-same-permissions", *skip)
    else:
        src = Path(tempfile.mkdtemp(prefix="ubuntu-iso-"))
        run("sudo", "mount", "-o", "loop,ro", iso, src)
        try:
            for folder, dirs, files in os.walk(src):
                dest = root / Path(folder).relative_to(src)
                dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(folder, d))]
                dest.mkdir(exist_ok=True)
                for f in files:
                    if not os.path.islink(os.path.join(folder, f)):
                        shutil.copyfile(os.path.join(folder, f), dest / f)
        finally:
            run("sudo", "umount", src)
            src.rmdir()
    run("sync")


def check_stick(root):
    print("Checking the files on the stick")
    bad = []
    for line in (root / "md5sum.txt").read_text().splitlines():
        digest, name = line.split(None, 1)
        path = root / name
        if not path.is_file() or file_hash(path, "md5") != digest:
            bad.append(name)
    if bad:
        sys.exit(f"{len(bad)} files on the stick are wrong, for example {bad[0]}. Try another stick.")


# ---------------------------------------------------------------- main

def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--iso", type=Path, help="use this Ubuntu Server ISO instead of a download")
    p.add_argument("--rebuild", action="store_true", help="make the stick again even if it has Ubuntu on it")
    p.add_argument("--no-agent-key", action="store_true", help="do not authorize the harness agent key")
    args = p.parse_args()
    if platform.system() not in ("Darwin", "Linux"):
        sys.exit("Run this on macOS or Linux.")
    if args.iso and not args.iso.is_file():
        sys.exit(f"No such file: {args.iso}")

    disk = choose_disk(usb_disks())
    root = next((Path(m) for m in disk["mounts"] if ubuntu_version(m)), None)
    newest = None if args.iso else newest_lts()
    provision = args.rebuild or root is None
    if not provision:
        have = ubuntu_version(root)
        print(f"\n  The stick has Ubuntu Server {have}.")
        if newest and tuple(map(int, newest[0].split("."))) > tuple(map(int, have.split("."))):
            provision = yes(f"{newest[0]} is newer. Erase the stick and put it on?", False)
    if provision:
        confirm_erase(disk)

    answers = ask_answers(not args.no_agent_key)     # all questions first, then no more waiting for you
    if provision:
        iso = args.iso or get_iso(*newest)
        print("Formatting the stick")
        root = format_stick(disk["dev"])
        copy_iso(iso, root)
        check_stick(root)
        if not ubuntu_version(root):
            sys.exit("That image is not Ubuntu Server for PCs (amd64). The stick is not ready.")
    write_config(root, answers)
    eject(disk, root)

    print(f"\nThe stick is ready for {answers['hostname']}, and is ejected. Start the machine from it (UEFI).")
    if answers["disk_serial"]:
        print("It ERASES the disk after 5 seconds, with no question.")
    print("Delete autoinstall.yaml from the stick after the install: it holds your passwords and keys.")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nStopped.")
    except subprocess.CalledProcessError as e:
        sys.exit(f"Failed: {' '.join(map(str, e.cmd))} (exit {e.returncode})")
