{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.hardware.hpElitebookKbdBacklight;
in
{
  options.hardware.hpElitebookKbdBacklight.enable = lib.mkEnableOption "HP EliteBook 845 G9 keyboard backlight LED driver";

  config = lib.mkIf cfg.enable {
    boot.extraModulePackages = [
      (pkgs.callPackage ../../../packages/hp-elitebook-kbd-backlight.nix {
        kernel = config.boot.kernelPackages.kernel;
      })
    ];
    boot.kernelModules = [ "hp-elitebook-kbd-backlight" ];
  };
}
