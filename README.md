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

**Laptop default: use the normal local password.** If there is no encrypted
laptop login hash, the NixOS setting `users.mutableUsers` defaults to true.
A password set with `passwd` is then preserved across rebuilds. If the
account was previously locked, set a password from a working session with
`sudo passwd matthisk` before relying on sign-in or locking. Disk unlock and
SSH keys are not local login passwords.

**Optional declarative password.** Providing the encrypted laptop hash
defaults `users.mutableUsers` back to false. The desktop continues to use
declarative users. An explicit NixOS `users.mutableUsers` value overrides
these defaults. From a trusted `phenix-hosts` checkout, check the recipients
in `.sops.yaml` and confirm the host has the corresponding age key. For
the desktop, substitute `desktop` below. Enter the password twice at the
hidden prompts.

```sh
nix shell --inputs-from . nixpkgs#mkpasswd nixpkgs#sops -c bash tools/prepare-login-hash laptop
git add secrets/laptop_login_hash
```

The helper pipes a yescrypt hash directly to SOPS, refuses to replace an
existing file and writes only ciphertext. Each host picks up its own file
automatically. SOPS makes the hash available to root before user activation.
SSH stays key-only. Keep passwords and unencrypted hashes out of Git and
the Nix store.

Use the checkout containing the staged file when building. For a pinned
Phenix deployment, include the encrypted file in the Hosts revision and
update the root input. Keep a working session or SSH recovery route open
and verify a separate local console sign-in before locking or logging out.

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
