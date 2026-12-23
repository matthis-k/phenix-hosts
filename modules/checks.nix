# Every build and test CI runs. `nix flake check` runs the same set locally.
{
  lib,
  self,
  ...
}:
{
  perSystem =
    {
      pkgs,
      self',
      system,
      ...
    }:
    let
      inherit (import ./inventory.nix) hosts;
      configurations = self.nixosConfigurations;
      source = lib.cleanSource ../.;

      # The evaluated value, without building what it refers to. A failed
      # assertion fails evaluation of the check.
      evaluation = name: value: pkgs.writeText name (builtins.unsafeDiscardStringContext value);

      python =
        name: script:
        pkgs.runCommand name { nativeBuildInputs = [ pkgs.python3 ]; } ''
          cp -r ${source} source
          chmod -R u+w source
          cd source
          ${script}
          touch "$out"
        '';

      hostEvaluations = lib.mapAttrs' (
        name: configuration:
        lib.nameValuePair "host-${name}" (
          evaluation "host-${name}" configuration.config.system.build.toplevel.drvPath
        )
      ) configurations;
    in
    {
      checks = lib.optionalAttrs (system == "x86_64-linux") (
        hostEvaluations
        // {
          workstation-laptop = evaluation "workstation-laptop" (
            import ../tests/check-workstation.nix "laptop" configurations
          );
          workstation-desktop = evaluation "workstation-desktop" (
            import ../tests/check-workstation.nix "desktop" configurations
          );
          windows-vm = evaluation "windows-vm" (import ../tests/check-windows-vm.nix configurations);

          prepare-user-media = import ../packages/prepare-user-media.nix {
            inherit (configurations.${hosts.laptop.hostName}) pkgs;
          };
          inherit (self'.packages) phenix-windows-partition phenix-vm-disk phenix-windows-vm;

          windows-tools-tests = python "windows-tools-tests" ''
            python3 -B -m py_compile \
              packages/phenix_windows_common.py \
              packages/phenix-windows-partition.py \
              packages/phenix-vm-disk.py \
              packages/phenix-windows-vm.py \
              tests/test_windows_tools.py
            python3 -B -m unittest discover -s tests -p test_windows_tools.py
          '';
          nordvpn-reconcile-tests = python "nordvpn-reconcile-tests" ''
            python3 -B -m unittest discover -s tests -p test_nordvpn_reconcile.py
          '';
        }
      );
    };
}
