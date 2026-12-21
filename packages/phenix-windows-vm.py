#!/usr/bin/env python3
"""Lifecycle commands for the physical-partition-backed Windows VM."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import phenix_windows_common as common  # noqa: E402


DEFAULT_CONFIG = "/etc/phenix/vms/windows-11.json"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Manage the EliteBook Windows 11 installation VM"
    )
    parser.add_argument(
        "--config",
        default=os.environ.get("PHENIX_WINDOWS_VM_CONFIG", DEFAULT_CONFIG),
        help="runtime VM configuration JSON",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    setup = sub.add_parser("setup", help="start Windows Setup with the ISO attached")
    setup.add_argument("--iso", help="override Windows ISO path")
    setup.add_argument("--no-viewer", action="store_true", help="do not open the graphical console")
    setup.add_argument(
        "--reset-efi",
        action="store_true",
        help="back up the isolated virtual EFI image and create a fresh empty one for a clean reinstall",
    )
    run = sub.add_parser("run", help="start the installed Windows VM without the ISO")
    run.add_argument("--no-viewer", action="store_true", help="do not open the graphical console")
    stop = sub.add_parser("stop", help="gracefully stop the VM and tear down the mapping")
    stop.add_argument("--force", action="store_true", help="destroy the domain if it does not stop")
    stop.add_argument("--timeout", type=int, default=120)
    sub.add_parser("teardown", help="tear down the VM storage mapping")
    provision = sub.add_parser(
        "provision-efi",
        help="copy Windows boot files from the isolated virtual EFI image to /boot",
    )
    provision.add_argument(
        "--replace",
        action="store_true",
        help="replace an existing /boot/EFI/Microsoft after backing it up",
    )
    sub.add_parser("status", help="show VM state and storage mapping")
    sub.add_parser("validate", help="validate storage metadata and boot files")
    return parser.parse_args()


class WindowsVM:
    def __init__(self, config_path: str):
        self.config_path = pathlib.Path(config_path)
        if not self.config_path.exists():
            raise common.ToolError(f"VM configuration not found: {config_path}")
        self.config = common.load_json(str(self.config_path))
        self.name = str(self.config.get("domain") or self.config.get("name") or "windows-11")
        self.state_dir = pathlib.Path(self.config["state_dir"])
        self.storage_config = str(self.config["storage_config"])
        self.domain_xml = pathlib.Path(self.config["domain_xml"])
        self.efi_image = pathlib.Path(self.config["efi_image"])
        self.physical_esp_mount = pathlib.Path(self.config.get("physical_esp_mount", "/boot"))
        self.vm_disk_bin = str(self.config.get("vm_disk_bin") or shutil.which("phenix-vm-disk") or "phenix-vm-disk")
        self.virsh_bin = str(self.config.get("virsh_bin") or shutil.which("virsh") or "virsh")
        self.virt_viewer_bin = str(
            self.config.get("virt_viewer_bin") or shutil.which("virt-viewer") or "virt-viewer"
        )
        wrapper_sudo = pathlib.Path("/run/wrappers/bin/sudo")
        self.sudo_bin = (
            str(wrapper_sudo)
            if wrapper_sudo.is_file()
            else (shutil.which("sudo") or "sudo")
        )

    def root_cmd(self, command: list[str]) -> list[str]:
        if os.geteuid() == 0:
            return command
        return [self.sudo_bin, *command]

    def run_root(self, command: list[str], *, check: bool = True, capture: bool = True) -> subprocess.CompletedProcess:
        return common.run(self.root_cmd(command), check=check, capture=capture)

    def virsh(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        command = [self.virsh_bin, "-c", "qemu:///system", *args]
        result = common.run(command, check=False)
        if result.returncode != 0 and os.geteuid() != 0:
            detail = ((result.stdout or "") + (result.stderr or "")).lower()
            if "permission denied" in detail or "not authorized" in detail or "authentication" in detail:
                result = common.run(self.root_cmd(command), check=False)
        if check and result.returncode != 0:
            detail = "\n".join(part for part in (result.stdout, result.stderr) if part).strip()
            raise common.ToolError(f"virsh {' '.join(args)} failed: {detail}")
        return result

    def domain_state(self) -> str:
        result = self.virsh("domstate", self.name, check=False)
        if result.returncode != 0:
            if "failed to get domain" in (result.stderr or "").lower():
                return "undefined"
            return f"unknown ({result.stderr.strip()})"
        return (result.stdout or "").strip()

    def storage(self, command: str, *, check: bool = True) -> subprocess.CompletedProcess:
        return self.run_root(
            [self.vm_disk_bin, "--config", self.storage_config, command],
            check=check,
        )

    def root_path_exists(self, path: pathlib.Path) -> bool:
        if os.geteuid() == 0:
            return path.exists()
        return (
            self.run_root(["test", "-e", str(path)], check=False, capture=False).returncode
            == 0
        )

    def ensure_stopped(self) -> None:
        state = self.domain_state()
        if state not in ("shut off", "undefined"):
            raise common.ToolError(f"VM {self.name} is not stopped (state: {state})")

    def render_setup_xml(self, iso: pathlib.Path) -> str:
        if not self.domain_xml.exists():
            raise common.ToolError(f"domain XML not found: {self.domain_xml}")
        tree = ET.parse(self.domain_xml)
        root = tree.getroot()
        os_element = root.find("os")
        if os_element is None:
            raise common.ToolError("domain XML is missing <os>")
        for boot in list(os_element.findall("boot")):
            os_element.remove(boot)
        # Prefer the installed disk whenever it is bootable. During first-time
        # setup the isolated EFI image has no Windows loader, so OVMF falls
        # through to the CD-ROM. After Setup reboots, the disk wins and the
        # ISO is not started as an in-place upgrade by accident.
        hd_boot = ET.Element("boot", {"dev": "hd"})
        cdrom_boot = ET.Element("boot", {"dev": "cdrom"})
        os_element.append(hd_boot)
        os_element.append(cdrom_boot)
        devices = root.find("devices")
        if devices is None:
            raise common.ToolError("domain XML is missing <devices>")
        disk = ET.Element("disk", {"type": "file", "device": "cdrom"})
        ET.SubElement(disk, "driver", {"name": "qemu", "type": "raw"})
        ET.SubElement(disk, "source", {"file": str(iso)})
        ET.SubElement(disk, "target", {"dev": "sdb", "bus": "sata"})
        ET.SubElement(disk, "readonly")
        devices.append(disk)
        return ET.tostring(root, encoding="unicode") + "\n"

    def define_domain(self, xml_text: str | None = None) -> None:
        if xml_text is None:
            self.virsh("define", str(self.domain_xml))
        else:
            handle = tempfile.NamedTemporaryFile(
                "w", prefix=f"phenix-{self.name}-", suffix=".xml", delete=False, encoding="utf-8"
            )
            try:
                handle.write(xml_text)
                handle.close()
                os.chmod(handle.name, 0o600)
                self.virsh("define", handle.name)
            finally:
                pathlib.Path(handle.name).unlink(missing_ok=True)
        self.virsh("autostart", "--disable", self.name, check=False)

    def start(
        self, *, iso: pathlib.Path | None, no_viewer: bool, reset_efi: bool = False
    ) -> int:
        if reset_efi:
            self.ensure_stopped()
            self.storage("teardown", check=False)
            self.storage("reset-metadata", check=False)
            if self.root_path_exists(self.efi_image):
                backup = self.efi_image.with_name(
                    self.efi_image.name
                    + ".bak."
                    + dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                )
                self.run_root(["mv", str(self.efi_image), str(backup)])
                print(f"backed up old isolated virtual EFI image to {backup}")
        self.storage("prepare")
        try:
            if iso is not None:
                xml_text = self.render_setup_xml(iso)
                self.define_domain(xml_text)
            else:
                self.define_domain(None)
            state = self.domain_state()
            if state == "running":
                print(f"VM {self.name} is already running")
            else:
                self.virsh("start", self.name)
                print(f"started {self.name}")
        except Exception:
            self.storage("teardown", check=False)
            raise
        if iso is not None:
            print(f"attached Windows ISO: {iso}")
            print("Windows Setup must use only the provided Windows partitions; do not touch NixOS")
        if no_viewer:
            return 0
        if os.geteuid() == 0:
            print(
                f"run as your desktop user or open the console with: "
                f"virt-viewer --connect qemu:///system --attach --wait {self.name}"
            )
            return 0
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            print(
                f"no graphical display detected; connect with: "
                f"virt-viewer --connect qemu:///system --attach --wait {self.name}"
            )
            return 0
        viewer = shutil.which(self.virt_viewer_bin) or self.virt_viewer_bin
        result = common.run(
            [viewer, "--connect", "qemu:///system", "--attach", "--wait", self.name],
            check=False,
            capture=False,
        )
        return 0 if result.returncode == 0 else result.returncode

    def stop(self, *, force: bool, timeout: int) -> int:
        state = self.domain_state()
        if state in ("shut off", "undefined"):
            print(f"VM {self.name} is already {state}")
        else:
            self.virsh("destroy" if force else "shutdown", self.name)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                state = self.domain_state()
                if state in ("shut off", "undefined"):
                    break
                time.sleep(2)
            else:
                raise common.ToolError(f"timed out waiting for {self.name} to stop (state: {state})")
        self.storage("teardown", check=False)
        return 0

    def mount_is_physical_esp(self) -> pathlib.Path:
        if not self.physical_esp_mount.is_dir():
            raise common.ToolError(f"physical ESP mount missing: {self.physical_esp_mount}")
        result = common.run(
            ["findmnt", "-n", "-o", "SOURCE", "--mountpoint", str(self.physical_esp_mount)]
        )
        source = result.stdout.strip()
        if not source or not source.startswith("/dev/"):
            raise common.ToolError(
                f"{self.physical_esp_mount} is not backed by a block device: {source!r}"
            )
        source_path = pathlib.Path(source).resolve()
        expected_uuid = self.config.get("physical_esp_partuuid")
        if expected_uuid:
            expected = pathlib.Path("/dev/disk/by-partuuid") / expected_uuid.lower()
            if not expected.exists():
                expected = pathlib.Path("/dev/disk/by-partuuid") / expected_uuid.upper()
            if not expected.exists() or expected.resolve() != source_path:
                raise common.ToolError(
                    f"{self.physical_esp_mount} source {source_path} does not match "
                    f"expected physical ESP partition UUID {expected_uuid}"
                )
        fs_uuid = self.config.get("physical_esp_fs_uuid")
        if fs_uuid:
            actual_fs_uuid = common.run(["blkid", "-s", "UUID", "-o", "value", source]).stdout.strip()
            if actual_fs_uuid != fs_uuid:
                raise common.ToolError(
                    f"physical ESP filesystem UUID mismatch: expected {fs_uuid}, got {actual_fs_uuid}"
                )
        if source_path == self.efi_image.resolve():
            raise common.ToolError("physical ESP and virtual EFI image are the same file")
        return source_path

    def verify_efi_image_contents(self) -> None:
        if not self.efi_image.exists():
            raise common.ToolError(f"virtual EFI image missing: {self.efi_image}")
        if self.efi_image.resolve() == self.physical_esp_mount.resolve():
            raise common.ToolError("virtual EFI image overlaps the physical ESP mount")
        listing = common.run(
            ["mdir", "-b", "-i", str(self.efi_image), "::/EFI/Microsoft/Boot"],
            check=False,
        )
        text = (listing.stdout or "") + (listing.stderr or "")
        if listing.returncode != 0:
            raise common.ToolError(
                "virtual EFI image does not contain /EFI/Microsoft/Boot; "
                f"Windows Setup has not finished: {text.strip()}"
            )
        names = {line.strip().lower() for line in (listing.stdout or "").splitlines() if line.strip()}
        if not any(name.endswith("/bootmgfw.efi") for name in names) or not any(
            name.endswith("/bcd") for name in names
        ):
            raise common.ToolError(
                "virtual EFI image is missing bootmgfw.efi or the BCD store"
            )

    def provision_efi(self, *, replace: bool) -> int:
        if os.geteuid() != 0:
            config = str(self.config_path.resolve())
            os.execvp(
                self.sudo_bin,
                [self.sudo_bin, sys.executable, os.path.abspath(__file__), "--config", config, "provision-efi"]
                + (["--replace"] if replace else []),
            )
        self.ensure_stopped()
        # Validate the post-install synthetic GPT still matches the physical IDs.
        result = self.storage("check-metadata")
        if result.stdout:
            print(result.stdout.rstrip())
        self.storage("teardown", check=False)
        storage_cfg = common.load_json(self.storage_config)
        mapper = pathlib.Path("/dev/mapper") / str(storage_cfg["mapper_name"])
        if mapper.exists():
            raise common.ToolError(
                f"storage mapping {mapper} is still active; stop the VM and teardown before provisioning"
            )
        esp_device = self.mount_is_physical_esp()
        self.verify_efi_image_contents()
        if self.efi_image.stat().st_size <= 0:
            raise common.ToolError("virtual EFI image is empty")

        target_root = self.physical_esp_mount
        efi_root = target_root / "EFI"
        efi_root.mkdir(mode=0o700, exist_ok=True)
        staging = target_root / f".phenix-windows-efi.tmp.{os.getpid()}"
        staging.mkdir(mode=0o700)
        backup_root = self.state_dir / "efi-backups" / dt.datetime.now(dt.timezone.utc).strftime(
            "%Y%m%dT%H%M%SZ"
        )
        moved: list[str] = []
        try:
            common.run(
                ["mcopy", "-s", "-i", str(self.efi_image), "::/EFI", str(staging)]
            )
            staged_efi = staging / "EFI"
            boot_dir = staged_efi / "Microsoft" / "Boot"
            bootmgfw = boot_dir / "bootmgfw.efi"
            bcd = boot_dir / "BCD"
            if not bootmgfw.is_file() or bootmgfw.stat().st_size == 0:
                raise common.ToolError("staged EFI files are missing bootmgfw.efi")
            if bootmgfw.read_bytes()[:2] != b"MZ":
                raise common.ToolError("staged bootmgfw.efi is not a PE executable")
            if not bcd.is_file() or bcd.stat().st_size == 0:
                raise common.ToolError("staged EFI files are missing the BCD store")

            for entry in sorted(staged_efi.iterdir()):
                if entry.name in ("NixOS-boot", ".") or entry.name.startswith("phenix-"):
                    raise common.ToolError(f"refusing to provision unexpected EFI entry {entry.name}")
                destination = efi_root / entry.name
                if destination.exists():
                    if not replace:
                        raise common.ToolError(
                            f"{destination} already exists; pass --replace to back it up and replace it"
                        )
                    backup_root.mkdir(parents=True, exist_ok=True, mode=0o700)
                    previous = backup_root / entry.name
                    shutil.move(str(destination), str(previous))
                shutil.move(str(entry), str(destination))
                moved.append(entry.name)
            print(f"provisioned Windows boot files from isolated EFI image onto {esp_device}")
            print(f"copied EFI entries: {', '.join(moved)}")
            print("BCD and bootmgfw.efi reference the preserved physical disk/partition GUIDs")
            print("Keep Windows Fast Startup, hibernation and BitLocker disabled until both boot modes work")
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        return 0

    def status(self) -> int:
        payload = {
            "domain": self.name,
            "domain_state": self.domain_state(),
            "storage_status": (self.storage("status", check=False).stdout or "").strip(),
            "efi_image": str(self.efi_image),
            "efi_image_exists": self.root_path_exists(self.efi_image),
            "physical_esp_mount": str(self.physical_esp_mount),
        }
        try:
            payload["physical_esp_device"] = str(self.mount_is_physical_esp())
        except common.ToolError as error:
            payload["physical_esp_error"] = str(error)
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0

    def validate(self) -> int:
        self.storage("validate")
        if self.root_path_exists(self.efi_image):
            self.verify_efi_image_contents()
        else:
            print("note: virtual EFI image does not exist yet")
        if not self.domain_xml.exists():
            raise common.ToolError(f"domain XML missing: {self.domain_xml}")
        ET.parse(self.domain_xml)
        expected_disk = f"/dev/mapper/{common.load_json(self.storage_config)['mapper_name']}"
        xml_text = self.domain_xml.read_text(encoding="utf-8")
        if expected_disk not in xml_text:
            raise common.ToolError(f"domain XML does not reference {expected_disk}")
        if f"<name>{self.name}</name>" not in xml_text:
            raise common.ToolError("domain XML name does not match configuration")
        for forbidden in ("/dev/nvme0n1\"", "/dev/nvme0n1<", "/dev/nvme0n1p1", "/dev/nvme0n1p2"):
            if forbidden in xml_text:
                raise common.ToolError(f"domain XML exposes a forbidden physical device: {forbidden}")
        print(f"{self.name} VM configuration validates")
        return 0


def main() -> int:
    args = parse_args()
    try:
        if args.command == "setup":
            vm = WindowsVM(args.config)
            iso_raw = args.iso or vm.config.get("iso")
            if not iso_raw:
                raise common.ToolError("no Windows ISO configured; pass --iso")
            iso = pathlib.Path(iso_raw)
            if not iso.is_file() or not os.access(iso, os.R_OK):
                raise common.ToolError(f"Windows ISO is not readable: {iso}")
            return vm.start(iso=iso, no_viewer=args.no_viewer, reset_efi=args.reset_efi)
        if args.command == "run":
            vm = WindowsVM(args.config)
            return vm.start(iso=None, no_viewer=args.no_viewer)
        if args.command == "stop":
            vm = WindowsVM(args.config)
            return vm.stop(force=args.force, timeout=args.timeout)
        if args.command == "teardown":
            vm = WindowsVM(args.config)
            if os.geteuid() != 0:
                config = str(vm.config_path.resolve())
                os.execvp(
                    vm.sudo_bin,
                    [vm.sudo_bin, sys.executable, os.path.abspath(__file__), "--config", config, "teardown"],
                )
            vm.ensure_stopped()
            return vm.storage("teardown").returncode
        if args.command == "provision-efi":
            return WindowsVM(args.config).provision_efi(replace=args.replace)
        if args.command == "status":
            return WindowsVM(args.config).status()
        if args.command == "validate":
            vm = WindowsVM(args.config)
            if os.geteuid() != 0:
                config = str(vm.config_path.resolve())
                os.execvp(
                    vm.sudo_bin,
                    [vm.sudo_bin, sys.executable, os.path.abspath(__file__), "--config", config, "validate"],
                )
            return vm.validate()
        raise common.ToolError(f"unknown command {args.command}")
    except common.ToolError as error:
        common.fail(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
