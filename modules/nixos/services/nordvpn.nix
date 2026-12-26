{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.phenix.nordvpn;
  userName = config.phenix.user.name;
  tokenPath = "${config.phenix.paths.secrets}/nordvpn_token";
  daemonUser = "nordvpn";
  daemonGroup = "nordvpn";

  nordvpnPackage =
    let
      cli = pkgs.nordvpn.cli.overrideAttrs (old: {
        preBuild = old.preBuild or "";
        postFixup = "";
      });
    in
    pkgs.symlinkJoin {
      inherit (pkgs.nordvpn) pname version meta;
      paths = [
        cli
        pkgs.nordvpn.gui
      ];
    };

  nordvpn = lib.getExe' nordvpnPackage "nordvpn";
  # NordVPN's own app and tray icon talk to its daemon directly. Its live
  # updates are the only way to notice a change made there.
  feedCommand = [
    (lib.getExe pkgs.grpcurl)
    "-plaintext"
    "-import-path"
    "${pkgs.nordvpn.cli.src}/protobuf/daemon"
    "-proto"
    "service.proto"
    "unix:///run/nordvpn/nordvpnd.sock"
    "pb.Daemon/SubscribeToStateChanges"
  ];
  intentTool = pkgs.writeShellScriptBin "phenix-vpn" ''
    exec ${lib.getExe pkgs.python3} ${./nordvpn-reconcile.py} \
      --state-dir /run/phenix-nordvpn --token-file ${lib.escapeShellArg tokenPath} \
      --nordvpn ${nordvpn} --nmcli ${lib.getExe' pkgs.networkmanager "nmcli"} \
      ${lib.optionalString cfg.dedicatedIp "--dedicated"} \
      ${lib.optionalString cfg.connectByDefault "--start-enabled"} \
      ${lib.concatMapStringsSep " " (arg: "--feed=${lib.escapeShellArg arg}") feedCommand} "$@"
  '';
  # Typed connect and disconnect commands must change the service's intent, or
  # it would undo them. Everything else goes to NordVPN's own command.
  nordvpnCommand = pkgs.writeShellScriptBin "nordvpn" ''
    exec ${lib.getExe' intentTool "phenix-vpn"} nordvpn "$@"
  '';
in
{
  options.phenix.nordvpn = {
    enable = lib.mkEnableOption "the declarative NordVPN workstation configuration";

    technology = lib.mkOption {
      type = lib.types.enum [
        "NORDLYNX"
        "OPENVPN"
      ];
      default = "OPENVPN";
      description = "NordVPN connection technology.";
    };

    connectByDefault = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Start auto-connect enabled each boot; manual VPN choices last until reboot.";
    };

    dedicatedIp = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Connect through the Dedicated_IP server group.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = config.networking.networkmanager.enable;
        message = "phenix.nordvpn needs NetworkManager connectivity events.";
      }
    ];

    environment.systemPackages = [
      (lib.hiPrio nordvpnCommand)
      nordvpnPackage
      intentTool
    ];

    networking.firewall.checkReversePath = "loose";

    users = {
      groups.${daemonGroup} = { };
      users = {
        ${daemonUser} = {
          description = "User that runs nordvpnd";
          group = daemonGroup;
          isSystemUser = true;
        };
        ${userName}.extraGroups = [ daemonGroup ];
      };
    };

    services.resolved.enable = true;

    # Every step of NordVPN's DNS setup and teardown. If only the servers are
    # allowed, resolved also waits for the local network's DNS, which the VPN
    # firewall blocks. Lookups of missing names then hang, stalling ping.
    security.polkit = {
      enable = true;
      extraConfig = ''
        polkit.addRule(function(action, subject) {
          if ([
                "org.freedesktop.resolve1.set-dns-servers",
                "org.freedesktop.resolve1.set-domains",
                "org.freedesktop.resolve1.set-default-route",
                "org.freedesktop.resolve1.set-dnssec",
                "org.freedesktop.resolve1.flush-caches",
                "org.freedesktop.resolve1.revert"
              ].indexOf(action.id) !== -1
              && subject.isInGroup("${daemonGroup}")) {
            return polkit.Result.YES;
          }
        });
      '';
    };

    systemd = {
      sockets.nordvpnd = {
        description = "NordVPN daemon socket";
        listenStreams = [ "/run/nordvpn/nordvpnd.sock" ];
        partOf = [ "nordvpnd.service" ];
        wantedBy = [ "sockets.target" ];
        socketConfig = {
          DirectoryMode = "0750";
          NoDelay = true;
          SocketGroup = daemonGroup;
          SocketMode = "0770";
          SocketUser = daemonUser;
        };
      };

      services = {
        nordvpnd = {
          description = "NordVPN daemon";
          after = [ "nordvpnd.socket" ];
          wantedBy = [ "multi-user.target" ];
          path =
            (with pkgs; [
              e2fsprogs
              iproute2
              libxslt
              nftables
              procps
              wireguard-tools
            ])
            ++ [ nordvpnPackage ];
          serviceConfig = {
            AmbientCapabilities = "CAP_NET_ADMIN";
            CapabilityBoundingSet = "CAP_NET_ADMIN";
            ExecStart = lib.getExe' nordvpnPackage "nordvpnd";
            Group = daemonGroup;
            KillMode = "process";
            NonBlocking = true;
            Requires = "nordvpnd.socket";
            Restart = "on-failure";
            RestartSec = 5;
            RuntimeDirectory = "nordvpn";
            RuntimeDirectoryMode = "0750";
            StateDirectory = "nordvpn";
            StateDirectoryMode = "0750";
            User = daemonUser;
          };
        };

        phenix-nordvpn = {
          description = "Apply NordVPN settings and reconcile VPN intent for the current boot";
          after = [
            "NetworkManager.service"
            "nordvpnd.service"
            "nordvpnd.socket"
          ];
          wants = [
            "NetworkManager.service"
            "nordvpnd.service"
          ];
          requires = [ "nordvpnd.socket" ];
          wantedBy = [ "multi-user.target" ];
          startLimitIntervalSec = 0;

          restartTriggers = [
            cfg.technology
            (toString cfg.dedicatedIp)
            (toString cfg.connectByDefault)
          ];

          path = [ pkgs.coreutils ];

          serviceConfig = {
            Type = "simple";
            User = userName;
            SupplementaryGroups = [ daemonGroup ];
            # Keep intent during a service restart but never a machine reboot.
            RuntimeDirectory = "phenix-nordvpn";
            RuntimeDirectoryMode = "0700";
            RuntimeDirectoryPreserve = "yes";
            Restart = "on-failure";
            RestartSec = 15;
          };

          script = ''
            set -euo pipefail
            export LC_ALL=C

            # On migration, turn off the vendor's persisted auto-connect as
            # early as possible. It is checked again after account setup.
            timeout 5 ${nordvpn} set autoconnect disabled >/dev/null 2>&1 || true
            # Publish boot-scoped status even if daemon or credentials are unavailable.
            ${lib.getExe' intentTool "phenix-vpn"} prepare-account

            last_error=""
            for attempt in $(seq 1 60); do
              if output="$(timeout 5 ${nordvpn} settings 2>&1)"; then
                break
              fi
              last_error="$output"
              if [ "$attempt" -eq 60 ]; then
                printf 'NordVPN CLI did not become ready: %s\n' "$last_error" >&2
                exit 1
              fi
              sleep 1
            done

            nordvpn_set() {
              output="$(timeout 10 ${nordvpn} set "$@" 2>&1)" && {
                printf '%s\n' "$output"
                return 0
              }

              case "$output" in
                *already*)
                  printf '%s\n' "$output"
                  return 0
                  ;;
                *"doesn't exist."*)
                  printf 'Skipping unsupported NordVPN setting %s: %s\n' "$1" "$output"
                  return 0
                  ;;
              esac

              printf '%s\n' "$output" >&2
              return 1
            }

            # These local-discovery exceptions are optional. A missing
            # exception leaves traffic subject to the existing VPN policy.
            ${builtins.readFile ./nordvpn-allowlist.sh}

            nordvpn_set technology ${lib.escapeShellArg cfg.technology}
            nordvpn_set firewall enabled
            nordvpn_set routing enabled
            nordvpn_set analytics disabled
            nordvpn_set killswitch disabled
            nordvpn_set threatprotectionlite disabled
            nordvpn_set notify enabled
            nordvpn_set tray enabled
            # Let NetworkManager negotiate IPv6 and the VPN enforce its own
            # tunnel policy. NordVPN 5.x has no IPv6 setting.
            nordvpn_set meshnet disabled
            nordvpn_set lan-discovery enabled
            nordvpn_set virtual-location enabled
            nordvpn_set post-quantum disabled
            nordvpn_set dns false
            # Exactly one retry owner. Fail startup if the vendor reconnect
            # setting cannot be disabled rather than installing two owners.
            timeout 10 ${nordvpn} set autoconnect disabled || {
              current="$(timeout 5 ${nordvpn} settings)"
              [[ "$current" == *"Auto-connect: disabled"* ]] || exit 1
            }
            nordvpn_local_allowlist ${nordvpn}
            exec ${lib.getExe' intentTool "phenix-vpn"} run
          '';
        };
      };

      user.services.norduserd = {
        description = "NordVPN user service";
        after = [ "network-online.target" ];
        wants = [ "network-online.target" ];
        wantedBy = [ "graphical-session.target" ];
        serviceConfig = {
          ExecStart = lib.getExe' nordvpnPackage "norduserd";
          NonBlocking = true;
          Restart = "on-failure";
          RestartSec = 5;
        };
      };
    };
  };
}
