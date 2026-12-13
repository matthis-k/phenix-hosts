{ pkgs, ... }:
let
  prepareMedia = pkgs.writeShellApplication {
    name = "prepare-user-media";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.acl
    ];
    text = ''
      user="$(id -nu -- "$1")"
      dir="/run/media/$user"

      install -d -m 0755 /run/media
      install -d -m 0750 "$dir"
      # Match UDisks: root owns the mount directory; the user may list/traverse it.
      setfacl -m "u:$1:rx" "$dir"
    '';
  };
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
