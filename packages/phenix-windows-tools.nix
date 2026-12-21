{ pkgs }:
let
  scripts = pkgs.runCommand "phenix-windows-scripts" { } ''
    mkdir -p "$out"
    cp ${./phenix_windows_common.py} "$out/phenix_windows_common.py"
    cp ${./phenix-vm-disk.py} "$out/phenix-vm-disk.py"
    cp ${./phenix-windows-partition.py} "$out/phenix-windows-partition.py"
    cp ${./phenix-windows-vm.py} "$out/phenix-windows-vm.py"
    cp ${./elitebook-845-g9-layout.json} "$out/elitebook-845-g9-layout.json"
  '';

  mkTool =
    {
      name,
      script,
      inputs,
      preamble ? "",
    }:
    pkgs.writeShellApplication {
      inherit name;
      runtimeInputs = [ pkgs.python3 ] ++ inputs;
      text = ''
        ${preamble}
        exec ${pkgs.python3}/bin/python3 ${scripts}/${script} "$@"
      '';
    };
in
{
  inherit scripts;

  partition = mkTool {
    name = "phenix-windows-partition";
    script = "phenix-windows-partition.py";
    inputs = [
      pkgs.coreutils
      pkgs.gptfdisk
      pkgs.systemd
      pkgs.util-linux
    ];
    preamble = ''
      export PHENIX_WINDOWS_LAYOUT=${scripts}/elitebook-845-g9-layout.json
    '';
  };

  vmDisk = mkTool {
    name = "phenix-vm-disk";
    script = "phenix-vm-disk.py";
    inputs = [
      pkgs.coreutils
      pkgs.dosfstools
      pkgs.kmod
      pkgs.lvm2
      pkgs.systemd
      pkgs.util-linux
    ];
  };

  windowsVm = mkTool {
    name = "phenix-windows-vm";
    script = "phenix-windows-vm.py";
    inputs = [
      pkgs.coreutils
      pkgs.libvirt
      pkgs.mtools
      pkgs.util-linux
      pkgs.virt-viewer
    ];
  };
}
