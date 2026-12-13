#!/usr/bin/env bash
set -euo pipefail
repo=$PWD
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT

# Give this fixture its own recipients. Keep the temporary private key outside
# the fixture flake and never decrypt any of the workstation's secrets.
export SOPS_AGE_KEY_FILE="$tmp/test-age-key"
age-keygen -o "$SOPS_AGE_KEY_FILE" 2>/dev/null
mkdir -p "$tmp/hosts/secrets"
cp -R flake.nix flake.lock outputs.nix modules packages tests "$tmp/hosts/"
cp secrets/home_network_id.pub "$tmp/hosts/secrets/"
cd "$tmp/hosts"
printf 'creation_rules:\n  - age: "%s"\n' "$(age-keygen -y "$SOPS_AGE_KEY_FILE")" > .sops.yaml

prepare() { bash "$repo/tools/prepare-login-hash" "$@"; }
if printf '\n\n' | prepare laptop || printf 'one\ntwo\n' | prepare laptop; then
  exit 1
fi
test ! -e secrets/laptop_login_hash
for role in laptop desktop; do
  printf 'VM fixture\nVM fixture\n' | prepare "$role"
  file="secrets/${role}_login_hash"
  sops decrypt --input-type binary --output-type binary "$file" | grep -Eq '^\$y\$[^: ]+$'
  if prepare "$role" </dev/null; then exit 1; fi
done

# Only the format matters for unrelated binary SOPS inputs during evaluation.
for name in home_network_id github_id github_token nordvpn_token; do
  cp secrets/desktop_login_hash "secrets/$name"
done
for role in laptop desktop; do
  mv "secrets/${role}_login_hash" "$tmp/"
done
for role in laptop desktop; do
  nix eval --accept-flake-config --impure --raw "path:$PWD#nixosConfigurations.matthisk-$role-phenix.config" \
    --apply 'import ./tests/check-workstation.nix' >/dev/null
done

# Verify declarative passwords are optional on both hosts.
for role in laptop desktop; do
  mv "$tmp/${role}_login_hash" secrets/
  nix eval --accept-flake-config --impure --raw "path:$PWD#nixosConfigurations.matthisk-$role-phenix.config" \
    --apply 'import ./tests/check-workstation.nix' >/dev/null
done
