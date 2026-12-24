#!/usr/bin/python3 -I
"""Find the archive volume, format it only if it is certainly new, and mount it at /srv/archival. Safe to repeat.

Run by bootstrap.sh. host_core.decide_volume holds the rules.
"""
import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import host_core  # noqa: E402

MOUNT = Path("/srv/archival")
MARKER = MOUNT / ".archival-volume.json"
UNIT = Path("/etc/systemd/system/srv-archival.mount")
USED = Path("/etc/archival/volume-in-use")   # the volume that this instance has mounted before. It is never formatted again.


def run(*command, accept=(0,)):
    done = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if done.returncode not in accept:
        raise host_core.Refused(f"{command[0]} failed: {done.stderr.strip() or done.returncode}")
    return done.stdout


def lsblk(device):
    return json.loads(run("lsblk", "--json", "--bytes", "--output", "NAME,PATH,TYPE,SERIAL,SIZE,MOUNTPOINTS", device))["blockdevices"][0]


def looks_blank(device, size):
    """New EBS volumes hold zeros or random filler. Reads only."""
    with open(device, "rb") as stream:
        for offset, length in host_core.volume_samples(size):
            stream.seek(offset)
            if not host_core.never_written(stream.read(length)):
                return False
    return True


def collect_facts(device, expected_serial):
    disk = lsblk(device)
    # Without --no-act nothing would change either: wipefs only erases with --all or --offset.
    signatures = run("wipefs", "--no-act", "--noheadings", "--output", "TYPE", device).split()
    # By device number, because Ubuntu's AWS images can report the source of / as /dev/root, which does not exist.
    number = os.stat("/").st_dev
    root = os.path.realpath(f"/dev/block/{os.major(number)}:{os.minor(number)}")
    system_disk = run("lsblk", "--noheadings", "--output", "PKNAME", root).split()
    return {
        "serial": disk["serial"], "expected_serial": expected_serial, "type": disk["type"],
        "children": [child["name"] for child in disk.get("children") or []],
        "mounted_at": [point for point in disk.get("mountpoints") or [] if point],
        "is_system_disk": device == root or disk["name"] in system_disk,
        "signatures": signatures,
        "label": run("blkid", "--probe", "--match-tag", "LABEL", "--output", "value", device, accept=(0, 2)).strip(),
        "looks_blank": not signatures and looks_blank(device, int(disk["size"])),
    }


def mount(device):
    uuid = run("blkid", "--probe", "--match-tag", "UUID", "--output", "value", device).strip()
    if not uuid:
        raise host_core.Refused("the file system has no UUID")
    MOUNT.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Without the volume, nothing can be written here by mistake.
    run("chattr", "+i", str(MOUNT))
    UNIT.write_text(f"""[Unit]
Description=Archive volume
[Mount]
What=/dev/disk/by-uuid/{uuid}
Where={MOUNT}
Type=ext4
Options=noatime,nodev,nosuid,noexec
[Install]
WantedBy=multi-user.target
""")
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", "--now", "srv-archival.mount")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--volume-id", required=True)
    parser.add_argument("--may-initialize", choices=("yes", "no"), required=True)
    args = parser.parse_args()
    may_initialize = args.may_initialize == "yes" and not (USED.exists() and USED.read_text().strip() == args.volume_id)

    # EBS reports the volume ID as the serial number. Names such as /dev/nvme1n1 can change at every boot.
    serial = args.volume_id.replace("-", "")
    link = Path(f"/dev/disk/by-id/nvme-Amazon_Elastic_Block_Store_{serial}")
    for _ in range(30):
        if link.exists():
            break
        time.sleep(2)
    else:
        raise host_core.Refused(f"volume {args.volume_id} is not attached to this instance")
    device = os.path.realpath(link)

    facts = collect_facts(device, serial)
    if facts["mounted_at"] == [str(MOUNT)] and facts["serial"] == serial:
        print(f"{args.volume_id} is already mounted")
    else:
        action = host_core.decide_volume(facts, may_initialize)
        if action == "initialize":
            print(f"formatting the new, blank volume {args.volume_id}")
            run("mkfs.ext4", "-q", "-L", host_core.VOLUME_LABEL, "-m", "1", device)
        mount(device)

    if run("findmnt", "--noheadings", "--output", "SOURCE", "--mountpoint", str(MOUNT)).strip() != device:
        raise host_core.Refused(f"something other than {args.volume_id} is mounted at {MOUNT}")
    marker = MARKER.read_text() if MARKER.exists() else None
    if host_core.check_marker(marker, os.listdir(MOUNT), may_initialize) == "write":
        MARKER.write_text(json.dumps({"purpose": host_core.VOLUME_LABEL, "volume_id": args.volume_id,
                                      "initialized_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}) + "\n")
    USED.write_text(args.volume_id + "\n")
    # Uses the added space after ./infra provision --update made the volume larger. Does nothing otherwise.
    run("resize2fs", device)
    print(f"{args.volume_id} is ready at {MOUNT}")


if __name__ == "__main__":
    try:
        main()
    except host_core.Refused as problem:
        sys.exit(f"data volume: {problem}")
