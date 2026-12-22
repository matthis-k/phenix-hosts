{ inputs, ... }:
{
  perSystem =
    { pkgs, system, ... }:
    let
      inherit (import ./inventory.nix) hosts;
      windowsTools = pkgs.callPackage ../packages/phenix-windows-tools.nix { };
      maintenanceLib = inputs.phenix-flake-ci.lib;
      repositoryRoot = ''
        repo_root="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
        cd "$repo_root"
      '';

      sourceCi = {
        enable = true;
        stage = "source";
        name = "Source";
        timeoutMinutes = 30;
      };
      productCi = {
        enable = true;
        stage = "product";
        name = "Product";
        timeoutMinutes = 120;
        needs = [ "source" ];
      };

      maintenance = maintenanceLib.mkMaintenance {
        name = "maintenance";
        description = "Phenix host configuration maintenance";
        ci.github = {
          enable = true;
          outputName = "phenix-maintenance";
        };
        commands = {
          all = {
            description = "Run the complete validation graph";
            exec = ''
              "$0" check
              "$0" test
            '';
          };

          check = {
            description = "Run source validation";
            order = [
              "nix-format"
              "statix"
              "deadnix"
              "actionlint"
              "workflow-sync"
              "pin-policy"
            ];
            commands = {
              pin-policy = maintenanceLib.mkPinPolicyCommand {
                owner = "matthis-k";
                repoPattern = "^phenix";
                checks = [
                  "branch"
                  "shared"
                ];
                mode = "report";
                sharedInput = "phenix-pins";
                independentInputs = inputs.phenix-pins.lib.independentNixpkgs;
              };

              nix-format = {
                description = "Nix formatting";
                ci = sourceCi // {
                  stepName = "Nix formatting";
                };
                runtimeInputs = pkgs: [
                  pkgs.findutils
                  pkgs.git
                  pkgs.nixfmt
                ];
                exec = ''
                  ${repositoryRoot}
                  find . -type f -name '*.nix' \
                    -not -path './.git/*' \
                    -not -path './devenv/*' \
                    -not -path './result*/*' \
                    -print0 |
                    xargs -0 -r nixfmt --check
                '';
              };

              statix = {
                description = "Nix static analysis";
                ci = sourceCi // {
                  stepName = "Statix";
                };
                runtimeInputs = pkgs: [
                  pkgs.git
                  pkgs.statix
                ];
                exec = ''
                  ${repositoryRoot}
                  statix check --ignore '.git/**'
                '';
              };

              deadnix = {
                description = "Unused Nix code";
                ci = sourceCi // {
                  stepName = "Deadnix";
                };
                runtimeInputs = pkgs: [
                  pkgs.deadnix
                  pkgs.git
                ];
                exec = ''
                  ${repositoryRoot}
                  deadnix --fail --no-lambda-arg --no-lambda-pattern-names
                '';
              };

              actionlint = {
                description = "GitHub Actions syntax";
                ci = sourceCi // {
                  stepName = "Actionlint";
                };
                runtimeInputs = pkgs: [
                  pkgs.actionlint
                  pkgs.findutils
                  pkgs.git
                ];
                exec = ''
                  ${repositoryRoot}
                  find .github/workflows -type f \
                    \( -name '*.yml' -o -name '*.yaml' \) -print0 |
                    xargs -0 -r actionlint
                '';
              };

              workflow-sync = {
                description = "Committed workflow matches the maintenance declaration";
                ci = sourceCi // {
                  stepName = "Generated workflow";
                };
                runtimeInputs = pkgs: [
                  pkgs.diffutils
                  pkgs.git
                  pkgs.nix
                ];
                exec = ''
                  ${repositoryRoot}
                  system="$(nix eval --impure --raw --expr builtins.currentSystem)"
                  generated="$(mktemp)"
                  trap 'rm -f "$generated"' EXIT
                  nix eval --raw \
                    ".#packages.$system.phenix-maintenance.phenixMaintenance.ci.github.workflow" \
                    > "$generated"
                  diff -u .github/workflows/ci.yml "$generated"
                '';
              };
            };
          };

          test = {
            description = "Run host and product acceptance checks";
            order = [
              "flake"
              "hosts"
              "windows"
              "nordvpn"
              "agent-boundary"
            ];
            commands = {
              flake = {
                description = "Evaluate the complete flake";
                ci = productCi // {
                  stepName = "Flake check";
                };
                runtimeInputs = pkgs: [
                  pkgs.git
                  pkgs.nix
                ];
                exec = ''
                  ${repositoryRoot}
                  nix flake check --accept-flake-config --print-build-logs --keep-going
                '';
              };

              hosts = {
                description = "Evaluate host configurations and login media checks";
                ci = productCi // {
                  stepName = "Host and media checks";
                };
                runtimeInputs = pkgs: [
                  pkgs.age
                  pkgs.bash
                  pkgs.coreutils
                  pkgs.git
                  pkgs.gnugrep
                  pkgs.mkpasswd
                  pkgs.nix
                  pkgs.sops
                ];
                exec = ''
                  ${repositoryRoot}
                  set -e
                  nix build --accept-flake-config --impure --no-link --expr \
                    'let flake = builtins.getFlake (toString ./.); in import ./packages/prepare-user-media.nix { inherit (flake.nixosConfigurations.${hosts.laptop.hostName}) pkgs; }'
                  for role in laptop desktop; do
                    nix eval --accept-flake-config --impure --raw .#nixosConfigurations \
                      --apply "import ./tests/check-workstation.nix \"$role\"" >/dev/null
                  done
                  nix eval --accept-flake-config --impure --raw .#nixosConfigurations \
                    --apply 'import ./tests/check-windows-vm.nix' >/dev/null
                  bash tests/check-login-hash.sh
                '';
              };

              windows = {
                description = "Run Windows VM helper unit tests and build helper tools";
                ci = productCi // {
                  stepName = "Windows VM helpers";
                };
                runtimeInputs = pkgs: [
                  pkgs.bash
                  pkgs.git
                  pkgs.nix
                  pkgs.python3
                ];
                exec = ''
                  ${repositoryRoot}
                  set -e
                  python3 -B -m py_compile \
                    packages/phenix_windows_common.py \
                    packages/phenix-windows-partition.py \
                    packages/phenix-vm-disk.py \
                    packages/phenix-windows-vm.py \
                    tests/test_windows_tools.py
                  python3 -B -m unittest discover -s tests -p test_windows_tools.py
                  nix build --accept-flake-config --no-link \
                    .#phenix-windows-partition .#phenix-vm-disk .#phenix-windows-vm
                '';
              };

              nordvpn = {
                description = "Run NordVPN reconciliation tests";
                ci = productCi // {
                  stepName = "NordVPN reconciliation";
                };
                runtimeInputs = pkgs: [
                  pkgs.bash
                  pkgs.git
                  pkgs.python3
                ];
                exec = ''
                  ${repositoryRoot}
                  python3 -B -m unittest discover -s tests -p test_nordvpn_reconcile.py
                '';
              };

              agent-boundary = {
                description = "Reject retired runtime references";
                ci = productCi // {
                  stepName = "Agent boundary";
                };
                runtimeInputs = pkgs: [ pkgs.git ];
                exec = ''
                  ${repositoryRoot}
                  legacy_agent="$(printf 'phenix-agent-%s' 'harness')"
                  legacy_opencode="$(printf 'phenix-%s' 'opencode')"
                  legacy_pi="$(printf 'pi-%s' 'src')"
                  for legacy in "$legacy_agent" "$legacy_opencode" "$legacy_pi"; do
                    if git grep -nF "$legacy" -- . ':(exclude).github/workflows/**'; then
                      echo "retired runtime reference found: $legacy" >&2
                      exit 1
                    fi
                  done
                '';
              };
            };
          };

          fix = {
            description = "Apply deterministic Nix normalization";
            runtimeInputs = pkgs: [
              pkgs.deadnix
              pkgs.findutils
              pkgs.git
              pkgs.nixfmt
              pkgs.statix
            ];
            exec = ''
              ${repositoryRoot}
              statix fix
              deadnix --edit --no-lambda-arg --no-lambda-pattern-names
              find . -type f -name '*.nix' \
                -not -path './.git/*' \
                -print0 |
                xargs -0 -r nixfmt
            '';
          };
        };
      };

      maintenancePackage = maintenanceLib.mkMaintenancePackage {
        inherit pkgs maintenance;
      };
      maintenanceOutputs = maintenanceLib.mkMaintenanceOutputs {
        inherit maintenance;
        systems = [ system ];
        pkgsFor = _: pkgs;
        outputName = "phenix-maintenance";
      };
    in
    {
      packages = maintenanceOutputs.packages.${system} // {
        phenix-windows-partition = windowsTools.partition;
        phenix-vm-disk = windowsTools.vmDisk;
        phenix-windows-vm = windowsTools.windowsVm;
      };
      apps = maintenanceOutputs.apps.${system} // {
        phenix-windows-partition = {
          type = "app";
          program = "${windowsTools.partition}/bin/phenix-windows-partition";
        };
        phenix-vm-disk = {
          type = "app";
          program = "${windowsTools.vmDisk}/bin/phenix-vm-disk";
        };
        phenix-windows-vm = {
          type = "app";
          program = "${windowsTools.windowsVm}/bin/phenix-windows-vm";
        };
      };

      devShells.default = pkgs.mkShell {
        name = "phenix-hosts-dev";
        packages = [
          pkgs.git
          pkgs.nix
          maintenancePackage.package
        ];
        shellHook = ''
          ${maintenancePackage.shellHook}

          echo "phenix-hosts dev shell"
          echo "  all:    maintenance all"
          echo "  check:  maintenance check"
          echo "  test:   maintenance test"
          echo "  fixes:  maintenance fix"
        '';
      };
    };
}
