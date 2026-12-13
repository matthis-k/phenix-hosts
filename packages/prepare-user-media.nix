{ pkgs }:
pkgs.writeShellApplication {
  name = "prepare-user-media";
  runtimeInputs = [
    pkgs.coreutils
    pkgs.acl
  ];
  text = ''
    user="$(id -nu -- "$1")"
    dir="/run/media/$user"

    install -d -m 0755 -- /run/media
    install -d -m 0750 -- "$dir"
    # Match UDisks: root owns the mount directory; the user may list/traverse it.
    setfacl -m "u:$1:rx" "$dir"
  '';
}
