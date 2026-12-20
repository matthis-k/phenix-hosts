#!/usr/bin/env python3
"""Destructive-loopback integration test for Windows migration and VM storage.

Run as root with disposable loop devices only; never targets a real disk.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
LAYOUT = ROOT / "packages" / "elitebook-845-g9-layout.json"
MIGRATE = ROOT / "packages" / "phenix-windows-partition.py"
VMDISK = ROOT / "packages" / "phenix-vm-disk.py"


def run(command: list[str], *, check: bool = True, **kwargs):
    result = subprocess.run(command, check=False, text=True, capture_output=True, **kwargs)
    if check and result.returncode != 0:
        raise RuntimeError(
            f"command failed: {' '.join(command)}\n{result.stdout}\n{result.stderr}"
        )
    return result


def pread(path: str, offset: int, length: int) -> bytes:
    fd = os.open(path, os.O_RDONLY)
    try:
        return os.pread(fd, length, offset)
    finally:
        os.close(fd)


def pwrite(path: str, offset: int, data: bytes) -> None:
    fd = os.open(path, os.O_RDWR)
    try:
        written = os.pwrite(fd, data, offset)
        if written != len(data):
            raise RuntimeError("short pwrite")
        os.fsync(fd)
    finally:
        os.close(fd)


def flush(*devices: str) -> None:
    run(["blockdev", "--flushbufs", *devices])


def sfdisk_json(device: str) -> dict:
    result = run(["sfdisk", "--json", device])
    return json.loads(result.stdout)["partitiontable"]


def partitions_by_number(table: dict) -> dict[int, dict]:
    result = {}
    for raw in table["partitions"]:
        match = re.search(r"(\d+)$", raw["node"])
        if not match:
            raise RuntimeError(f"cannot determine partition number from {raw['node']}")
        result[int(match.group(1))] = raw
    return result


def cleanup(work: pathlib.Path, loop: str | None, mapper: str, storage_cfg: pathlib.Path) -> None:
    subprocess.run(
        [sys.executable, str(VMDISK), "--config", str(storage_cfg), "teardown"],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        ["dmsetup", "remove", mapper],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for backing in pathlib.Path("/sys/block").glob("loop*/loop/backing_file"):
        try:
            path = backing.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if str(work) in path:
            device = "/dev/" + backing.parts[3]
            subprocess.run(["losetup", "--detach", device], check=False)
    if loop:
        subprocess.run(["losetup", "--detach", loop], check=False, capture_output=True)
    shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    if os.geteuid() != 0:
        print("error: run as root with disposable loop devices", file=sys.stderr)
        return 2
    for required in ("losetup", "sfdisk", "sgdisk", "blockdev", "dmsetup", "mkfs.vfat", "partx"):
        if shutil.which(required) is None:
            print(f"error: missing required test command: {required}", file=sys.stderr)
            return 2

    work = pathlib.Path(tempfile.mkdtemp(prefix="phenix-windows-loop."))
    os.chmod(work, 0o700)
    loop = None
    mapper_name = "phenix-vm-loop-test"
    storage_cfg = work / "storage.json"
    try:
        layout = json.loads(LAYOUT.read_text(encoding="utf-8"))
        disk = layout["disk"]
        image = work / "disk.img"
        with image.open("wb") as handle:
            handle.truncate(int(disk["sector_count"]) * int(disk["sector_size"]))
        loop = run(
            ["losetup", "--find", "--show", "--sector-size", "512", str(image)]
        ).stdout.strip()
        parts = {p["number"]: p for p in layout["partitions"]}
        p1, p2 = parts[1], parts[2]
        run(
            [
                "sgdisk",
                "--clear",
                f"--disk-guid={disk['gpt_guid']}",
                "--set-alignment=1",
                f"--new=1:{p1['start_lba']}:{p1['end_lba']}",
                f"--typecode=1:{p1['type_guid']}",
                f"--partition-guid=1:{p1['partuuid'].upper()}",
                f"--new=2:{p2['start_lba']}:{p2['end_lba']}",
                f"--typecode=2:{p2['type_guid']}",
                f"--partition-guid=2:{p2['partuuid'].upper()}",
                loop,
            ]
        )
        run(["partx", "--add", "--nr", "1:2", loop], check=False)
        run(["blockdev", "--rereadpt", loop], check=False)
        run(["udevadm", "settle", "--timeout=30"])
        device1 = f"{loop}p1"
        device2 = f"{loop}p2"
        if not os.path.exists(device1) or not os.path.exists(device2):
            raise RuntimeError("loop partition nodes did not appear")
        prefix1 = hashlib.sha256(b"p1-witness").digest() * 2048
        prefix2 = hashlib.sha256(b"p2-witness").digest() * 2048
        pwrite(device1, 0, prefix1)
        pwrite(device2, 0, prefix2)
        flush(device1, device2)
        witness1 = pread(device1, 0, 65536)
        witness2 = pread(device2, 0, 65536)

        # Dry run must not change the table.
        run(
            [
                sys.executable,
                str(MIGRATE),
                "--layout",
                str(LAYOUT),
                "--device",
                loop,
                "--dry-run",
            ]
        )
        before = partitions_by_number(sfdisk_json(loop))
        if sorted(before) != [1, 2]:
            raise RuntimeError("dry run changed the partition table")

        backup = work / "backup"
        run(
            [
                sys.executable,
                str(MIGRATE),
                "--layout",
                str(LAYOUT),
                "--device",
                loop,
                "--apply",
                "--confirm",
                "MIGRATE",
                "--backup-dir",
                str(backup),
                "--state-file",
                str(work / "state.json"),
            ],
            stdin=subprocess.DEVNULL,
        )
        after = partitions_by_number(sfdisk_json(loop))
        if sorted(after) != [1, 2, 3, 4, 5]:
            raise RuntimeError("migration did not create exactly five partitions")
        for number in (1, 2):
            if after[number]["start"] != before[number]["start"] or after[number]["uuid"] != before[number]["uuid"]:
                raise RuntimeError("migration changed an existing partition")
        for number in (3, 4, 5):
            expected = parts[number]
            got = after[number]
            if (
                got["start"] != expected["start_lba"]
                or got["size"] != expected["sectors"]
                or got["type"].upper() != expected["type_guid"].upper()
                or got["uuid"].upper() != expected["partuuid"].upper()
            ):
                raise RuntimeError(f"created partition {number} does not match layout")
        if not (backup / "manifest.json").is_file() or not (backup / "gpt-primary.bin").is_file():
            raise RuntimeError("GPT metadata backup was not written")
        flush(device1, device2)
        if pread(device1, 0, 65536) != witness1 or pread(device2, 0, 65536) != witness2:
            raise RuntimeError("existing partition content changed during migration")

        cfg = {
            "name": "windows-11-loop-test",
            "mapper_name": mapper_name,
            "state_dir": str(work / "vmstate"),
            "device": loop,
            "layout": layout,
            "efi_partition": 1,
            "efi_image": str(work / "vmstate" / "efi.img"),
            "efi_image_size_bytes": int(p1["sectors"]) * int(disk["sector_size"]),
            "metadata_image": str(work / "vmstate" / "gpt-metadata.img"),
            "physical_partitions": [3, 4, 5],
            "masked_partitions": [2],
            "mask_target": "zero",
        }
        storage_cfg.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        run([sys.executable, str(VMDISK), "--config", str(storage_cfg), "plan"])
        run([sys.executable, str(VMDISK), "--config", str(storage_cfg), "prepare"])
        run([sys.executable, str(VMDISK), "--config", str(storage_cfg), "validate"])
        mapper = f"/dev/mapper/{mapper_name}"
        table = run(["dmsetup", "table", mapper_name]).stdout
        for forbidden in ("/dev/nvme", "p1 ", "p2 "):
            if forbidden in table:
                raise RuntimeError(f"mapper table contains forbidden source {forbidden!r}")
        mapped_table = partitions_by_number(sfdisk_json(mapper))
        if sorted(mapped_table) != [1, 2, 3, 4, 5]:
            raise RuntimeError("synthetic disk does not expose the expected GPT")
        for number in (1, 2, 3, 4, 5):
            if (
                mapped_table[number]["uuid"].upper() != after[number]["uuid"].upper()
                or mapped_table[number]["type"].upper() != after[number]["type"].upper()
                or mapped_table[number]["start"] != after[number]["start"]
                or mapped_table[number]["size"] != after[number]["size"]
            ):
                raise RuntimeError("synthetic GPT did not preserve physical partition identifiers")

        flush(mapper, device1, device2, f"{loop}p4")
        virtual_efi_start = pread(mapper, int(p1["start_lba"]) * 512, 512)
        if virtual_efi_start[82:90] != b"FAT32   " or virtual_efi_start == pread(device1, 0, 512):
            raise RuntimeError("mapped ESP is not the isolated virtual FAT image")
        if pread(mapper, int(p2["start_lba"]) * 512, 512) != b"\x00" * 512:
            raise RuntimeError("masked Linux partition is readable")
        pwrite(mapper, int(p2["start_lba"]) * 512, b"X" * 512)
        pwrite(mapper, int(p2["start_lba"]) * 512 + 4096, b"Y" * 512)
        pwrite(mapper, int(p1["start_lba"]) * 512, b"Z" * 512)
        pwrite(mapper, int(parts[4]["start_lba"]) * 512, b"P" * 512)
        flush(mapper, device1, device2, f"{loop}p4")
        if pread(device1, 0, 65536) != witness1 or pread(device2, 0, 65536) != witness2:
            raise RuntimeError("guest writes reached an existing partition")
        if pread(f"{loop}p4", 0, 512) != b"P" * 512:
            raise RuntimeError("guest writes did not reach the physical Windows data partition")
        if pread(f"{loop}p1", 0, 512) == b"Z" * 512:
            raise RuntimeError("virtual EFI write leaked to the physical ESP")
        run([sys.executable, str(VMDISK), "--config", str(storage_cfg), "check-metadata"])
        run([sys.executable, str(VMDISK), "--config", str(storage_cfg), "teardown"])
        if os.path.exists(mapper):
            raise RuntimeError("device-mapper device remained after teardown")

        run(
            [
                sys.executable,
                str(MIGRATE),
                "--layout",
                str(LAYOUT),
                "--device",
                loop,
                "--restore",
                str(backup),
                "--confirm",
                "RESTORE",
            ]
        )
        restored = partitions_by_number(sfdisk_json(loop))
        if sorted(restored) != [1, 2]:
            raise RuntimeError("restore did not return the table to the original two partitions")
        flush(device1, device2)
        if pread(device1, 0, 65536) != witness1 or pread(device2, 0, 65536) != witness2:
            raise RuntimeError("restore changed existing partition content")

        print("PASS: Windows migration backup/restore and isolated device-mapper storage")
        return 0
    finally:
        cleanup(work, loop, mapper_name, storage_cfg)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print(f"FAIL: {error}", file=sys.stderr)
        raise
