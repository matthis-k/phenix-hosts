configurations:
let
  inventory = import ../modules/inventory.nix;
  host = inventory.hosts.elitebook;
  cfg = configurations.${host.hostName}.config;
  layout = builtins.fromJSON (builtins.readFile ../packages/elitebook-845-g9-layout.json);
  partitions = cfg.disko.devices.disk.main.content.partitions;
  windows = cfg.phenix.virtualisation.windows;
  domainXml = cfg.environment.etc."phenix/vms/windows-11.xml".text;
  storageConfig = builtins.fromJSON cfg.environment.etc."phenix/vms/windows-11-storage.json".text;
  runtimeConfigText = cfg.environment.etc."phenix/vms/windows-11.json".text;
  byRole = builtins.listToAttrs (
    map (partition: {
      name = partition.role;
      value = partition;
    }) layout.partitions
  );
  inherit (byRole) esp;
  inherit (byRole) linux;
  msr = byRole.windows-msr;
  data = byRole.windows-data;
  recovery = byRole.windows-recovery;
in
assert cfg.networking.hostName == "matthisk-elitebook-phenix";
assert cfg.phenix.host.role == "laptop";
assert (builtins.head cfg.phenix.de.hyprland.monitors).output == "eDP-1";
assert (builtins.head cfg.phenix.de.hyprland.monitors).mode == "1920x1200";
assert cfg.disko.devices.disk.main.device == layout.disk.by_id;
assert partitions.ESP.start == toString esp.start_lba;
assert partitions.ESP.end == toString esp.end_lba;
assert partitions.ESP.type == esp.type_guid;
assert partitions.ESP.uuid == esp.partuuid;
assert partitions.ESP.content.type == "filesystem";
assert partitions.ESP.content.mountpoint == "/boot";
assert partitions.luks.start == toString linux.start_lba;
assert partitions.luks.end == toString linux.end_lba;
assert partitions.luks.type == linux.type_guid;
assert partitions.luks.uuid == linux.partuuid;
assert partitions.luks.content.type == "luks";
assert partitions.luks.content.content.type == "btrfs";
assert partitions.windowsMSR.start == toString msr.start_lba;
assert partitions.windowsMSR.end == toString msr.end_lba;
assert partitions.windowsMSR.type == msr.type_guid;
assert partitions.windowsMSR.uuid == msr.partuuid;
assert partitions.windowsMSR.content == null;
assert partitions.windowsData.start == toString data.start_lba;
assert partitions.windowsData.end == toString data.end_lba;
assert partitions.windowsData.type == data.type_guid;
assert partitions.windowsData.uuid == data.partuuid;
assert partitions.windowsData.content == null;
assert partitions.windowsRecovery.start == toString recovery.start_lba;
assert partitions.windowsRecovery.end == toString recovery.end_lba;
assert partitions.windowsRecovery.type == recovery.type_guid;
assert partitions.windowsRecovery.uuid == recovery.partuuid;
assert partitions.windowsRecovery.content == null;
assert
  partitions.windowsRecovery.attributes == [
    0
    63
  ];
assert cfg.fileSystems."/boot".device == "/dev/disk/by-uuid/9067-7CC2";
assert cfg.fileSystems."/".fsType == "btrfs";
assert cfg.fileSystems."/home".options == [ "subvol=home" ];
assert builtins.elem "subvol=nix" cfg.fileSystems."/nix".options;
assert
  builtins.length (builtins.filter (option: option == "subvol=nix") cfg.fileSystems."/nix".options)
  == 1;
assert cfg.boot.loader.grub.enable;
assert cfg.boot.loader.grub.efiSupport;
assert cfg.boot.loader.grub.device == "nodev";
assert cfg.boot.loader.grub.default == "saved";
assert cfg.boot.loader.efi.canTouchEfiVariables;
assert cfg.boot.loader.grub.useOSProber;
assert cfg.boot.loader.grub.extraEntries == "";
assert cfg.zramSwap.enable;
assert cfg.zramSwap.memoryPercent == 25;
assert cfg.virtualisation.libvirtd.enable;
assert cfg.virtualisation.libvirtd.onBoot == "ignore";
assert cfg.virtualisation.libvirtd.qemu.swtpm.enable;
assert cfg.programs.virt-manager.enable;
assert cfg.virtualisation.spiceUSBRedirection.enable;
assert cfg.virtualisation.libvirtd.hooks.qemu ? windows-11;
assert
  builtins.match ".*/bin/phenix-vm-windows-11-hook" (
    toString cfg.virtualisation.libvirtd.hooks.qemu.windows-11
  ) != null;
assert builtins.elem "libvirtd" cfg.users.users.matthisk.extraGroups;
assert builtins.elem "kvm" cfg.users.users.matthisk.extraGroups;
assert windows.enable;
assert windows.memoryMiB == 8192;
assert windows.vcpus == 8;
assert windows.machine == "q35";
assert windows.efiPartition == 1;
assert
  windows.physicalPartitions == [
    3
    4
    5
  ];
assert windows.maskedPartitions == [ 2 ];
assert storageConfig.efi_partition == 1;
assert
  storageConfig.physical_partitions == [
    3
    4
    5
  ];
assert storageConfig.masked_partitions == [ 2 ];
assert storageConfig.mapper_name == "phenix-vm-windows-11";
assert storageConfig.device == layout.disk.by_id;
assert builtins.match ".*\"physical_esp_partuuid\":\"${esp.partuuid}\".*" runtimeConfigText != null;
assert builtins.match ".*\"physical_esp_fs_uuid\":\"9067-7CC2\".*" runtimeConfigText != null;
assert
  builtins.match ".*\"iso\":\"/run/media/matthisk/Ventoy/Win11_Pro_26H2_English_x64_WinUtil.iso\".*" runtimeConfigText
  != null;
assert builtins.match ".*<memory unit='MiB'>8192</memory>.*" domainXml != null;
assert builtins.match ".*<vcpu placement='static'>8</vcpu>.*" domainXml != null;
assert builtins.match ".*machine='q35'.*" domainXml != null;
assert builtins.match ".*mode='host-passthrough'.*" domainXml != null;
assert builtins.match ".*<controller type='sata' index='0'/>.*" domainXml != null;
assert builtins.match ".*<target dev='sda' bus='sata'/>.*" domainXml != null;
assert builtins.match ".*<tpm model='tpm-crb'>.*" domainXml != null;
assert builtins.match ".*persistent_state='yes'.*" domainXml != null;
assert builtins.match ".*secure='yes'.*" domainXml != null;
assert builtins.match ".*OVMF_VARS.ms.fd.*" domainXml != null;
assert builtins.match ".*<interface type='user'>.*" domainXml != null;
assert builtins.match ".*<source network='default'/>.*" domainXml == null;
assert builtins.match ".*<model type='vga'[^>]*edid='on'>.*" domainXml != null;
assert builtins.match ".*<resolution x='1920' y='1200'/>.*" domainXml != null;
assert builtins.match ".*<vpindex state='on'/>.*" domainXml != null;
assert builtins.match ".*<timer name='hypervclock' present='yes'/>.*" domainXml != null;
assert builtins.match ".*<image compression='lz'/>.*" domainXml != null;
assert builtins.match ".*<streaming mode='off'/>.*" domainXml != null;
assert builtins.match ".*<source dev='/dev/mapper/phenix-vm-windows-11'/>.*" domainXml != null;
assert builtins.match ".*<hostdev.*" domainXml == null;
assert builtins.match ".*/dev/nvme0n1.*" domainXml == null;
assert builtins.match ".*autostart.*" domainXml == null;
cfg.system.build.toplevel.drvPath
