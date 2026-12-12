{
  nixpkgs,
  module,
  enabled ? true,
  startOn ? true,
  dedicated ? true,
  networkManager ? true,
}:
let
  eval = import (nixpkgs + "/nixos/lib/eval-config.nix") {
    system = "x86_64-linux";
    modules = [
      module
      ({ lib, ... }: {
        options.phenix.user.name = lib.mkOption { type = lib.types.str; };
        options.phenix.paths.secrets = lib.mkOption { type = lib.types.str; };
        config = {
          nixpkgs.config.allowUnfree = true;
          phenix = {
            user.name = "vpn-fixture";
            paths.secrets = "/run/example-secrets";
            nordvpn = {
              enable = enabled;
              connectByDefault = startOn;
              dedicatedIp = dedicated;
            };
          };
          users.users.vpn-fixture = {
            isNormalUser = true;
          };
          system.stateVersion = "25.11";
          networking.networkmanager.enable = networkManager;
          boot.loader.grub.enable = false;
          fileSystems."/" = {
            fsType = "tmpfs";
            device = "none";
          };
        };
      })
    ];
  };
  cfg = eval.config;
  svc = cfg.systemd.services.phenix-nordvpn;
in
{
  serviceDefined = cfg.systemd.services ? phenix-nordvpn;
  service =
    if !enabled then
      null
    else
      {
        inherit (svc)
          after
          wants
          requires
          wantedBy
          startLimitIntervalSec
          script
          ;
        inherit (svc.serviceConfig)
          User
          RuntimeDirectory
          RuntimeDirectoryMode
          RuntimeDirectoryPreserve
          Restart
          RestartSec
          ;
      };
  networkAssertion =
    !(builtins.any (
      a: !a.assertion && a.message == "phenix.nordvpn needs NetworkManager connectivity events."
    ) cfg.assertions);
  enabledByDefault = cfg.phenix.nordvpn.connectByDefault;
  dedicatedByDefault = cfg.phenix.nordvpn.dedicatedIp;
}
