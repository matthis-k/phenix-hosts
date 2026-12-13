{ config, lib, ... }:
let
  user = config.phenix.user;
  secretPath = name: "${config.phenix.paths.secrets}/${name}";
  homeNetworkPublicKey = builtins.readFile ../../secrets/home_network_id.pub;
  loginHashName = "${config.phenix.host.role}_login_hash";
  loginHashFile = ../../secrets + "/${loginHashName}";
  provisioned = config.phenix.sops.enable && builtins.pathExists loginHashFile;
  managedHash = !config.users.mutableUsers && provisioned;
  account = config.users.users.${user.name};
in
{
  # Preserve an existing local laptop password unless the owner supplies a
  # declarative hash. An explicit standard NixOS setting takes precedence.
  users.mutableUsers = lib.mkDefault (config.phenix.host.role == "laptop" && !provisioned);

  warnings =
    lib.optional
      (
        (config.services.displayManager.phenix.enable or false)
        && !config.users.mutableUsers
        && account.hashedPassword == "!"
        && account.hashedPasswordFile == null
      )
      "Password sign-in and unlock are disabled for ${user.name}. Provision secrets/${loginHashName} before relying on the greeter or lock screen.";

  users.users.${user.name} = {
    isNormalUser = true;
    # Leave mutable accounts entirely to passwd and the system PAM stack.
    hashedPassword = lib.mkIf (!config.users.mutableUsers && !managedHash) "!";
    hashedPasswordFile = lib.mkIf managedHash config.sops.secrets.${loginHashName}.path;
    description = user.name;
    openssh.authorizedKeys.keys = [ homeNetworkPublicKey ];
    extraGroups = [
      "networkmanager"
      "wheel"
      "video"
      "audio"
    ];
  };

  services.openssh = {
    enable = true;
    settings = {
      KbdInteractiveAuthentication = false;
      PasswordAuthentication = false;
    };
  };

  sops.secrets = {
    ${loginHashName} = lib.mkIf managedHash {
      format = "binary";
      mode = "0400";
      neededForUsers = true;
      sopsFile = loginHashFile;
    };

    home_network_id = {
      format = "binary";
      mode = "0600";
      owner = user.name;
      path = secretPath "home_network_id";
      sopsFile = ../../secrets/home_network_id;
    };

    github_id = {
      format = "binary";
      mode = "0600";
      owner = user.name;
      path = secretPath "github_id";
      sopsFile = ../../secrets/github_id;
    };

    github_token = {
      format = "binary";
      mode = "0600";
      owner = user.name;
      path = secretPath "github_token";
      sopsFile = ../../secrets/github_token;
    };
  };

  security.sudo.extraRules = lib.mkAfter [
    {
      users = [ user.name ];
      commands = [
        {
          command = "/run/current-system/sw/bin/cat /var/lib/sops-nix/key.txt";
          options = [ "PASSWD" ];
        }
      ];
    }
  ];
}
