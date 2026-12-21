#!/usr/bin/env python3
"""Unprivileged unit checks for the Windows partition/VM helpers."""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packages"))

import phenix_windows_common as common


def load_module(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class LayoutTests(unittest.TestCase):
    def setUp(self):
        self.layout = json.loads(
            (ROOT / "packages" / "elitebook-845-g9-layout.json").read_text(encoding="utf-8")
        )

    def test_layout_is_valid_and_preserves_existing_partitions(self):
        common.validate_layout(self.layout)
        disk = self.layout["disk"]
        self.assertEqual(disk["sector_count"], 1000215216)
        self.assertEqual(disk["last_usable_lba"], 1000215182)
        self.assertEqual(disk["gpt_guid"], "ECAFC5D1-27C9-442D-8231-1EA9F763B935")
        parts = {p["number"]: p for p in self.layout["partitions"]}
        self.assertEqual(parts[1]["start_lba"], 2048)
        self.assertEqual(parts[1]["end_lba"], 4196351)
        self.assertEqual(parts[2]["start_lba"], 4196352)
        self.assertEqual(parts[2]["end_lba"], 580913151)
        self.assertEqual(parts[3]["start_lba"], 580913152)
        self.assertEqual(parts[3]["sectors"], 32768)
        self.assertEqual(parts[4]["start_lba"], 580945920)
        self.assertEqual(parts[4]["sectors"], 417171456)
        self.assertEqual(parts[5]["start_lba"], 998117376)
        self.assertEqual(parts[5]["sectors"], 2097152)
        self.assertEqual(parts[5]["end_lba"], 1000214527)
        self.assertTrue(parts[3]["create"])
        self.assertTrue(parts[4]["create"])
        self.assertTrue(parts[5]["create"])
        self.assertFalse(parts[1]["create"])
        self.assertFalse(parts[2]["create"])

    def test_created_partitions_fit_inside_old_unallocated_tail(self):
        common.validate_layout(self.layout)
        parts = self.layout["partitions"]
        created = sorted((p for p in parts if p["create"]), key=lambda p: p["start_lba"])
        self.assertEqual(created[0]["start_lba"], 580913152)
        self.assertEqual(created[-1]["end_lba"], 488386 * 2048 - 1)
        self.assertTrue(all(p["start_lba"] % 2048 == 0 for p in created))
        self.assertEqual(created[2]["attributes"], [0, 63])

    def test_invalid_overlap_is_rejected(self):
        bad = json.loads(json.dumps(self.layout))
        bad["partitions"][2]["start_lba"] = bad["partitions"][1]["end_lba"]
        bad["partitions"][2]["end_lba"] = (
            bad["partitions"][2]["start_lba"] + bad["partitions"][2]["sectors"] - 1
        )
        with self.assertRaises(common.ToolError):
            common.validate_layout(bad)

    def test_unaligned_partition_is_rejected(self):
        bad = json.loads(json.dumps(self.layout))
        bad["partitions"][3]["start_lba"] += 1
        bad["partitions"][3]["end_lba"] += 1
        with self.assertRaises(common.ToolError):
            common.validate_layout(bad)


class TableTests(unittest.TestCase):
    def setUp(self):
        self.disk = load_module("phenix_vm_disk", ROOT / "packages" / "phenix-vm-disk.py")
        self.layout = json.loads(
            (ROOT / "packages" / "elitebook-845-g9-layout.json").read_text(encoding="utf-8")
        )

    def make_backend(self, tmpdir: str):
        cfg = {
            "name": "windows-11",
            "mapper_name": "phenix-vm-test",
            "state_dir": tmpdir,
            "device": "/dev/null",
            "layout": self.layout,
            "efi_partition": 1,
            "efi_image": f"{tmpdir}/efi.img",
            "efi_image_size_bytes": 2147483648,
            "metadata_image": f"{tmpdir}/gpt-metadata.img",
            "physical_partitions": [3, 4, 5],
            "masked_partitions": [2],
            "mask_target": "zero",
        }
        path = pathlib.Path(tmpdir) / "storage.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        return self.disk.Backend(str(path))

    def test_table_never_references_whole_disk_or_existing_partitions(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            backend = self.make_backend(tmp)
            nodes = {3: "/dev/fake-p3", 4: "/dev/fake-p4", 5: "/dev/fake-p5"}
            lines = backend.build_table("/dev/loop-meta", "/dev/loop-efi", nodes)
            self.assertIn("34 2014 zero", lines)
            self.assertIn("4196352 576716800 zero", lines)
            self.assertIn("2048 4194304 linear /dev/loop-efi 0", lines)
            self.assertIn("580913152 32768 linear /dev/fake-p3 0", lines)
            self.assertIn("580945920 417171456 linear /dev/fake-p4 0", lines)
            self.assertIn("998117376 2097152 linear /dev/fake-p5 0", lines)
            self.assertNotIn("/dev/nvme0n1", "\n".join(lines))
            self.assertNotIn("p1", "\n".join(lines))
            self.assertNotIn("p2", "\n".join(lines))
            total = sum(int(line.split()[1]) for line in lines)
            self.assertEqual(total, 1000215216)
            cursor = 0
            for line in lines:
                start, length = map(int, line.split()[:2])
                self.assertEqual(start, cursor)
                cursor += length
            self.assertEqual(cursor, 1000215216)

    def test_overlapping_roles_are_rejected(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            backend = self.make_backend(tmp)
            backend.physical_partitions = [1, 3, 4, 5]
            backend.masked_partitions = [2]
            with self.assertRaises(common.ToolError):
                backend._check_partition_roles()


class SetupXmlTests(unittest.TestCase):
    def test_setup_prefers_disk_before_cdrom(self):
        import tempfile

        module = load_module("phenix_windows_vm", ROOT / "packages" / "phenix-windows-vm.py")
        xml = """<domain type='kvm'><name>windows-11</name><os><type arch='x86_64' machine='q35'>hvm</type><boot dev='hd'/></os><devices><disk type='block' device='disk'><source dev='/dev/mapper/phenix-vm-windows-11'/><target dev='sda' bus='sata'/></disk></devices></domain>"""
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "domain.xml"
            path.write_text(xml, encoding="utf-8")
            vm = object.__new__(module.WindowsVM)
            vm.domain_xml = path
            rendered = module.WindowsVM.render_setup_xml(vm, pathlib.Path("/tmp/windows.iso"))
        import xml.etree.ElementTree as ET

        root = ET.fromstring(rendered)
        boot_order = [node.attrib["dev"] for node in root.findall("./os/boot")]
        self.assertEqual(boot_order, ["hd", "cdrom"])
        cdroms = [node for node in root.findall("./devices/disk") if node.attrib.get("device") == "cdrom"]
        self.assertEqual(len(cdroms), 1)
        self.assertEqual(cdroms[0].find("source").attrib["file"], "/tmp/windows.iso")


if __name__ == "__main__":
    unittest.main()
