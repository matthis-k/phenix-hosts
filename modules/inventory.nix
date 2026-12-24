let
  localDomain = "local";
  primaryUser = "matthisk";

  users = {
    matthisk = rec {
      name = primaryUser;
      homeDirectory = "/home/${name}";
      stateVersion = "26.05";

      git = {
        name = "matthis-k";
        email = "matthis.kaelble@gmail.com";
      };

      workspace = rec {
        root = "${homeDirectory}/phenix";
        repositories = "${root}/repos";
        flake = "${repositories}/phenix-hosts";
        desktop = "${repositories}/phenix/desktop";
      };
    };
  };

  mkHost = role: hostName: {
    inherit hostName role;
    localHostName = "${hostName}.${localDomain}";
  };
in
{
  inherit localDomain primaryUser users;

  nixosStateVersion = "25.11";
  secretDirectory = "/run/secrets";

  hosts = {
    laptop = mkHost "laptop" "matthisk-laptop-phenix";
    desktop = mkHost "desktop" "matthisk-desktop-phenix";
    elitebook = mkHost "laptop" "matthisk-elitebook-phenix";
  };
}
