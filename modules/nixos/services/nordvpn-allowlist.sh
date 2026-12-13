nordvpn_allowlist_add() {
    local cli="$1" output status
    shift
    if output="$(timeout 10 "$cli" allowlist add "$@" 2>&1)"; then
        printf '%s\n' "$output"
    else
        status=$?
        case "$output" in
            *"already allowlisted"*|*"already on the allowlist"*)
                printf '%s\n' "$output"
                ;;
            *)
                printf 'NordVPN local allowlist rule not applied (%s; exit %s): %s\n' \
                    "$*" "$status" "${output:-no CLI output}" >&2
                ;;
        esac
    fi
}

nordvpn_local_allowlist() {
    nordvpn_allowlist_add "$1" port 5353 protocol UDP
    nordvpn_allowlist_add "$1" subnet 224.0.0.0/24
    nordvpn_allowlist_add "$1" port 53317 protocol TCP
    nordvpn_allowlist_add "$1" port 53317 protocol UDP
}
