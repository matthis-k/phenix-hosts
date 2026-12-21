{
  config,
  lib,
  ...
}:
let
  layout = builtins.fromJSON (builtins.readFile ../../../packages/elitebook-845-g9-layout.json);
  byRole = lib.listToAttrs (
    map (partition: lib.nameValuePair partition.role partition) layout.partitions
  );
  inherit (byRole) esp;
  inherit (byRole) linux;
  windowsMSR = byRole.windows-msr;
  windowsData = byRole.windows-data;
  windowsRecovery = byRole.windows-recovery;

  mkPartition = partition: {
    inherit (partition) priority;
    start = toString partition.start_lba;
    end = toString partition.end_lba;
    alignment = 1;
    type = partition.type_guid;
    uuid = partition.partuuid;
    inherit (partition) label;
    attributes = partition.attributes or [ ];
  };
in
{
  # This describes the disk layout without formatting anything. The Windows
  # partitions intentionally have no content so Disko never creates or mounts a
  # filesystem there. The guarded migration tool creates only these partitions
  # inside the existing unallocated region.
  disko.devices = {
    disk.main = {
      type = "disk";
      device = layout.disk.by_id;
      content = {
        type = "gpt";
        partitions = {
          ESP = mkPartition esp // {
            content = {
              type = "filesystem";
              device = "/dev/disk/by-uuid/${esp.filesystem_uuid}";
              format = "vfat";
              inherit (esp) mountpoint;
              mountOptions = esp.mount_options;
            };
          };

          luks = mkPartition linux // {
            content = {
              type = "luks";
              name = linux.luks_name;
              settings.allowDiscards = true;
              content = {
                type = "btrfs";
                extraArgs = [ "-f" ];
                mountpoint = "/";
                subvolumes = {
                  home = {
                    name = "home";
                    mountpoint = "/home";
                    mountOptions = [ ];
                  };
                  nix = {
                    name = "nix";
                    mountpoint = "/nix";
                    mountOptions = [ ];
                  };
                };
              };
            };
          };

          windowsMSR = mkPartition windowsMSR;
          windowsData = mkPartition windowsData;
          windowsRecovery = mkPartition windowsRecovery;
        };
      };
    };
  };

  assertions = [
    {
      assertion =
        let
          partitions = config.disko.devices.disk.main.content.partitions;
        in
        builtins.length (builtins.attrValues partitions) == 5
        && partitions.windowsMSR.content == null
        && partitions.windowsData.content == null
        && partitions.windowsRecovery.content == null;
      message = "EliteBook Disko layout must leave Windows partitions unmanaged.";
    }
  ];
}
