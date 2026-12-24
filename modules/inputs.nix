{
  flake-file.inputs = {
    # Programs and the shared upstream versions. This lock's phenix commit is
    # what the machines run.
    phenix.url = "github:matthis-k/phenix/claude/project-thread-ut2qti";
    flake-parts.follows = "phenix/flake-parts";
    home-manager.follows = "phenix/home-manager";
    nixpkgs.follows = "phenix/nixpkgs";

    phenix-flake-ci.url = "github:matthis-k/phenix-flake-ci";

    den.url = "github:denful/den";
    disko = {
      url = "github:nix-community/disko";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    flake-file.url = "github:vic/flake-file";
    sops-nix = {
      url = "github:Mic92/sops-nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };
}
