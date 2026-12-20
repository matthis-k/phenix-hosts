{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.phenix.virtualisation.windows;
  tools = pkgs.callPackage ../../../packages/phenix-windows-tools.nix { };
  layout =
    if cfg.layout ? disk then
      cfg.layout
    else
      {
        disk = {
          device = "";
          by_id = "";
          sector_size = 512;
          sector_count = 0;
          last_usable_lba = 0;
          gpt_guid = "";
        };
        partitions = [ ];
      };
  inherit (layout) disk;
  efiPartition = lib.findFirst (partition: partition.number == cfg.efiPartition) null (
    layout.partitions or [ ]
  );
  efiImageSizeBytes =
    if cfg.efiImageSizeBytes != null then
      cfg.efiImageSizeBytes
    else if efiPartition != null then
      efiPartition.sectors * disk.sector_size
    else
      0;
  efiImage = "${cfg.stateDir}/efi.img";
  metadataImage = "${cfg.stateDir}/gpt-metadata.img";
  storageConfigFile = "/etc/phenix/vms/${cfg.name}-storage.json";
  domainXmlFile = "/etc/phenix/vms/${cfg.name}.xml";

  diskName = baseNameOf disk.device;
  diskHasPartitionPSuffix = builtins.match ".*[0-9]" diskName != null;
  partitionPrefix = "${diskName}${lib.optionalString diskHasPartitionPSuffix "p"}";
  physicalNumbers =
    if cfg.physicalPartitions == [ ] then
      [ ]
    else
      [
        (lib.head cfg.physicalPartitions)
        (lib.last cfg.physicalPartitions)
      ];
  physicalKernelPattern =
    if physicalNumbers == [ ] then
      "${partitionPrefix}never"
    else if lib.head physicalNumbers == lib.last physicalNumbers then
      "${partitionPrefix}${toString (lib.head physicalNumbers)}"
    else
      "${partitionPrefix}[${toString (lib.head physicalNumbers)}-${toString (lib.last physicalNumbers)}]";

  storageConfig = {
    inherit (cfg) name;
    mapper_name = cfg.mapperName;
    state_dir = cfg.stateDir;
    device = if cfg.diskDevice != null then cfg.diskDevice else disk.by_id;
    inherit layout;
    efi_partition = cfg.efiPartition;
    inherit efiImageSizeBytes;
    efi_image = efiImage;
    metadata_image = metadataImage;
    physical_partitions = cfg.physicalPartitions;
    masked_partitions = cfg.maskedPartitions;
    mask_target = cfg.maskTarget;
  };

  runtimeConfig = {
    inherit (cfg) name;
    domain = cfg.name;
    domain_xml = domainXmlFile;
    storage_config = storageConfigFile;
    inherit (cfg) iso;
    state_dir = cfg.stateDir;
    efi_image = efiImage;
    physical_esp_mount = cfg.physicalEspMount;
    physical_esp_partuuid = cfg.physicalEspPartuuid;
    physical_esp_fs_uuid = cfg.physicalEspFsUuid;
    windows_boot_loader = cfg.windowsBootLoader;
    vm_disk_bin = lib.getExe tools.vmDisk;
    virsh_bin = "${pkgs.libvirt}/bin/virsh";
    virt_viewer_bin = "${pkgs.virt-viewer}/bin/virt-viewer";
  };

  domainXml = ''
    <domain type='kvm'>
      <name>${lib.escapeXML cfg.name}</name>
      <uuid>${cfg.domainUuid}</uuid>
      <memory unit='MiB'>${toString cfg.memoryMiB}</memory>
      <currentMemory unit='MiB'>${toString cfg.memoryMiB}</currentMemory>
      <vcpu placement='static'>${toString cfg.vcpus}</vcpu>
      <os>
        <type arch='x86_64' machine='${lib.escapeXML cfg.machine}'>hvm</type>
        <loader readonly='yes' secure='yes' type='pflash'>/etc/phenix/ovmf/OVMF_CODE.fd</loader>
        <nvram template='/etc/phenix/ovmf/OVMF_VARS.ms.fd'>/var/lib/libvirt/qemu/nvram/${cfg.name}_VARS.fd</nvram>
        <boot dev='hd'/>
      </os>
      <features>
        <acpi/>
        <apic/>
        <smm state='on'/>
        <hyperv mode='custom'>
          <relaxed state='on'/>
          <vapic state='on'/>
          <spinlocks state='on' retries='8191'/>
        </hyperv>
      </features>
      <cpu mode='host-passthrough' check='none' migratable='off'>
        <topology sockets='1' dies='1' cores='${toString cfg.vcpus}' threads='1'/>
      </cpu>
      <clock offset='localtime'>
        <timer name='rtc' tickpolicy='catchup'/>
        <timer name='pit' tickpolicy='delay'/>
        <timer name='hpet' present='no'/>
      </clock>
      <on_poweroff>destroy</on_poweroff>
      <on_reboot>restart</on_reboot>
      <on_crash>destroy</on_crash>
      <pm>
        <suspend-to-mem enabled='no'/>
        <suspend-to-disk enabled='no'/>
      </pm>
      <devices>
        <controller type='sata' index='0'/>
        <controller type='usb' index='0' model='qemu-xhci' ports='8'/>
        <disk type='block' device='disk'>
          <driver name='qemu' type='raw' cache='none' io='native'/>
          <source dev='/dev/mapper/${lib.escapeXML cfg.mapperName}'/>
          <target dev='sda' bus='sata'/>
        </disk>
        <interface type='network'>
          <source network='${lib.escapeXML cfg.network}'/>
          <model type='e1000e'/>
        </interface>
        <tpm model='tpm-crb'>
          <backend type='emulator' version='2.0' persistent_state='yes'/>
        </tpm>
        <graphics type='spice' autoport='yes' listen='127.0.0.1'>
          <listen type='address' address='127.0.0.1'/>
        </graphics>
        <video>
          <model type='vga' vram='16384' heads='1' primary='yes'/>
        </video>
        <input type='tablet' bus='usb'/>
        <input type='keyboard' bus='ps2'/>
        <input type='mouse' bus='ps2'/>
        <redirdev bus='usb' type='spicevmc'/>
        <redirdev bus='usb' type='spicevmc'/>
        <memballoon model='none'/>
      </devices>
    </domain>
  '';
in
{
  options.phenix.virtualisation.windows = {
    enable = lib.mkEnableOption "a physical-partition-backed Windows VM";

    name = lib.mkOption {
      type = lib.types.str;
      default = "windows-11";
      description = "Libvirt domain and VM state name.";
    };

    domainUuid = lib.mkOption {
      type = lib.types.str;
      default = "cfa3217f-eb3b-4a73-ac37-46f964e767e5";
      description = "Stable libvirt domain UUID used for persistent firmware/TPM state.";
    };

    memoryMiB = lib.mkOption {
      type = lib.types.ints.positive;
      default = 6144;
      description = "Guest RAM in MiB.";
    };

    vcpus = lib.mkOption {
      type = lib.types.ints.positive;
      default = 6;
      description = "Number of guest vCPUs.";
    };

    machine = lib.mkOption {
      type = lib.types.str;
      default = "q35";
      description = "QEMU machine type.";
    };

    iso = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Default Windows installation ISO.";
    };

    layout = lib.mkOption {
      type = lib.types.attrsOf lib.types.anything;
      default = { };
      description = "Physical disk and partition layout describing the Windows disk.";
    };

    diskDevice = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Optional physical disk device override (defaults to layout.disk.by_id).";
    };

    mapperName = lib.mkOption {
      type = lib.types.str;
      default = "phenix-vm-${config.phenix.virtualisation.windows.name}";
      description = "Device-mapper name used for the synthetic Windows disk.";
    };

    stateDir = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/phenix/vms/${config.phenix.virtualisation.windows.name}";
      description = "Persistent state directory for the virtual disk metadata and EFI image.";
    };

    efiPartition = lib.mkOption {
      type = lib.types.ints.positive;
      default = 1;
      description = "Partition number of the shared physical ESP described by the layout.";
    };

    efiImageSizeBytes = lib.mkOption {
      type = lib.types.nullOr lib.types.ints.positive;
      default = null;
      description = "Isolated virtual EFI image size; defaults to the layout ESP size.";
    };

    physicalPartitions = lib.mkOption {
      type = lib.types.listOf lib.types.ints.positive;
      default = [
        3
        4
        5
      ];
      description = "Physical Windows partitions exposed through the synthetic disk.";
    };

    maskedPartitions = lib.mkOption {
      type = lib.types.listOf lib.types.ints.positive;
      default = [ 2 ];
      description = "Partitions masked by a non-storage device-mapper target.";
    };

    maskTarget = lib.mkOption {
      type = lib.types.enum [
        "zero"
        "error"
      ];
      default = "zero";
      description = "Device-mapper target used for masked ranges.";
    };

    physicalEspMount = lib.mkOption {
      type = lib.types.str;
      default = "/boot";
      description = "Mountpoint of the shared physical ESP on the host.";
    };

    physicalEspPartuuid = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Expected PARTUUID of the shared physical ESP.";
    };

    physicalEspFsUuid = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Expected filesystem UUID of the shared physical ESP.";
    };

    windowsBootLoader = lib.mkOption {
      type = lib.types.str;
      default = "/EFI/Microsoft/Boot/bootmgfw.efi";
      description = "Windows UEFI loader path on the shared physical ESP.";
    };

    chainload = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Add a GRUB chainload entry for Windows without changing boot priority.";
    };

    network = lib.mkOption {
      type = lib.types.str;
      default = "default";
      description = "Libvirt NAT network name.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = config.phenix.virtualisation.enable;
        message = "phenix.virtualisation.windows.enable requires phenix.virtualisation.enable.";
      }
      {
        assertion = cfg.layout ? disk && (cfg.layout ? partitions);
        message = "phenix.virtualisation.windows.layout must describe the physical disk and partitions.";
      }
      {
        assertion =
          cfg.layout ? partitions && cfg.layout.partitions != [ ] && cfg.physicalPartitions != [ ];
        message = "phenix.virtualisation.windows requires Windows physical partitions.";
      }
      {
        assertion = cfg.machine == "q35";
        message = "The Windows VM requires the q35 machine type for Secure Boot and TPM CRB.";
      }
    ];

    environment = {
      systemPackages = [
        tools.partition
        tools.vmDisk
        tools.windowsVm
      ];
      etc = {
        "phenix/vms/${cfg.name}.xml" = {
          text = domainXml;
          mode = "0644";
        };
        "phenix/vms/${cfg.name}-storage.json" = {
          text = builtins.toJSON storageConfig;
          mode = "0644";
        };
        "phenix/vms/${cfg.name}.json" = {
          text = builtins.toJSON runtimeConfig;
          mode = "0644";
        };
      };
    };

    services.udev.extraRules = ''
      # Keep the physical Windows partitions and the VM-only mapper out of udisks.
      SUBSYSTEM=="block", KERNEL=="${physicalKernelPattern}", ENV{UDISKS_IGNORE}="1", ENV{UDISKS_AUTO}="0"
      SUBSYSTEM=="block", ENV{DM_NAME}=="${cfg.mapperName}", ENV{UDISKS_IGNORE}="1", ENV{UDISKS_AUTO}="0"
    '';

    boot.loader.grub.extraEntries = lib.mkIf cfg.chainload (
      lib.mkAfter ''
        menuentry "Windows 11" --class windows --class os {
          insmod part_gpt
          insmod fat
          insmod chain
          search --no-floppy --file --set=root ${cfg.windowsBootLoader}
          chainloader ${cfg.windowsBootLoader}
        }
      ''
    );

    virtualisation.libvirtd.hooks.qemu.${cfg.name} = pkgs.writeShellApplication {
      name = "phenix-vm-${cfg.name}-hook";
      runtimeInputs = [
        pkgs.coreutils
        tools.vmDisk
      ];
      text = ''
        domain="$3"
        if [ "$domain" != "${cfg.name}" ]; then
          exit 0
        fi
        case "$1 $2" in
          "prepare begin")
            ${lib.getExe tools.vmDisk} --config ${storageConfigFile} prepare
            ;;
          "release end")
            ${lib.getExe tools.vmDisk} --config ${storageConfigFile} teardown
            ;;
        esac
      '';
    };

    systemd.services."phenix-vm-${cfg.name}-state" = {
      description = "Initialize persistent firmware state for ${cfg.name}";
      wantedBy = [ "multi-user.target" ];
      before = [ "phenix-vm-${cfg.name}-define.service" ];
      path = [ pkgs.coreutils ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
      };
      script = ''
        install -d -m 0700 ${cfg.stateDir}
        install -d -m 0755 /var/lib/libvirt/qemu/nvram
        if [ ! -e /var/lib/libvirt/qemu/nvram/${cfg.name}_VARS.fd ]; then
          install -m 0600 /etc/phenix/ovmf/OVMF_VARS.ms.fd /var/lib/libvirt/qemu/nvram/${cfg.name}_VARS.fd
        fi
      '';
    };

    systemd.services."phenix-vm-${cfg.name}-define" = {
      description = "Define the ${cfg.name} libvirt domain without autostart";
      wantedBy = [ "multi-user.target" ];
      wants = [ "libvirtd.service" ];
      after = [
        "libvirtd.service"
        "phenix-libvirt-default-network.service"
        "phenix-vm-${cfg.name}-state.service"
      ];
      path = [
        pkgs.libvirt
      ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
      };
      script = ''
        ${pkgs.libvirt}/bin/virsh -c qemu:///system define ${domainXmlFile}
        ${pkgs.libvirt}/bin/virsh -c qemu:///system autostart --disable ${cfg.name} >/dev/null 2>&1 || true
      '';
    };
  };
}
