# EliteBook Windows 11 dual boot and VM

The `matthisk-elitebook-phenix` host keeps NixOS installed on its existing
encrypted partition and installs Windows 11 into the previously unallocated
tail of the same GPT disk. The host configuration owns the partition
description, os-prober GRUB discovery, zram swap, virtualization stack and Windows
VM definition.

## Physical layout

The single source of truth is
[`packages/elitebook-845-g9-layout.json`](../packages/elitebook-845-g9-layout.json).
It is bound to the Samsung 512 GB NVMe disk by serial and disk GUID:

| Partition | Range | Role | Managed contents |
| --- | --- | --- | --- |
| p1 | 1 MiB - 2049 MiB | Existing shared ESP (`/boot`) | Unchanged; NixOS GRUB lives in `EFI/NixOS-boot` |
| p2 | 2049 MiB - 283649 MiB | Existing LUKS2 Btrfs root | Unchanged |
| p3 | 283649 MiB + 16 MiB | Windows MSR | Unmanaged by Disko |
| p4 | following 198.92 GiB | Windows NTFS data | Unmanaged by Disko; Windows Setup formats it |
| p5 | final 1 GiB | Windows recovery | Unmanaged by Disko; attributes `0`, `63` |

Disko describes all five GPT entries, including the existing partition UUIDs,
so the layout is visible to NixOS evaluation. The Windows entries have no
content option. Do not run destructive Disko provisioning on this host.
`nixos-rebuild` only consumes the declared filesystem configuration and never
partitions a disk.

## Guarded partition migration

`phenix-windows-partition` verifies the exact disk size, disk GUID, last usable
LBA and both existing partition identifiers before writing anything. It refuses
to continue if the target range has filesystem signatures, unexpected
partitions, or a partial Windows partition set.

The backup written before the change contains the primary and backup GPT
sectors, `sfdisk --dump`, the partition JSON, content witnesses for p1/p2 and
EFI boot variable fingerprints. After writing, it verifies p1/p2 geometry,
witnesses and EFI variables are unchanged and records the resulting Windows
partition metadata.

```sh
# inspect only (the default)
sudo phenix-windows-partition --dry-run

# create p3, p4 and p5 after backing up the GPT
sudo phenix-windows-partition --apply --confirm MIGRATE

# rollback a previous metadata backup if needed
sudo phenix-windows-partition --restore /var/lib/phenix/windows-migration/<timestamp> --confirm RESTORE
```

If the kernel cannot expose the new partition nodes while the disk is mounted,
reboot after the migration before preparing the VM.

## VM storage isolation

`phenix-vm-disk` is a generic physical-partition-backed storage backend. It
builds a synthetic GPT disk with device-mapper:

- LBA 0-33 and the backup GPT tail come from a sparse metadata file copied from
  the physical GPT, preserving the disk GUID and every partition GUID.
- The shared ESP (p1) range is backed by an isolated 2 GiB virtual FAT32 EFI
  image, not the mounted physical `/boot`.
- The existing Linux partition (p2) and all gaps use the `zero` target. Guest
  writes to those ranges are discarded and can never reach NixOS.
- Only partition devices p3, p4 and p5 are mapped with linear targets. The
  whole NVMe disk and physical p1/p2 are never table sources.
- Before preparing, the backend refuses to proceed if a physical Windows
  partition is mounted, active swap, or held by another block device.

The libvirt qemu hook prepares the mapping before the guest starts and tears it
down after it stops. The launcher also prepares it explicitly before defining
the domain. `phenix-windows-vm status` and `validate` inspect the mapping.

## Virtualization module and VM

`phenix.virtualisation.enable` is the opt-in generic stack: QEMU/KVM, libvirtd
with swtpm, virt-manager, SPICE USB redirection, Secure Boot-capable OVMF with
Microsoft keys enrolled for the VM NVRAM template, and the default NAT network.
It does not reserve CPU or GPU resources.

The EliteBook VM uses Q35, 8 GiB RAM, 8 vCPUs with host CPU passthrough,
persistent domain UUID/firmware/TPM 2.0 CRB state, an AHCI SATA disk, QEMU user-mode NAT networking and SPICE USB redirection. It is defined without autostart
(`virtualisation.libvirtd.onBoot = "ignore"` and `virsh autostart --disable`).
Suspend-to-disk is disabled in the domain to discourage hibernation.

## Install and provision Windows

After activating the configuration and migrating the partitions:

```sh
# single command: prepare the isolated target, attach the configured ISO and
# open the graphical console. The disk is preferred first: the ISO is used on
# the initial boot only while the isolated EFI image has no Windows loader.
phenix-windows-vm setup
```

In Windows Setup choose custom installation and select the existing
198.9 GiB NTFS data partition. Do not delete or create partitions, and do not
select the EFI or Linux partitions. Windows writes its boot files into the
isolated virtual EFI image and its system files into p4 (and optional WinRE
into p5). After installation, fully shut Windows down from inside Windows.

```sh
# verifies the post-install synthetic GPT still matches physical GUIDs, checks
# that the VM and mapping are stopped, then copies EFI/Microsoft (and EFI/Boot
# if present) from the isolated image onto the shared physical /boot
sudo phenix-windows-vm provision-efi

# regenerate GRUB and discover Windows through os-prober
sudo nixos-rebuild switch --flake .#matthisk-elitebook-phenix

# clean reinstall: back up the isolated virtual EFI image and let Setup fall
# through from the empty disk to the ISO; format/select p4 inside Setup
phenix-windows-vm setup --reset-efi

# later, boot the installed VM without the ISO
phenix-windows-vm run

# stop the VM and tear down the mapping
phenix-windows-vm stop

# inspect state
phenix-windows-vm status
phenix-windows-vm validate
```

`provision-efi` rejects an already existing `/boot/EFI/Microsoft` unless
`--replace` is passed (a backup is kept under the VM state directory), never
touches `/boot/EFI/NixOS-boot`, and validates `bootmgfw.efi` and `BCD` before
moving files into place.

After `provision-efi` places the Windows loader on the shared physical ESP,
the next `nixos-rebuild switch` runs `os-prober` (with
`boot.loader.grub.useOSProber = true`) and adds the detected Windows entry to
the GRUB menu. The existing `NixOS-boot` EFI entry and boot priority are
unchanged. Until both native and VM boot have been verified, keep Windows Fast
Startup, hibernation and BitLocker disabled:

```powershell
powercfg /h off
reg add "HKLM\SYSTEM\CurrentControlSet\Control\Session Manager\Power" /v HiberbootEnabled /t REG_DWORD /d 0 /f
manage-bde -status
```

## Verification

`tests/test_windows_tools.py` checks layout math and table construction without
privileges. `tests/check-windows-storage-loop.py` exercises the real migration,
backup/restore and device-mapper backend against a disposable sparse loopback
disk; it requires root and loop device support and verifies that guest writes
to p2 never alter the backing file.
