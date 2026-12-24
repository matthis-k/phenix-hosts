# DO-NOT-EDIT. This file was auto-generated using github:vic/flake-file.
# Use `nix run .#write-flake` to regenerate it.
{
  outputs = inputs: import ./outputs.nix inputs;

  inputs = {
    den.url = "github:denful/den";
    disko = {
      url = "github:nix-community/disko";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    flake-file.url = "github:vic/flake-file";
    flake-parts.follows = "phenix/flake-parts";
    home-manager.follows = "phenix/home-manager";
    nixpkgs.follows = "phenix/nixpkgs";
    phenix.url = "github:matthis-k/phenix/claude/project-thread-ut2qti";
    phenix-flake-ci.url = "github:matthis-k/phenix-flake-ci";
    sops-nix = {
      url = "github:Mic92/sops-nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };
}
