{
  den,
  inputs,
  lib,
  ...
}:
let
  inventory = import ./inventory.nix;
  laptop = inventory.hosts.laptop;
  desktop = inventory.hosts.desktop;
  elitebook = inventory.hosts.elitebook;

  workstationModule = import ./nixos/workstation.nix { inherit inputs inventory; };
  laptopModule = import ./nixos/hosts/laptop.nix { host = laptop; };
  desktopModule = import ./nixos/hosts/desktop.nix { host = desktop; };
  elitebookModule = import ./nixos/hosts/elitebook.nix { host = elitebook; };
  matthiskHostModule = import ./nixos/users-matthisk.nix;
  matthiskHomeModule = import ./home/matthisk.nix { inherit inputs inventory; };
in
{
  den = {
    schema.user.classes = lib.mkDefault [ "homeManager" ];

    hosts.x86_64-linux = {
      ${laptop.hostName} = {
        users.${inventory.primaryUser} = { };
      };
      ${desktop.hostName} = {
        users.${inventory.primaryUser} = { };
      };
      ${elitebook.hostName} = {
        users.${inventory.primaryUser} = { };
      };
    };

    aspects = {
      workstation.nixos = workstationModule;

      ${laptop.hostName} = {
        includes = [ den.aspects.workstation ];
        nixos = laptopModule;
      };

      ${desktop.hostName} = {
        includes = [ den.aspects.workstation ];
        nixos = desktopModule;
      };
      ${elitebook.hostName} = {
        includes = [ den.aspects.workstation ];
        nixos = elitebookModule;
      };

      ${inventory.primaryUser} = {
        homeManager = matthiskHomeModule;
        provides.to-hosts.nixos = matthiskHostModule;
      };
    };
  };
}
