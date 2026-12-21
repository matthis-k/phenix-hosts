"""Shared helpers for the Phenix Windows physical-partition tooling.

The helpers are intentionally dependency-light so the same code can run from a
Nix build, from a root shell on the installer image and from loopback tests.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import struct
import subprocess
import sys
import uuid
import zlib
from typing import Any


class ToolError(RuntimeError):
    """A user-facing safety or validation failure."""


def fail(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(2)


def run(
    command: list[str],
    *,
    check: bool = True,
    capture: bool = True,
    text: bool = True,
    input_data: str | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(
            command,
            check=False,
            capture_output=capture,
            text=text,
            input=input_data,
            env=env,
        )
    except FileNotFoundError as error:
        raise ToolError(f"required command not found: {command[0]}") from error
    if check and result.returncode != 0:
        stdout = result.stdout if capture else ""
        stderr = result.stderr if capture else ""
        detail = "\n".join(part for part in (stdout, stderr) if part).strip()
        raise ToolError(
            f"command failed ({result.returncode}): {' '.join(command)}"
            + (f"\n{detail}" if detail else "")
        )
    return result


def norm_uuid(value: str | None) -> str | None:
    if value is None:
        return None
    return value.strip().upper()


def norm_name(value: str | None) -> str:
    return (value or "").strip()


def load_json(path: str) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def write_json(path: pathlib.Path, payload: Any) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def validate_layout(layout: dict[str, Any], *, require_windows: bool = True) -> None:
    disk = layout.get("disk")
    if not isinstance(disk, dict):
        raise ToolError("layout is missing the disk definition")
    for field in (
        "device",
        "by_id",
        "sector_size",
        "sector_count",
        "last_usable_lba",
        "gpt_guid",
    ):
        if field not in disk:
            raise ToolError(f"layout disk is missing {field}")
    if int(disk["sector_size"]) != 512:
        raise ToolError("layout must use 512-byte sectors for device-mapper geometry")
    if not re.fullmatch(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", disk["gpt_guid"]):
        raise ToolError("layout disk gpt_guid is not a GUID")
    sector_count = int(disk["sector_count"])
    last_usable = int(disk["last_usable_lba"])
    if last_usable != sector_count - 34:
        raise ToolError("layout last_usable_lba does not match a primary+backup GPT layout")

    partitions = layout.get("partitions")
    if not isinstance(partitions, list) or not partitions:
        raise ToolError("layout is missing partitions")
    numbers: set[int] = set()
    raw: list[dict[str, Any]] = []
    for partition in partitions:
        number = int(partition["number"])
        if number in numbers:
            raise ToolError(f"duplicate partition number {number}")
        numbers.add(number)
        start = int(partition["start_lba"])
        sectors = int(partition["sectors"])
        end = int(partition["end_lba"])
        if sectors <= 0 or start < 34 or end < start:
            raise ToolError(f"partition {number} has invalid sector bounds")
        if start + sectors - 1 != end:
            raise ToolError(f"partition {number} end_lba is inconsistent with start and size")
        if end > last_usable:
            raise ToolError(f"partition {number} ends beyond the last usable LBA")
        if start % 2048 != 0:
            raise ToolError(f"partition {number} is not 1 MiB aligned")
        for field in ("type_guid", "partuuid"):
            value = partition.get(field)
            if not isinstance(value, str) or not re.fullmatch(
                r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value
            ):
                raise ToolError(f"partition {number} has invalid {field}")
        attributes = partition.get("attributes", [])
        if not isinstance(attributes, list) or any(
            not isinstance(bit, int) or bit < 0 or bit > 63 for bit in attributes
        ):
            raise ToolError(f"partition {number} has invalid GPT attributes")
        raw.append(partition)

    if sorted(numbers) != list(range(1, len(numbers) + 1)):
        raise ToolError("partition numbers must be contiguous starting at 1")
    raw.sort(key=lambda item: int(item["number"]))
    previous_end = 33
    for partition in raw:
        start = int(partition["start_lba"])
        if start <= previous_end:
            raise ToolError(
                f"partition {partition['number']} overlaps or precedes partition data ending at LBA {previous_end}"
            )
        previous_end = int(partition["end_lba"])

    existing = [p for p in raw if not p.get("create", False)]
    created = [p for p in raw if p.get("create", False)]
    if require_windows and not created:
        raise ToolError("layout does not declare any created Windows partitions")
    if existing:
        existing_end = max(int(p["end_lba"]) for p in existing)
        if any(int(p["start_lba"]) <= existing_end for p in created):
            raise ToolError("created partitions must stay entirely after existing partitions")
    if created:
        created_sorted = sorted(created, key=lambda item: int(item["start_lba"]))
        for left, right in zip(created_sorted, created_sorted[1:]):
            if int(left["end_lba"]) + 1 != int(right["start_lba"]):
                raise ToolError("created partitions must be adjacent to avoid unaccounted sectors")


def sfdisk_table(device: str) -> dict[str, Any]:
    result = run(["sfdisk", "--json", device])
    try:
        table = json.loads(result.stdout)["partitiontable"]
    except (ValueError, KeyError) as error:
        raise ToolError(f"could not parse sfdisk output for {device}: {error}") from error
    if table.get("label") != "gpt":
        raise ToolError(f"{device} is not a GPT disk")
    if int(table.get("sectorsize", -1)) != 512:
        raise ToolError(f"{device} does not use 512-byte logical sectors")
    return table


def normalize_sfdisk(table: dict[str, Any]) -> dict[str, Any]:
    partitions: dict[int, dict[str, Any]] = {}
    for raw in table.get("partitions", []):
        node = raw.get("node") or ""
        match = re.search(r"(\d+)$", node)
        if match:
            number = int(match.group(1))
        else:
            number = len(partitions) + 1
        partitions[number] = {
            "number": number,
            "node": node,
            "start": int(raw["start"]),
            "size": int(raw["size"]),
            "end": int(raw["start"]) + int(raw["size"]) - 1,
            "type": norm_uuid(raw.get("type")),
            "uuid": norm_uuid(raw.get("uuid")),
            "name": norm_name(raw.get("name")),
        }
    return {
        "label": table.get("label"),
        "id": norm_uuid(table.get("id")),
        "device": table.get("device"),
        "firstlba": int(table.get("firstlba", 0)),
        "lastlba": int(table.get("lastlba", 0)),
        "sectorsize": int(table.get("sectorsize", 0)),
        "partitions": partitions,
    }


def expected_partition_map(layout: dict[str, Any]) -> dict[int, dict[str, Any]]:
    expected: dict[int, dict[str, Any]] = {}
    for partition in layout["partitions"]:
        number = int(partition["number"])
        expected[number] = {
            "number": number,
            "start": int(partition["start_lba"]),
            "size": int(partition["sectors"]),
            "end": int(partition["end_lba"]),
            "type": norm_uuid(partition["type_guid"]),
            "uuid": norm_uuid(partition["partuuid"]),
            "name": norm_name(partition.get("label")),
            "attributes": list(partition.get("attributes", [])),
        }
    return expected


def compare_partition_geometry(
    actual: dict[int, dict[str, Any]],
    expected: dict[int, dict[str, Any]],
    *,
    numbers: list[int] | None = None,
    check_names: bool = False,
) -> None:
    for number in numbers if numbers is not None else sorted(expected):
        want = expected[number]
        got = actual.get(number)
        if got is None:
            raise ToolError(f"partition {number} is missing")
        for field in ("start", "size", "end", "type", "uuid"):
            if got[field] != want[field]:
                raise ToolError(
                    f"partition {number} {field} mismatch: expected {want[field]!r}, got {got[field]!r}"
                )
        if check_names and got["name"] != want["name"]:
            raise ToolError(
                f"partition {number} name mismatch: expected {want['name']!r}, got {got['name']!r}"
            )


def _pread_exact(fd: int, offset: int, length: int) -> bytes:
    chunks: list[bytes] = []
    remaining = length
    position = offset
    while remaining > 0:
        chunk = os.pread(fd, remaining, position)
        if not chunk:
            raise ToolError(f"short read at byte offset {position}")
        chunks.append(chunk)
        position += len(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _parse_gpt_header(header: bytes, sector_size: int) -> dict[str, Any]:
    if len(header) < 92:
        raise ToolError("GPT header is too short")
    (
        signature,
        revision,
        header_size,
        header_crc,
        reserved,
        current_lba,
        backup_lba,
        first_usable_lba,
        last_usable_lba,
        disk_guid_raw,
        entries_lba,
        entry_count,
        entry_size,
        entries_crc,
    ) = struct.unpack_from("<8sIIIIQQQQ16sQIII", header, 0)
    if signature != b"EFI PART":
        raise ToolError("invalid GPT signature")
    if header_size < 92 or header_size > sector_size or header_size > len(header):
        raise ToolError("invalid GPT header size")
    header_copy = bytearray(header[:header_size])
    header_copy[16:20] = b"\x00\x00\x00\x00"
    if zlib.crc32(header_copy) & 0xFFFFFFFF != header_crc:
        raise ToolError("GPT header CRC mismatch")
    if entry_size < 128 or entry_size % 8 != 0 or entry_count == 0:
        raise ToolError("unsupported GPT entry geometry")
    return {
        "revision": revision,
        "header_size": header_size,
        "current_lba": current_lba,
        "backup_lba": backup_lba,
        "first_usable_lba": first_usable_lba,
        "last_usable_lba": last_usable_lba,
        "disk_guid": str(uuid.UUID(bytes_le=disk_guid_raw)),
        "entries_lba": entries_lba,
        "entry_count": entry_count,
        "entry_size": entry_size,
        "entries_crc": entries_crc,
    }


def _parse_gpt_entries(blob: bytes, header: dict[str, Any]) -> dict[int, dict[str, Any]]:
    if zlib.crc32(blob) & 0xFFFFFFFF != header["entries_crc"]:
        raise ToolError("GPT partition entry array CRC mismatch")
    partitions: dict[int, dict[str, Any]] = {}
    entry_size = header["entry_size"]
    for index in range(header["entry_count"]):
        raw = blob[index * entry_size : (index + 1) * entry_size]
        type_guid_raw, unique_raw, first_lba, last_lba, attributes, name_raw = struct.unpack_from(
            "<16s16sQQQ72s", raw, 0
        )
        if type_guid_raw == b"\x00" * 16:
            continue
        partitions[index + 1] = {
            "number": index + 1,
            "type": str(uuid.UUID(bytes_le=type_guid_raw)).upper(),
            "uuid": str(uuid.UUID(bytes_le=unique_raw)).upper(),
            "start": first_lba,
            "end": last_lba,
            "size": last_lba - first_lba + 1,
            "attributes": attributes,
            "name": name_raw.decode("utf-16-le", errors="replace").split("\x00", 1)[0],
        }
    return partitions


def read_gpt_from_fd(fd: int, sector_size: int, sector_count: int) -> dict[str, Any]:
    primary_header = _parse_gpt_header(
        _pread_exact(fd, sector_size, max(512, sector_size)), sector_size
    )
    if primary_header["current_lba"] != 1:
        raise ToolError("primary GPT header is not at LBA 1")
    if primary_header["last_usable_lba"] != sector_count - 34:
        raise ToolError("GPT last usable LBA does not match the disk size")
    primary_entries_len = primary_header["entry_count"] * primary_header["entry_size"]
    primary_entries = _pread_exact(
        fd,
        primary_header["entries_lba"] * sector_size,
        primary_entries_len,
    )
    primary_partitions = _parse_gpt_entries(primary_entries, primary_header)

    backup_header_raw = _pread_exact(
        fd, (sector_count - 1) * sector_size, max(512, sector_size)
    )
    backup_header = _parse_gpt_header(backup_header_raw, sector_size)
    if backup_header["current_lba"] != sector_count - 1:
        raise ToolError("backup GPT header is not at the last LBA")
    backup_entries = _pread_exact(
        fd,
        backup_header["entries_lba"] * sector_size,
        backup_header["entry_count"] * backup_header["entry_size"],
    )
    backup_partitions = _parse_gpt_entries(backup_entries, backup_header)
    if primary_header["disk_guid"] != backup_header["disk_guid"]:
        raise ToolError("primary and backup GPT disk GUIDs differ")
    if primary_partitions != backup_partitions:
        raise ToolError("primary and backup GPT partition arrays differ")
    return {
        "disk_guid": primary_header["disk_guid"],
        "sector_size": sector_size,
        "sector_count": sector_count,
        "first_usable_lba": primary_header["first_usable_lba"],
        "last_usable_lba": primary_header["last_usable_lba"],
        "partitions": primary_partitions,
        "primary_header": primary_header,
        "backup_header": backup_header,
    }


def read_gpt_from_path(path: str, sector_size: int, sector_count: int) -> dict[str, Any]:
    fd = os.open(path, os.O_RDONLY)
    try:
        return read_gpt_from_fd(fd, sector_size, sector_count)
    finally:
        os.close(fd)


def _attribute_bits(value: Any) -> list[int]:
    if isinstance(value, int):
        return [bit for bit in range(64) if value & (1 << bit)]
    return [int(bit) for bit in value]


def gpt_partitions_for_compare(gpt: dict[str, Any]) -> dict[int, dict[str, Any]]:
    result: dict[int, dict[str, Any]] = {}
    for number, item in gpt["partitions"].items():
        result[number] = {
            "number": number,
            "start": int(item["start"]),
            "end": int(item["end"]),
            "size": int(item["size"]),
            "type": norm_uuid(item["type"]),
            "uuid": norm_uuid(item["uuid"]),
            "name": norm_name(item.get("name")),
            "attributes": sorted(_attribute_bits(item.get("attributes", 0))),
        }
    return result


def compare_gpt_snapshots(
    left: dict[str, Any],
    right: dict[str, Any],
    *,
    allow_attribute_changes: bool = False,
) -> list[str]:
    warnings: list[str] = []
    if norm_uuid(left["disk_guid"]) != norm_uuid(right["disk_guid"]):
        raise ToolError("disk GUID differs between GPT snapshots")
    left_parts = gpt_partitions_for_compare(left)
    right_parts = gpt_partitions_for_compare(right)
    if sorted(left_parts) != sorted(right_parts):
        raise ToolError(
            f"partition numbers differ: {sorted(left_parts)} vs {sorted(right_parts)}"
        )
    for number in sorted(left_parts):
        a = left_parts[number]
        b = right_parts[number]
        for field in ("start", "end", "size", "type", "uuid"):
            if a[field] != b[field]:
                raise ToolError(
                    f"partition {number} {field} differs between snapshots: {a[field]!r} vs {b[field]!r}"
                )
        if a["name"] != b["name"]:
            if number in (1, 2):
                raise ToolError(f"existing partition {number} name changed")
            warnings.append(
                f"partition {number} GPT name changed: {a['name']!r} -> {b['name']!r}"
            )
        if a["attributes"] != b["attributes"]:
            if allow_attribute_changes:
                warnings.append(
                    f"partition {number} GPT attributes changed: {a['attributes']} -> {b['attributes']}"
                )
            else:
                raise ToolError(
                    f"partition {number} attributes changed: {a['attributes']} -> {b['attributes']}"
                )
    return warnings


def _block_node_for_partition(disk_device: str, number: int) -> str:
    table = normalize_sfdisk(sfdisk_table(disk_device))
    partition = table["partitions"].get(number)
    if partition is None:
        raise ToolError(f"partition {number} does not exist on {disk_device}")
    return partition["node"]


def partition_device_nodes(disk_device: str) -> dict[int, str]:
    table = normalize_sfdisk(sfdisk_table(disk_device))
    return {number: item["node"] for number, item in table["partitions"].items()}


def device_is_busy(node: str, *, ignore_mounts_of: set[str] | None = None) -> list[str]:
    reasons: list[str] = []
    try:
        stat_result = os.stat(node)
        major_minor = f"{os.major(stat_result.st_rdev)}:{os.minor(stat_result.st_rdev)}"
    except OSError as error:
        raise ToolError(f"cannot stat block device {node}: {error}") from error

    ignore_mounts_of = ignore_mounts_of or set()
    if node not in ignore_mounts_of:
        try:
            with open("/proc/self/mountinfo", "r", encoding="utf-8") as handle:
                for line in handle:
                    fields = line.split()
                    if len(fields) > 3 and fields[2] == major_minor:
                        reasons.append(f"mounted at {fields[4]}")
        except OSError:
            pass
        try:
            with open("/proc/swaps", "r", encoding="utf-8") as handle:
                for line in handle.readlines()[1:]:
                    fields = line.split()
                    if fields and os.path.realpath(fields[0]) == os.path.realpath(node):
                        reasons.append("active swap device")
        except OSError:
            pass
    sys_name = os.path.basename(os.path.realpath(node))
    holders_path = pathlib.Path("/sys/class/block") / sys_name / "holders"
    if holders_path.is_dir():
        holders = [item.name for item in holders_path.iterdir()]
        if holders:
            reasons.append(f"block holders: {', '.join(sorted(holders))}")
    return reasons


def ensure_not_busy(node: str, *, ignore_mounts_of: set[str] | None = None) -> None:
    reasons = device_is_busy(node, ignore_mounts_of=ignore_mounts_of)
    if reasons:
        raise ToolError(f"{node} is already in use: {', '.join(reasons)}")


def require_root(action: str) -> None:
    if os.geteuid() != 0:
        raise ToolError(f"{action} requires root (run with sudo)")


def ensure_udev_settled() -> None:
    if pathlib.Path("/sbin/udevadm").exists() or pathlib.Path("/usr/bin/udevadm").exists():
        run(["udevadm", "settle", "--timeout=60"], check=False)
    elif pathlib.Path("/run/current-system/sw/bin/udevadm").exists():
        run(["/run/current-system/sw/bin/udevadm", "settle", "--timeout=60"], check=False)
