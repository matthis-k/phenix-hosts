{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.phenix.virtualisation;
in
{
  options.phenix.virtualisation = {
    enable = lib.mkEnableOption "the Phenix QEMU/KVM and libvirt virtualisation stack";

    users = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Interactive users allowed to manage libvirt guests without root.";
    };
  };

  config = lib.mkIf cfg.enable {
    boot.kernelModules = [ "dm_zero" ];

    virtualisation = {
      libvirtd = {
        enable = true;
        qemu = {
          package = pkgs.qemu_kvm;
          runAsRoot = true;
          swtpm.enable = true;
        };
        onBoot = "ignore";
        onShutdown = "shutdown";
      };

      spiceUSBRedirection.enable = true;
    };

    programs.virt-manager.enable = true;

    security.polkit.enable = true;

    environment = {
      systemPackages = [
        pkgs.virt-viewer
      ];
      etc = {
        "phenix/ovmf/OVMF_CODE.fd".source = pkgs.OVMFFull.firmware;
        "phenix/ovmf/OVMF_VARS.ms.fd".source = pkgs.OVMFFull.variablesMs;
      };
    };

    users.users = lib.genAttrs cfg.users (user: {
      extraGroups = [
        "libvirtd"
        "kvm"
      ];
    });

    # Libvirt's packaged default network is NAT. Ensure it is defined,
    # autostarted and active after libvirtd starts.
    systemd.services.phenix-libvirt-default-network = {
      description = "Ensure the libvirt default NAT network is active";
      wantedBy = [ "multi-user.target" ];
      wants = [ "libvirtd.service" ];
      after = [ "libvirtd.service" ];
      path = [
        pkgs.coreutils
        pkgs.gnugrep
        pkgs.libvirt
      ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
      };
      script = ''
        network_xml=/var/lib/libvirt/qemu/networks/default.xml
        if ! virsh -c qemu:///system net-info default >/dev/null 2>&1; then
          test -r "$network_xml"
          virsh -c qemu:///system net-define "$network_xml"
        fi
        virsh -c qemu:///system net-autostart default
        if ! virsh -c qemu:///system net-info default | grep -q '^Active:[[:space:]]*yes'; then
          virsh -c qemu:///system net-start default
        fi
      '';
    };
  };
}
