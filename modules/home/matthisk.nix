{ inputs, inventory }:
{
  config,
  lib,
  osConfig ? null,
  pkgs,
  ...
}:
let
  system = pkgs.stdenv.hostPlatform.system;
  enableRuntimeLuaImport =
    osConfig != null
    && lib.attrByPath [
      "phenix"
      "de"
      "hyprland"
      "enableRuntimeLuaImport"
    ] false osConfig;
in
{
  imports = [
    (import ./context.nix { inherit inventory; })
    ./users-matthisk-base.nix
    (import ./users-matthisk-ssh.nix { inherit inventory; })
    ./dev-tools.nix
    ./git.nix
    inputs.phenix.homeModules.default
  ];

  config = {
    phenix.devTools.enable = true;

    home = {
      packages = with inputs.phenix.packages.${system}; [
        localsend
        nvim-nix
        phenix
        phenix-agent
        phenix-canvas
      ];
      sessionVariables.PHENIX_FLAKE = config.phenix.paths.flake;

      file.".config/hypr/nix-import.lua" = lib.mkIf enableRuntimeLuaImport {
        source = lib.mkForce (
          pkgs.runCommand "phenix-hyprland-nix-import-symlink" { } ''
            ln -s /run/phenix/hypr/nix-import.lua "$out"
          ''
        );
      };
    };
  };
}
