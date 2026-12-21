# Boot presentation diagnostics

The shared boot policy uses systemd initrd and enables Plymouth, and suppresses
routine kernel, udev and systemd status messages without suppressing failures.
The Intel laptop loads i915 in the initrd to make DRM available to Plymouth
before the encrypted root prompt. Confirm this matches the laptop's actual
driver before installing on replacement hardware.

After a clean boot (without waiting in GRUB or at LUKS), compare:

```sh
cat /proc/cmdline
lspci -k | rg -i -A4 'VGA|Display|3D'
systemd-analyze time
systemd-analyze critical-chain display-manager.service
sudo journalctl -b -o short-monotonic | rg -i 'plymouth|drm|i915|greetd|cage|simpledrm|cryptsetup|switch-root'
sudo journalctl -b -p warning
```

The `rg` syntax also works when the shell aliases grep to ripgrep.
Device activation timestamps from systemd-analyze blame are not independent
durations that can be added together. The firmware, loader and initrd timings
include interactive delays.

Do not change Plymouth quit ordering until a timestamped journal identifies
where the splash is being lost. The graphical greeter does not yet manage
Plymouth itself; changing its ordering without a coordinated handoff risks
blocking the display manager.
