#!/usr/bin/env python3
"""Guarded, non-destructive creation of the physical Windows partitions.

Only GPT entries for partitions marked ``create`` are added, and only when the
expected existing partitions and the exact unallocated window are present.  The
existing partition table is copied to a verified metadata backup before any
write.  No filesystem is formatted and no existing partition is changed.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import pathlib
import shutil
import sys
import uuid

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import phenix_windows_common as common  # noqa: E402


EFI_BOOT_ORDER_GUID = "8be4df61-93ca-11d2-aa0d-00e098032b8c"
CONTENT_WITNESS_BYTES = 64 * 1024


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Create the EliteBook Windows partitions inside the existing unallocated space"
    )
    parser.add_argument(
        "--layout",
        default=os.environ.get("PHENIX_WINDOWS_LAYOUT"),
        help="partition layout JSON (default: PHENIX_WINDOWS_LAYOUT)",
    )
    parser.add_argument("--device", help="override the disk device (identified by GUID and layout)")
    parser.add_argument("--backup-dir", help="directory for the GPT metadata backup")
    parser.add_argument(
        "--state-file",
        default="/var/lib/phenix/windows-11-partitions.json",
        help="JSON record written after a successful migration",
    )
    parser.add_argument("--dry-run", action="store_true", help="verify and show the plan without writing")
    parser.add_argument("--apply", action="store_true", help="modify the partition table")
    parser.add_argument(
        "--confirm",
        help="explicit confirmation phrase: MIGRATE to apply or RESTORE to restore",
    )
    parser.add_argument("--restore", metavar="BACKUP_DIR", help="restore a previous GPT metadata backup")
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="verify the disk and current layout without writing",
    )
    return parser.parse_args()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_sectors(device: str, offset_sector: int, sector_count: int, sector_size: int) -> bytes:
    fd = os.open(device, os.O_RDONLY)
    try:
        return common._pread_exact(fd, offset_sector * sector_size, sector_count * sector_size)
    finally:
        os.close(fd)


def write_sectors(device: str, offset_sector: int, data: bytes, sector_size: int) -> None:
    fd = os.open(device, os.O_RDWR)
    try:
        os.pwrite(fd, data, offset_sector * sector_size)
        os.fsync(fd)
    finally:
        os.close(fd)


def efivar_path(name: str) -> pathlib.Path | None:
    root = pathlib.Path("/sys/firmware/efi/efivars")
    if not root.is_dir():
        return None
    matches = sorted(root.glob(f"{name}-{EFI_BOOT_ORDER_GUID}"))
    return matches[0] if matches else None


def efivar_fingerprint() -> dict[str, str]:
    result: dict[str, str] = {}
    for name in ("BootOrder", "BootCurrent", "Boot0001", "Boot0002", "Boot0004"):
        path = efivar_path(name)
        if path and path.exists():
            result[name] = sha256_file(path)
    return result


def content_witness(device: str, table: dict, numbers: list[int], sector_size: int) -> dict[str, str]:
    witness: dict[str, str] = {}
    for number in numbers:
        partition = table["partitions"][number]
        size = min(CONTENT_WITNESS_BYTES, partition["size"] * sector_size)
        data = read_sectors(device, partition["start"], size // sector_size, sector_size)
        witness[str(number)] = sha256_bytes(data)
    return witness


def detect_filesystem_signature(device: str, start_lba: int, sector_size: int) -> str | None:
    data = read_sectors(device, start_lba, 2048, sector_size)  # 1 MiB
    if data.startswith(b"LUKS\xba\xbe"):
        return "LUKS"
    if len(data) > 0x438 + 2 and data[0x438:0x43A] == b"\x53\xef":
        return "ext2/3/4"
    if len(data) > 0x10040 + 8 and data[0x10040:0x10048] == b"_BHRfS_M":
        return "btrfs"
    if data[3:11] == b"NTFS    ":
        return "NTFS"
    if data[:4] == b"XFSB":
        return "XFS"
    if len(data) > 90 and data[82:90] == b"FAT32   ":
        return "FAT32"
    return None


def verify_before(
    layout: dict,
    device: str,
    *,
    allow_migrated: bool,
) -> tuple[dict, list[dict], bool]:
    disk = layout["disk"]
    sector_size = int(disk["sector_size"])
    sector_count = int(disk["sector_count"])
    table_raw = common.sfdisk_table(device)
    table = common.normalize_sfdisk(table_raw)
    if table["id"] != common.norm_uuid(disk["gpt_guid"]):
        raise common.ToolError(
            f"disk GUID mismatch: expected {disk['gpt_guid']}, found {table['id']}"
        )
    if table["lastlba"] != int(disk["last_usable_lba"]):
        raise common.ToolError(
            f"last usable LBA mismatch: expected {disk['last_usable_lba']}, found {table['lastlba']}"
        )
    size_sectors = int(common.run(["blockdev", "--getsz", device], text=True).stdout.strip())
    if size_sectors != sector_count:
        raise common.ToolError(
            f"device size mismatch: expected {sector_count} sectors, found {size_sectors}"
        )

    expected = common.expected_partition_map(layout)
    # Determine existing/created from the layout's create flag rather than names.
    existing_numbers = sorted(
        int(p["number"]) for p in layout["partitions"] if not p.get("create", False)
    )
    created_numbers = sorted(
        int(p["number"]) for p in layout["partitions"] if p.get("create", False)
    )
    if not created_numbers:
        raise common.ToolError("layout declares no Windows partitions to create")

    present = set(table["partitions"])
    common.compare_partition_geometry(table["partitions"], expected, numbers=existing_numbers)

    created_present = [number for number in created_numbers if number in present]
    if created_present and len(created_present) == len(created_numbers):
        common.compare_partition_geometry(
            table["partitions"], expected, numbers=created_numbers, check_names=True
        )
        if set(present) != set(expected):
            extra = sorted(set(present) - set(expected))
            raise common.ToolError(f"unexpected extra partitions present: {extra}")
        if not allow_migrated:
            raise common.ToolError("Windows partitions already exist with the expected layout")
        return table, [], True
    if created_present:
        raise common.ToolError(
            f"partial Windows partition set already present: {created_present}; refusing to continue"
        )
    if set(present) != set(existing_numbers):
        extra = sorted(set(present) - set(existing_numbers))
        raise common.ToolError(
            f"unexpected partitions exist outside the expected existing set: {extra}"
        )

    for partition in layout["partitions"]:
        if not partition.get("create", False):
            continue
        signature = detect_filesystem_signature(device, int(partition["start_lba"]), sector_size)
        if signature:
            raise common.ToolError(
                f"unallocated target partition {partition['number']} starts with a {signature} signature"
            )
    return table, created_numbers, False


def make_backup(
    layout: dict,
    device: str,
    table: dict,
    backup_dir: pathlib.Path,
) -> dict:
    disk = layout["disk"]
    sector_size = int(disk["sector_size"])
    sector_count = int(disk["sector_count"])
    backup_dir.mkdir(parents=True, exist_ok=False, mode=0o700)
    primary = read_sectors(device, 0, 34, sector_size)
    backup = read_sectors(device, sector_count - 33, 33, sector_size)
    primary_path = backup_dir / "gpt-primary.bin"
    backup_path = backup_dir / "gpt-backup.bin"
    primary_path.write_bytes(primary)
    backup_path.write_bytes(backup)
    os.chmod(primary_path, 0o600)
    os.chmod(backup_path, 0o600)

    sfdisk_dump = common.run(["sfdisk", "-d", device], text=True).stdout
    (backup_dir / "sfdisk.dump").write_text(sfdisk_dump, encoding="utf-8")
    sfdisk_json = common.run(["sfdisk", "--json", device], text=True).stdout
    (backup_dir / "partitiontable.json").write_text(sfdisk_json, encoding="utf-8")

    # Read back the backup before allowing any modification.
    if primary_path.read_bytes() != primary or backup_path.read_bytes() != backup:
        raise common.ToolError("GPT backup readback verification failed")
    os.sync()

    existing_numbers = sorted(
        int(p["number"]) for p in layout["partitions"] if not p.get("create", False)
    )
    manifest = {
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "device": device,
        "disk_guid": disk["gpt_guid"],
        "sector_size": sector_size,
        "sector_count": sector_count,
        "partitiontable": table,
        "files": {
            "gpt-primary.bin": sha256_bytes(primary),
            "gpt-backup.bin": sha256_bytes(backup),
            "sfdisk.dump": sha256_file(backup_dir / "sfdisk.dump"),
            "partitiontable.json": sha256_file(backup_dir / "partitiontable.json"),
        },
        "existing_content_witness": content_witness(
            device, table, existing_numbers, sector_size
        ),
        "efivars": efivar_fingerprint(),
    }
    common.write_json(backup_dir / "manifest.json", manifest)
    directory_fd = os.open(backup_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    return manifest


def restore_backup(layout: dict, device: str, backup_dir: pathlib.Path) -> None:
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.exists():
        raise common.ToolError(f"backup manifest not found: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if common.norm_uuid(manifest.get("disk_guid")) != common.norm_uuid(layout["disk"]["gpt_guid"]):
        raise common.ToolError("backup belongs to a different disk GUID")
    sector_size = int(layout["disk"]["sector_size"])
    sector_count = int(layout["disk"]["sector_count"])
    primary = (backup_dir / "gpt-primary.bin").read_bytes()
    backup = (backup_dir / "gpt-backup.bin").read_bytes()
    if len(primary) != 34 * sector_size or len(backup) != 33 * sector_size:
        raise common.ToolError("backup GPT files have unexpected sizes")
    if sha256_bytes(primary) != manifest["files"]["gpt-primary.bin"]:
        raise common.ToolError("primary GPT backup checksum mismatch")
    if sha256_bytes(backup) != manifest["files"]["gpt-backup.bin"]:
        raise common.ToolError("backup GPT checksum mismatch")
    write_sectors(device, 0, primary, sector_size)
    write_sectors(device, sector_count - 33, backup, sector_size)
    common.run(["partx", "-u", device], check=False)
    common.run(["blockdev", "--rereadpt", device], check=False)
    common.ensure_udev_settled()


def apply_layout(layout: dict, device: str) -> None:
    command = ["sgdisk", "--set-alignment=1"]
    for partition in sorted(layout["partitions"], key=lambda item: int(item["number"])):
        if not partition.get("create", False):
            continue
        number = int(partition["number"])
        start = int(partition["start_lba"])
        end = int(partition["end_lba"])
        attrs = list(partition.get("attributes", []))
        command += [
            f"--new={number}:{start}:{end}",
            f"--typecode={number}:{partition['type_guid']}",
            f"--partition-guid={number}:{partition['partuuid']}",
            f"--change-name={number}:{partition['label']}",
            f"--attributes={number}:=:0",
        ]
        for bit in attrs:
            command.append(f"--attributes={number}:set:{int(bit)}")
    command.append(device)
    common.run(command)
    # Add the new entries without requiring a reboot when the kernel permits it.
    first = min(int(p["number"]) for p in layout["partitions"] if p.get("create", False))
    last = max(int(p["number"]) for p in layout["partitions"] if p.get("create", False))
    common.run(["partx", "--add", "--nr", f"{first}:{last}", device], check=False)
    common.run(["blockdev", "--rereadpt", device], check=False)
    common.ensure_udev_settled()


def main() -> int:
    args = parse_args()
    if not args.layout:
        common.fail("--layout or PHENIX_WINDOWS_LAYOUT is required")
    layout = common.load_json(args.layout)
    common.validate_layout(layout)
    device = args.device or layout["disk"]["by_id"]
    if not os.path.exists(device):
        common.fail(f"disk device does not exist: {device}")
    common.require_root("partition verification and migration")

    if args.dry_run and args.apply:
        common.fail("--dry-run and --apply cannot be used together")
    apply_requested = args.apply and not args.dry_run

    if args.restore:
        if args.confirm != "RESTORE":
            common.fail("restoring a GPT backup requires --confirm RESTORE")
        restore_backup(layout, device, pathlib.Path(args.restore))
        print(f"restored GPT metadata for {device} from {args.restore}")
        return 0

    table, created_numbers, already = verify_before(
        layout, device, allow_migrated=args.verify_only or not apply_requested
    )
    if already:
        print(f"{device} already contains the expected Windows partitions")
        return 0
    if args.verify_only:
        print(
            f"{device} matches the expected pre-migration layout; "
            f"partitions {created_numbers} are free to create"
        )
        return 0

    print(f"disk: {device}")
    print(f"disk GUID: {layout['disk']['gpt_guid']}")
    print(f"layout: {args.layout}")
    for partition in sorted(layout["partitions"], key=lambda item: int(item["number"])):
        if not partition.get("create", False):
            continue
        print(
            "create p{number}: {start}..{end} ({sectors} sectors, {gib:.2f} GiB) "
            "type={type_guid} uuid={partuuid} label={label!r} attrs={attributes}".format(
                number=partition["number"],
                start=partition["start_lba"],
                end=partition["end_lba"],
                sectors=partition["sectors"],
                gib=partition["sectors"] * layout["disk"]["sector_size"] / 1024**3,
                type_guid=partition["type_guid"],
                partuuid=partition["partuuid"],
                label=partition["label"],
                attributes=partition.get("attributes", []),
            )
        )
    print("existing partitions 1 and 2 remain untouched; no filesystem is formatted")

    if not apply_requested:
        print("dry run only; pass --apply --confirm MIGRATE to modify the GPT")
        return 0
    if args.confirm != "MIGRATE":
        common.fail("modifying the partition table requires --confirm MIGRATE")
    if sys.stdin.isatty():
        answer = input(f"Type MIGRATE to modify the GPT of {device}: ")
        if answer.strip() != "MIGRATE":
            common.fail("confirmation did not match; nothing was changed")

    backup_dir = (
        pathlib.Path(args.backup_dir)
        if args.backup_dir
        else pathlib.Path("/var/lib/phenix/windows-migration")
        / dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    )
    manifest = make_backup(layout, device, table, backup_dir)
    apply_layout(layout, device)

    after_raw = common.sfdisk_table(device)
    after = common.normalize_sfdisk(after_raw)
    expected = common.expected_partition_map(layout)
    existing_numbers = sorted(
        int(p["number"]) for p in layout["partitions"] if not p.get("create", False)
    )
    created_numbers = sorted(
        int(p["number"]) for p in layout["partitions"] if p.get("create", False)
    )
    common.compare_partition_geometry(after["partitions"], expected, numbers=existing_numbers)
    common.compare_partition_geometry(
        after["partitions"], expected, numbers=created_numbers, check_names=True
    )
    if set(after["partitions"]) != set(expected):
        raise common.ToolError(
            f"unexpected partition set after migration: {sorted(after['partitions'])}"
        )

    gpt = common.read_gpt_from_path(
        device,
        int(layout["disk"]["sector_size"]),
        int(layout["disk"]["sector_count"]),
    )
    if common.norm_uuid(gpt["disk_guid"]) != common.norm_uuid(layout["disk"]["gpt_guid"]):
        raise common.ToolError("disk GUID changed during migration")

    # Prove the existing Linux/EFI partition bytes were not written.
    before_witness = manifest["existing_content_witness"]
    after_witness = content_witness(
        device, after, existing_numbers, int(layout["disk"]["sector_size"])
    )
    if before_witness != after_witness:
        raise common.ToolError("existing partition content witnesses changed; investigate immediately")

    efivars_after = efivar_fingerprint()
    if manifest["efivars"] != efivars_after:
        raise common.ToolError("UEFI boot variables changed during migration; investigate immediately")

    state = {
        "device": device,
        "disk_guid": layout["disk"]["gpt_guid"],
        "backup_dir": str(backup_dir),
        "manifest": str(backup_dir / "manifest.json"),
        "partitions": {
            str(number): after["partitions"][number] for number in created_numbers
        },
        "applied_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    state_path = pathlib.Path(args.state_file)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    common.write_json(state_path, state)

    missing_nodes = []
    for number in created_numbers:
        node = after["partitions"][number]["node"]
        if not node or not os.path.exists(node):
            missing_nodes.append(number)
    print(f"backup written to {backup_dir}")
    print(f"state recorded in {state_path}")
    if missing_nodes:
        print(
            f"note: kernel partition nodes for {missing_nodes} are not visible yet; "
            "reboot before starting the VM"
        )
    else:
        print(f"Windows partitions created and visible: {created_numbers}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except common.ToolError as error:
        common.fail(str(error))
