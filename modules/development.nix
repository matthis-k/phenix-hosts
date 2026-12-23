{ inputs, ... }:
{
  perSystem =
    { pkgs, system, ... }:
    let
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

      maintenance = maintenanceLib.mkMaintenance {
        name = "maintenance";
        description = "Phenix host configuration maintenance";
        ci.github = {
          enable = true;
          outputName = "phenix-maintenance";
          repository = "matthis-k/phenix-hosts";
          branches = [
            "dev"
            "main"
          ];
          libraryRef = inputs.phenix-flake-ci.rev;
          build = {
            config = "ci/flake-check-config.nix";
            backend = "remote";
          };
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
              "agent-boundary"
              "login-hash"
            ];
            commands = {
              # Needs the nix CLI and a writable fixture flake, so it cannot be
              # a sandboxed flake check. It only evaluates; it builds nothing.
              login-hash = {
                description = "Login hash preparation and optional declarative passwords";
                ci = sourceCi // {
                  stepName = "Login hash fixture";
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
                  bash tests/check-login-hash.sh
                '';
              };

              agent-boundary = {
                description = "Reject retired runtime references";
                ci = sourceCi // {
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
            description = "Build and run every flake check, as CI does";
            runtimeInputs = pkgs: [
              pkgs.git
              pkgs.nix
            ];
            exec = ''
              ${repositoryRoot}
              nix flake check --print-build-logs
            '';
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
