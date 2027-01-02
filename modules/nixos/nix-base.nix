{ inputs }:
{
  config,
  lib,
  ...
}:
{
  nixpkgs.config = {
    allowUnfree = true;
    allowUnfreePredicate = _: true;
    cudaSupport = true;
  };

  nix = {
    registry = lib.mapAttrs (_: flake: { inherit flake; }) (
      lib.filterAttrs (_: value: lib.isType "flake" value) inputs
    );

    nixPath = [ "/etc/nix/path" ];

    gc = {
      automatic = true;
      dates = "weekly";
      options = "--delete-older-than 14d";
    };

    optimise = {
      automatic = true;
      dates = [ "weekly" ];
    };

    settings = {
      auto-optimise-store = true;
      # No user is in `trusted-users`. A trusted user can become root through the
      # daemon, and so could every program that runs as that user. Building needs
      # no trust. But the daemon ignores the caches that a flake names, so the
      # one of the phenix flake is here.
      substituters = [ "https://hyprland.cachix.org" ];
      trusted-public-keys = [
        "hyprland.cachix.org-1:a7pgxzMz7+chwVL3/pzj6jIBMioiJM7ypFP8PwtkuGc="
      ];
      experimental-features = [
        "nix-command"
        "flakes"
        "pipe-operators"
      ];
    };
  };

  environment.etc = lib.mapAttrs' (name: value: {
    name = "nix/path/${name}";
    value.source = value.flake;
  }) config.nix.registry;

  programs.nix-ld.enable = true;
}
