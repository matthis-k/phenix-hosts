# phenix-hosts

NixOS workstation configurations for the Phenix environment. The flake composes the
concrete laptop and desktop through Den while keeping feature implementation in
ordinary NixOS and Home Manager modules.

## Hosts

- `nixosConfigurations.matthisk-laptop-phenix`
- `nixosConfigurations.matthisk-desktop-phenix`

Stable host and user facts live in `modules/inventory.nix`. Typed NixOS and Home
Manager context modules expose those facts under `phenix.host`, `phenix.user`,
`phenix.paths`, and `phenix.versions`. See [docs/architecture.md](docs/architecture.md)
for the composition boundaries.

## Sign-in and screen locking

The encrypted laptop uses `greetd.initial_session` to start Hyprland once
after disk unlock. The desktop starts at the greeter. Both return to the
greeter after logout. To override the per-host default, set
`services.displayManager.autoLogin.enable` in the host module.

**Check the local authentication method before switching.** The shared
`matthisk` module declares `hashedPassword = "!"` with immutable users.
The initial session can start with this setting, but a password cannot
unlock the session or sign in after logout. Disk unlock and SSH keys
do not supply a local login password.

For a password-protected account, provision a SOPS-encrypted binary file
containing the password hash and select it in the chosen host module.
For example, once the encrypted file exists, change the second argument
of `modules/nixos/hosts/laptop.nix` from `{ ... }:` to
`{ config, lib, ... }:` and add these settings to its returned attribute set.

```nix
sops.secrets.laptop_login_hash = {
  sopsFile = ../../../secrets/laptop_login_hash;
  format = "binary";
  neededForUsers = true;
  mode = "0400";
};
users.users.${config.phenix.user.name} = {
  hashedPassword = lib.mkForce null;
  hashedPasswordFile = config.sops.secrets.laptop_login_hash.path;
};
```

Keep plaintext passwords and unencrypted hashes out of Git and the Nix
store. Verify sign-in from a separate local console before testing lock
or logout. Enabling the password leaves the boot policy unchanged.

## Module surfaces

Primary NixOS modules:

- `nixosModules.workstation`
- `nixosModules.context`
- `nixosModules.laptop`
- `nixosModules.desktop`
- `nixosModules.userMatthisk`
- `nixosModules.nordvpn`
- `nixosModules.llmServer`

Primary Home Manager modules:

- `homeModules.matthisk`
- `homeModules.context`
- `homeModules.matthiskBase`
- `homeModules.matthiskSsh`
- `homeModules.devTools`
- `homeModules.git`

`homeModules.matthisk` installs the Neovim frontend and the configured
`phenix-harness` product. The Harness supplies Phenix policy, orchestration, routing,
and skills; `phenix-conductor` supplies the headless runtime. Hosts do not install a
separate Pi/OpenCode agent runtime.

`homeModules.devTools` provides a configurable, language-agnostic terminal and
development toolkit under `phenix.devTools`. Its defaults cover Unix text and file
utilities, Git and GitHub, task and build commands, structured data, archives,
repository navigation, synchronization, benchmarking, and codebase statistics.
Language-specific toolchains and linters remain in repository dev shells.

## Development

Repository maintenance is defined in standalone `maintenance.nix` modules. Each
command receives only its declared package dependencies; the project flake remains
independent from devenv.

```console
nix develop
devenv test
devenv tasks run maintenance:check
devenv tasks run maintenance:fix
```
