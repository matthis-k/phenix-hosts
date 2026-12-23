{ inputs, inventory }:
{ config, lib, ... }:
{
  imports = [
    inputs.disko.nixosModules.disko
    inputs.phenix-de.nixosModules.default
    (import ./context.nix { inherit inventory; })
    (import ./home-manager.nix { inherit inputs; })
    (import ./sops.nix { inherit inputs; })
    (import ./nix-base.nix { inherit inputs; })
    ./localsend.nix
    ./services/removable-media.nix
    ./services/nordvpn.nix
    ./locale-de-en.nix
    ./audio-pipewire.nix
    ./sudo-wheel-passwordless.nix
    ./networking.nix
    ./dev-mode.nix
  ];

  phenix.sops.enable = true;

  phenix.nordvpn.enable = true;

  sops.secrets.nordvpn_token = {
    format = "binary";
    mode = "0400";
    owner = config.phenix.user.name;
    path = "${config.phenix.paths.secrets}/nordvpn_token";
    sopsFile = ../../secrets/nordvpn_token;
  };

  services.displayManager = {
    autoLogin = {
      # The laptop is encrypted and uses automatic session startup after unlock.
      # Keep the desktop's login policy unchanged unless explicitly enabled.
      enable = lib.mkDefault (config.phenix.host.role == "laptop");
      user = lib.mkDefault config.phenix.user.name;
    };
    phenix.enable = true;
  };

  programs.phenix-lock = {
    enable = true;
    background = "blurred";
  };

  # Applications such as Phenix AI keep sign-ins in the Secret Service. Signing in
  # with a password unlocks it; after autologin or a fingerprint it asks once.
  services.gnome = {
    gnome-keyring.enable = true;
    # SSH keys stay with the existing agent.
    gcr-ssh-agent.enable = false;
  };

  system.stateVersion = config.phenix.versions.nixos;

  boot.zfs.forceImportRoot = false;

  environment.sessionVariables.PHENIX_HOST = config.networking.hostName;
}
