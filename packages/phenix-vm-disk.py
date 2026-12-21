#!/usr/bin/env python3
"""Generic physical-partition-backed VM storage backend.

The backend constructs a synthetic GPT view of one physical disk using
device-mapper.  Only explicitly configured Windows partitions are mapped to
physical partition devices.  The shared ESP is replaced by an isolated virtual
EFI image, and all other ranges - including the encrypted Linux partition - are
mapped to a ``zero`` target so guest I/O can never reach their storage.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import phenix_windows_common as common  # noqa: E402


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Phenix physical-partition VM disk backend")
    parser.add_argument("--config", required=True, help="storage backend JSON config")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in (
        "prepare",
        "teardown",
        "status",
        "validate",
        "check-metadata",
        "plan",
        "reset-metadata",
    ):
        sub.add_parser(name)
    return parser.parse_args()


class Backend:
    def __init__(self, config_path: str):
        self.config_path = pathlib.Path(config_path)
        self.config = common.load_json(config_path)
        self.layout = self.config["layout"]
        common.validate_layout(self.layout)
        self.layout_disk = self.layout["disk"]
        self.name = str(self.config["name"])
        self.mapper_name = str(self.config["mapper_name"])
        self.mapper_path = f"/dev/mapper/{self.mapper_name}"
        self.device = str(self.config.get("device") or self.layout_disk["by_id"])
        self.sector_size = int(self.layout_disk["sector_size"])
        self.sector_count = int(self.layout_disk["sector_count"])
        self.state_dir = pathlib.Path(self.config["state_dir"])
        self.efi_image = pathlib.Path(
            self.config.get("efi_image") or self.state_dir / "efi.img"
        )
        self.efi_image_size_bytes = int(
            self.config.get("efi_image_size_bytes")
            or int(self.layout["partitions"][0]["sectors"]) * self.sector_size
        )
        self.metadata_image = pathlib.Path(
            self.config.get("metadata_image") or self.state_dir / "gpt-metadata.img"
        )
        self.active_file = self.state_dir / "active.json"
        self.efi_partition = int(self.config.get("efi_partition", 1))
        self.physical_partitions = [int(n) for n in self.config.get("physical_partitions", [])]
        self.masked_partitions = [int(n) for n in self.config.get("masked_partitions", [])]
        self.mask_target = str(self.config.get("mask_target", "zero"))
        self.expected = common.expected_partition_map(self.layout)
        self.current_nodes: dict[int, str] = {}

    def _check_partition_roles(self) -> None:
        all_numbers = set(self.expected)
        configured = {self.efi_partition, *self.physical_partitions, *self.masked_partitions}
        if len(configured) != (
            1 + len(self.physical_partitions) + len(self.masked_partitions)
        ):
            raise common.ToolError("EFI, physical and masked partition lists overlap")
        if configured != all_numbers:
            missing = sorted(all_numbers - configured)
            extra = sorted(configured - all_numbers)
            raise common.ToolError(
                f"partition role coverage mismatch (missing {missing}, unknown {extra})"
            )
        if self.efi_partition in self.physical_partitions or self.efi_partition in self.masked_partitions:
            raise common.ToolError("the EFI partition cannot be physical or masked")
        if self.mask_target not in ("zero", "error"):
            raise common.ToolError("mask_target must be 'zero' or 'error'")
        efi_layout = self.expected[self.efi_partition]
        efi_bytes = efi_layout["size"] * self.sector_size
        if efi_bytes != self.efi_image_size_bytes:
            raise common.ToolError(
                f"EFI image size {self.efi_image_size_bytes} does not match partition "
                f"{self.efi_partition} size {efi_bytes}"
            )
        for number in self.physical_partitions:
            if self.expected[number]["size"] <= 0:
                raise common.ToolError(f"invalid physical partition {number}")
        for number in self.masked_partitions:
            if self.expected[number]["size"] <= 0:
                raise common.ToolError(f"invalid masked partition {number}")

    def verify_physical(self, *, allow_active_holders: bool = False) -> tuple[dict, dict, dict[int, str]]:
        if not os.path.exists(self.device):
            raise common.ToolError(f"physical disk device does not exist: {self.device}")
        raw = common.sfdisk_table(self.device)
        table = common.normalize_sfdisk(raw)
        if table["id"] != common.norm_uuid(self.layout_disk["gpt_guid"]):
            raise common.ToolError(
                f"disk GUID mismatch: expected {self.layout_disk['gpt_guid']}, found {table['id']}"
            )
        if table["lastlba"] != int(self.layout_disk["last_usable_lba"]):
            raise common.ToolError(
                f"last usable LBA mismatch: expected {self.layout_disk['last_usable_lba']}, "
                f"found {table['lastlba']}"
            )
        total = int(common.run(["blockdev", "--getsz", self.device]).stdout.strip())
        if total != self.sector_count:
            raise common.ToolError(
                f"disk size mismatch: expected {self.sector_count} sectors, found {total}"
            )
        if set(table["partitions"]) != set(self.expected):
            raise common.ToolError(
                f"physical partition set {sorted(table['partitions'])} does not match "
                f"layout {sorted(self.expected)}"
            )
        created_numbers = sorted(
            int(p["number"]) for p in self.layout["partitions"] if p.get("create", False)
        )
        common.compare_partition_geometry(table["partitions"], self.expected)
        common.compare_partition_geometry(
            table["partitions"], self.expected, numbers=created_numbers, check_names=True
        )

        self.current_nodes = {
            number: item["node"] for number, item in table["partitions"].items()
        }
        part_nodes: dict[int, str] = {}
        for number in self.physical_partitions:
            node = table["partitions"][number]["node"]
            if not node or not os.path.exists(node):
                raise common.ToolError(
                    f"partition {number} block device is missing; reboot to reread the GPT"
                )
            if os.path.realpath(node) == os.path.realpath(self.device):
                raise common.ToolError(f"partition {number} resolved to the whole disk")
            if not allow_active_holders:
                common.ensure_not_busy(node)
            part_nodes[number] = node

        gpt = common.read_gpt_from_path(self.device, self.sector_size, self.sector_count)
        if common.norm_uuid(gpt["disk_guid"]) != common.norm_uuid(self.layout_disk["gpt_guid"]):
            raise common.ToolError("physical GPT disk GUID does not match layout")
        return table, gpt, part_nodes

    def validate_efi_image(self, *, create: bool) -> None:
        if self.efi_image.exists():
            size = self.efi_image.stat().st_size
            if size != self.efi_image_size_bytes:
                raise common.ToolError(
                    f"EFI image {self.efi_image} has size {size}, expected {self.efi_image_size_bytes}"
                )
            return
        if not create:
            raise common.ToolError(f"isolated virtual EFI image does not exist: {self.efi_image}")
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.efi_image, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        try:
            os.ftruncate(fd, self.efi_image_size_bytes)
            os.fsync(fd)
        except Exception:
            os.close(fd)
            self.efi_image.unlink(missing_ok=True)
            raise
        else:
            os.close(fd)
        try:
            common.run(
                [
                    "mkfs.vfat",
                    "-F",
                    "32",
                    "-S",
                    "512",
                    "-n",
                    "PHENIXVMEFI",
                    str(self.efi_image),
                ]
            )
        except Exception:
            self.efi_image.unlink(missing_ok=True)
            raise

    def create_metadata_image(self, physical_gpt: dict) -> dict:
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.metadata_image.with_name(self.metadata_image.name + ".new")
        temporary.unlink(missing_ok=True)
        fd_device = os.open(self.device, os.O_RDONLY)
        try:
            primary = common._pread_exact(fd_device, 0, 34 * self.sector_size)
            backup = common._pread_exact(
                fd_device,
                (self.sector_count - 33) * self.sector_size,
                33 * self.sector_size,
            )
        finally:
            os.close(fd_device)
        fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        try:
            os.ftruncate(fd, self.sector_count * self.sector_size)
            os.pwrite(fd, primary, 0)
            os.pwrite(fd, backup, (self.sector_count - 33) * self.sector_size)
            os.fsync(fd)
        finally:
            os.close(fd)
        copied = common.read_gpt_from_path(temporary, self.sector_size, self.sector_count)
        if copied["disk_guid"] != physical_gpt["disk_guid"]:
            raise common.ToolError("synthetic GPT disk GUID verification failed")
        if common.gpt_partitions_for_compare(copied) != common.gpt_partitions_for_compare(physical_gpt):
            raise common.ToolError("synthetic GPT partition verification failed")
        os.chmod(temporary, 0o600)
        os.replace(temporary, self.metadata_image)
        return copied

    def existing_metadata_gpt(self) -> dict | None:
        if not self.metadata_image.exists():
            return None
        gpt = common.read_gpt_from_path(
            str(self.metadata_image), self.sector_size, self.sector_count
        )
        if common.norm_uuid(gpt["disk_guid"]) != common.norm_uuid(self.layout_disk["gpt_guid"]):
            raise common.ToolError(
                "existing synthetic GPT metadata has a different disk GUID; run reset-metadata"
            )
        allowed: list[tuple[int, int]] = []
        efi = self.expected[self.efi_partition]
        allowed.append((efi["start"], efi["end"]))
        for number in [*self.physical_partitions, *self.masked_partitions]:
            item = self.expected[number]
            allowed.append((item["start"], item["end"]))
        for number, item in gpt["partitions"].items():
            start = int(item["start"])
            end = int(item["end"])
            if not any(start >= a and end <= b for a, b in allowed):
                raise common.ToolError(
                    f"synthetic GPT partition {number} ({start}..{end}) is outside the mapped "
                    "physical/EFI backing ranges; run reset-metadata before starting the VM"
                )
        return gpt

    def _loop_attach(self, image: pathlib.Path) -> str:
        result = common.run(
            ["losetup", "--find", "--show", "--sector-size", "512", str(image)]
        )
        loop = result.stdout.strip()
        if not loop.startswith("/dev/loop"):
            raise common.ToolError(f"unexpected losetup output: {loop!r}")
        return loop

    def _loop_detach(self, loop: str) -> None:
        if loop and os.path.exists(loop):
            common.run(["losetup", "--detach", loop], check=False)

    def build_table(
        self,
        metadata_loop: str,
        efi_loop: str,
        part_nodes: dict[int, str],
    ) -> list[str]:
        entries: list[tuple[int, int]] = []
        for partition in sorted(self.layout["partitions"], key=lambda p: int(p["start_lba"])):
            start = int(partition["start_lba"])
            end = int(partition["end_lba"])
            number = int(partition["number"])
            length = end - start + 1
            if length <= 0:
                raise common.ToolError(f"partition {number} has invalid length")
            entries.append((start, length))
            if number == self.efi_partition:
                target = ("linear", efi_loop, 0)
            elif number in self.physical_partitions:
                target = ("linear", part_nodes[number], 0)
            elif number in self.masked_partitions:
                target = (self.mask_target,)
            else:
                raise common.ToolError(f"partition {number} has no configured mapping")
            partition["_target"] = target  # internal only for table building

        lines: list[str] = []
        cursor = 0

        def add_linear(start: int, length: int, source: str, offset: int = 0) -> None:
            if length <= 0:
                return
            lines.append(f"{start} {length} linear {source} {offset}")

        def add_mask(start: int, length: int) -> None:
            if length <= 0:
                return
            if self.mask_target == "zero":
                lines.append(f"{start} {length} zero")
            else:
                lines.append(f"{start} {length} error")

        add_linear(0, 34, metadata_loop, 0)
        cursor = 34
        for partition in sorted(self.layout["partitions"], key=lambda p: int(p["start_lba"])):
            start = int(partition["start_lba"])
            end = int(partition["end_lba"])
            if start < cursor:
                raise common.ToolError("partition ranges overlap the synthetic GPT metadata")
            add_mask(cursor, start - cursor)
            target = partition["_target"]
            length = end - start + 1
            if target[0] == "linear":
                if target[1] == efi_loop and target[2] + length > self.efi_image_size_bytes // self.sector_size:
                    raise common.ToolError("EFI partition exceeds the isolated EFI image")
                add_linear(start, length, target[1], target[2])
            else:
                add_mask(start, length)
            cursor = end + 1
        backup_start = self.sector_count - 33
        if cursor > backup_start:
            raise common.ToolError("partitions overlap the backup GPT metadata")
        add_mask(cursor, backup_start - cursor)
        add_linear(backup_start, 33, metadata_loop, backup_start)
        return lines

    def validate_table_lines(self, lines: list[str], metadata_loop: str, efi_loop: str, part_nodes: dict[int, str]) -> None:
        total = 0
        forbidden = {os.path.realpath(self.device)}
        for number in (self.efi_partition, *self.masked_partitions):
            node = self.current_nodes.get(number)
            if node:
                forbidden.add(os.path.realpath(node))
        allowed_physical = {os.path.realpath(part_nodes[n]) for n in self.physical_partitions}
        allowed_loops = {os.path.realpath(metadata_loop), os.path.realpath(efi_loop)}
        seen_sources: set[str] = set()
        for line in lines:
            fields = line.split()
            if len(fields) < 3:
                raise common.ToolError(f"invalid device-mapper table line: {line}")
            start = int(fields[0])
            length = int(fields[1])
            if start != total:
                raise common.ToolError("device-mapper table is not contiguous")
            total += length
            target = fields[2]
            if target == "linear":
                if len(fields) != 5:
                    raise common.ToolError(f"invalid linear target: {line}")
                source = os.path.realpath(fields[3])
                if source in forbidden:
                    raise common.ToolError(f"device-mapper table exposes forbidden source {fields[3]}")
                if source not in allowed_physical and source not in allowed_loops:
                    raise common.ToolError(f"device-mapper table uses unexpected source {fields[3]}")
                seen_sources.add(source)
            elif target in ("zero", "error"):
                if len(fields) != 3:
                    raise common.ToolError(f"invalid mask target: {line}")
            else:
                raise common.ToolError(f"unexpected device-mapper target {target!r}")
        if total != self.sector_count:
            raise common.ToolError(
                f"device-mapper table covers {total} sectors, expected {self.sector_count}"
            )
        for number in self.physical_partitions:
            if os.path.realpath(part_nodes[number]) not in seen_sources:
                raise common.ToolError(f"physical partition {number} is not mapped")

    def canonicalize_table(
        self, lines: list[str], device_map: dict[str, str]
    ) -> list[str]:
        result: list[str] = []
        for line in lines:
            fields = line.split()
            if len(fields) >= 5 and fields[2] == "linear":
                source = fields[3]
                if ":" in source and not source.startswith("/"):
                    source = device_map.get(source, source)
                if source.startswith("/"):
                    source = os.path.realpath(source)
                fields[3] = source
            result.append(" ".join(fields))
        return result

    def source_device_map(
        self, metadata_loop: str, efi_loop: str, part_nodes: dict[int, str]
    ) -> dict[str, str]:
        mapping: dict[str, str] = {}
        for path in [metadata_loop, efi_loop, *part_nodes.values()]:
            stat_result = os.stat(path)
            mapping[f"{os.major(stat_result.st_rdev)}:{os.minor(stat_result.st_rdev)}"] = path
        return mapping

    def active_payload(self, metadata_loop: str, efi_loop: str, part_nodes: dict[int, str], lines: list[str]) -> dict:
        return {
            "name": self.name,
            "mapper_name": self.mapper_name,
            "mapper_path": self.mapper_path,
            "device": self.device,
            "metadata_image": str(self.metadata_image),
            "efi_image": str(self.efi_image),
            "metadata_loop": metadata_loop,
            "efi_loop": efi_loop,
            "physical_partitions": {str(k): v for k, v in part_nodes.items()},
            "table": lines,
            "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }

    def load_active(self) -> dict | None:
        if not self.active_file.exists():
            return None
        return json.loads(self.active_file.read_text(encoding="utf-8"))

    def mapper_exists(self) -> bool:
        return os.path.exists(self.mapper_path)

    def current_table(self) -> list[str] | None:
        if not self.mapper_exists():
            return None
        result = common.run(["dmsetup", "table", self.mapper_name], check=False)
        if result.returncode != 0:
            return None
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def verify_active(self, active: dict, *, compare_metadata_to_physical: bool = False) -> None:
        if not os.path.exists(active["mapper_path"]):
            raise common.ToolError(f"active mapper device is missing: {active['mapper_path']}")
        current = self.current_table()
        if current is None:
            raise common.ToolError("device-mapper table could not be read")
        metadata_loop = active["metadata_loop"]
        efi_loop = active["efi_loop"]
        if not os.path.exists(metadata_loop) or not os.path.exists(efi_loop):
            raise common.ToolError("active loop devices are missing")
        part_nodes = {int(k): v for k, v in active["physical_partitions"].items()}
        device_map = self.source_device_map(metadata_loop, efi_loop, part_nodes)
        current_canonical = self.canonicalize_table(current, device_map)
        expected_canonical = self.canonicalize_table(active["table"], device_map)
        if current_canonical != expected_canonical:
            raise common.ToolError(
                "active device-mapper table differs from state file: expected="
                + repr(expected_canonical) + " actual=" + repr(current_canonical)
            )
        self.validate_table_lines(current_canonical, metadata_loop, efi_loop, part_nodes)
        gpt = common.read_gpt_from_path(self.mapper_path, self.sector_size, self.sector_count)
        if common.norm_uuid(gpt["disk_guid"]) != common.norm_uuid(self.layout_disk["gpt_guid"]):
            raise common.ToolError("mapped GPT disk GUID mismatch")
        if compare_metadata_to_physical:
            physical_gpt = common.read_gpt_from_path(self.device, self.sector_size, self.sector_count)
            common.compare_gpt_snapshots(
                gpt, physical_gpt, allow_attribute_changes=True
            )

    def prepare(self) -> int:
        common.require_root("VM disk prepare")
        self._check_partition_roles()
        existing = self.load_active()
        if existing and self.mapper_exists():
            self.verify_active(existing, compare_metadata_to_physical=False)
            print(f"device-mapper disk already prepared: {self.mapper_path}")
            return 0
        if self.mapper_exists() and not existing:
            raise common.ToolError(
                f"{self.mapper_path} exists without matching state; run teardown or inspect manually"
            )
        if existing and not self.mapper_exists():
            # A previous run left loops behind; remove only the recorded loops.
            self._loop_detach(existing.get("metadata_loop", ""))
            self._loop_detach(existing.get("efi_loop", ""))
            self.active_file.unlink(missing_ok=True)

        table_raw, physical_gpt, part_nodes = self.verify_physical()
        if self.mask_target == "zero":
            common.run(["modprobe", "dm_zero"], check=False)
        self.validate_efi_image(create=True)
        existing_metadata = self.existing_metadata_gpt()
        if existing_metadata is None:
            self.create_metadata_image(physical_gpt)
        else:
            print(
                f"preserving synthetic GPT metadata ({len(existing_metadata['partitions'])} partitions)"
            )

        metadata_loop = ""
        efi_loop = ""
        try:
            metadata_loop = self._loop_attach(self.metadata_image)
            efi_loop = self._loop_attach(self.efi_image)
            lines = self.build_table(metadata_loop, efi_loop, part_nodes)
            self.validate_table_lines(lines, metadata_loop, efi_loop, part_nodes)
            table_text = "\n".join(lines)
            result = common.run(
                ["dmsetup", "create", self.mapper_name, "--table", table_text],
                check=False,
            )
            if result.returncode != 0:
                detail = "\n".join(
                    part for part in (result.stdout, result.stderr) if part
                ).strip()
                raise common.ToolError(f"dmsetup create failed: {detail}")
            deadline = time.monotonic() + 15
            while not self.mapper_exists() and time.monotonic() < deadline:
                common.run(["dmsetup", "mknodes"], check=False)
                time.sleep(0.2)
            if not self.mapper_exists():
                raise common.ToolError(f"mapper node did not appear: {self.mapper_path}")
            payload = self.active_payload(metadata_loop, efi_loop, part_nodes, lines)
            self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            common.write_json(self.active_file, payload)
            self.verify_active(payload)
        except Exception:
            if self.mapper_exists():
                common.run(["dmsetup", "remove", self.mapper_name], check=False)
            self._loop_detach(metadata_loop)
            self._loop_detach(efi_loop)
            self.active_file.unlink(missing_ok=True)
            raise
        print(
            f"prepared {self.mapper_path}: Windows partitions "
            f"{self.physical_partitions} physical, EFI partition {self.efi_partition} virtual, "
            f"masked partitions {self.masked_partitions} ({self.mask_target})"
        )
        return 0

    def teardown(self) -> int:
        common.require_root("VM disk teardown")
        active = self.load_active()
        if active is None:
            if self.mapper_exists():
                raise common.ToolError(
                    f"{self.mapper_path} exists without state; refusing to guess how to remove it"
                )
            print("no active mapping")
            return 0
        if self.mapper_exists():
            result = common.run(["dmsetup", "remove", self.mapper_name], check=False)
            if result.returncode != 0:
                detail = "\n".join(
                    part for part in (result.stdout, result.stderr) if part
                ).strip()
                raise common.ToolError(
                    f"could not remove {self.mapper_path} (is the VM still running?): {detail}"
                )
        self._loop_detach(active.get("metadata_loop", ""))
        self._loop_detach(active.get("efi_loop", ""))
        self.active_file.unlink(missing_ok=True)
        print(f"removed {self.mapper_path}")
        return 0

    def status(self) -> int:
        active = self.load_active()
        state: dict = {
            "config": str(self.config_path),
            "device": self.device,
            "mapper": self.mapper_path,
            "mapper_exists": self.mapper_exists(),
            "active": active,
        }
        if active and self.mapper_exists():
            state["table"] = self.current_table()
        print(json.dumps(state, indent=2, sort_keys=True))
        return 0

    def reset_metadata(self) -> int:
        common.require_root("VM metadata reset")
        if self.mapper_exists():
            raise common.ToolError(
                f"{self.mapper_path} is active; stop the VM and teardown before resetting metadata"
            )
        self.metadata_image.unlink(missing_ok=True)
        self.active_file.unlink(missing_ok=True)
        print(f"removed synthetic GPT metadata; next prepare will regenerate it from {self.device}")
        return 0

    def validate_command(self) -> int:
        self._check_partition_roles()
        active = self.load_active()
        active_holder = bool(active and self.mapper_exists())
        self.verify_physical(allow_active_holders=active_holder)
        if self.efi_image.exists():
            self.validate_efi_image(create=False)
        if active:
            if not self.mapper_exists():
                raise common.ToolError("state file exists but mapper is missing")
            self.verify_active(active)
        print(f"{self.name} storage configuration validates")
        return 0

    def check_metadata(self) -> int:
        self._check_partition_roles()
        active = self.load_active()
        active_holder = bool(active and self.mapper_exists())
        _, physical_gpt, _ = self.verify_physical(allow_active_holders=active_holder)
        if not self.metadata_image.exists():
            raise common.ToolError(f"synthetic metadata image missing: {self.metadata_image}")
        metadata_gpt = common.read_gpt_from_path(
            str(self.metadata_image), self.sector_size, self.sector_count
        )
        warnings = common.compare_gpt_snapshots(
            metadata_gpt, physical_gpt, allow_attribute_changes=True
        )
        for warning in warnings:
            print(f"warning: {warning}")
        print("synthetic GPT partition GUIDs and geometry match the physical Windows disk")
        return 0

    def plan(self) -> int:
        self._check_partition_roles()
        _, _, part_nodes = self.verify_physical()
        lines = self.build_table(
            str(self.metadata_image),
            str(self.efi_image),
            part_nodes,
        )
        print("\n".join(lines))
        return 0


def main() -> int:
    args = parse_args()
    try:
        backend = Backend(args.config)
        if args.command == "prepare":
            return backend.prepare()
        if args.command == "teardown":
            return backend.teardown()
        if args.command == "status":
            return backend.status()
        if args.command == "validate":
            return backend.validate_command()
        if args.command == "check-metadata":
            return backend.check_metadata()
        if args.command == "plan":
            return backend.plan()
        if args.command == "reset-metadata":
            return backend.reset_metadata()
        raise common.ToolError(f"unknown command {args.command}")
    except common.ToolError as error:
        common.fail(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
