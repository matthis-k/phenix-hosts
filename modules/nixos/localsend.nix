# The program is in the home configuration. Its port is fixed in phenix.
let
  port = 53317;
in
{
  networking.firewall = {
    allowedTCPPorts = [ port ];
    allowedUDPPorts = [ port ];
  };
}
