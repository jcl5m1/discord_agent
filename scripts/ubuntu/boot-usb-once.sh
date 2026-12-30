#!/bin/bash
# Boot the Ubuntu stick from make-autoinstall-usb.py once, on the next restart only.
# For a UEFI machine that runs Linux and has no keyboard. The stick can erase the disk.
#
#   sudo bash boot-usb-once.sh
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run with sudo"; exit 1; }
part=$(readlink -f /dev/disk/by-label/UBUNTU-SERV)
disk=/dev/$(lsblk -no PKNAME "$part" | head -1)
[ "$(lsblk -dno TRAN "$disk" | tr -d ' ')" = usb ] || { echo "$disk is not a USB stick"; exit 1; }
find_entry() { efibootmgr | sed -n 's/^Boot\([0-9A-Fa-f]\{4\}\)\*\{0,1\} UBUNTU-USB-INSTALL.*/\1/p' | tail -1; }
[ -n "$(find_entry)" ] || efibootmgr -C -d "$disk" -p 1 -L UBUNTU-USB-INSTALL -l '\EFI\boot\bootx64.efi' >/dev/null
n=$(find_entry); [ -n "$n" ] || { echo "Could not create the USB boot entry"; exit 1; }
efibootmgr -n "$n" >/dev/null
efibootmgr -v | grep -E "BootNext|$n"
efibootmgr | grep -q "^BootNext: $n" || { echo "BootNext was not set; not restarting"; exit 1; }
echo "Restarting into the USB stick..."; sync; sleep 3; systemctl reboot
