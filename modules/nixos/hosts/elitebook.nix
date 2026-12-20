{ host }:
{ config, ... }:
let
  layout = builtins.fromJSON (builtins.readFile ../../../packages/elitebook-845-g9-layout.json);
  esp = builtins.head (builtins.filter (partition: partition.role == "esp") layout.partitions);
in
{
  imports = [
    ../hardware/elitebook.nix
    ../storage/elitebook.nix
    ../boot/elitebook.nix
    ../virtualisation.nix
    ../virtualisation/windows.nix
  ];

  networking.hostName = host.hostName;

  phenix = {
    host.role = host.role;

    de.hyprland = {
      displayManager.backend = "phenix";
      monitors = [
        {
          output = "eDP-1";
          mode = "1920x1200";
          position = "0x0";
          scale = 1;
        }
      ];
      enableRuntimeLuaImport = true;
    };

    nordvpn.technology = "OPENVPN";

    virtualisation = {
      enable = true;
      users = [ config.phenix.user.name ];

      windows = {
        enable = true;
        inherit layout;
        iso = "/run/media/matthisk/Ventoy/Win11_Pro_26H2_English_x64_WinUtil.iso";

        memoryMiB = 8192;
        vcpus = 8;
        machine = "q35";

        efiPartition = 1;
        physicalPartitions = [
          3
          4
          5
        ];
        maskedPartitions = [ 2 ];

        physicalEspPartuuid = esp.partuuid;
        physicalEspFsUuid = esp.filesystem_uuid;
      };
    };
  };
}
