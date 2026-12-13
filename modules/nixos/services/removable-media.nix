{ pkgs, ... }:
let
  prepareMedia = import ../../../packages/prepare-user-media.nix { inherit pkgs; };
in
{
  services.udisks2 = {
    enable = true;
    mountOnMedia = false;
  };

  # Run as root before the user manager starts. Failure must not prevent login.
  systemd.services."user@" = {
    overrideStrategy = "asDropin";
    serviceConfig.ExecStartPre = [ "-+${prepareMedia}/bin/prepare-user-media %i" ];
  };

  home-manager.sharedModules = [
    (
      { config, ... }:
      {
        home.file.media.source = config.lib.file.mkOutOfStoreSymlink "/run/media/${config.home.username}";

        services.udiskie = {
          enable = true;
          automount = true;
          tray = "never";
        };
      }
    )
  ];
}
