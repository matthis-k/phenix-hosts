# VPN

`phenix-nordvpn` manages NordVPN's own service. NordVPN connects, and the Phenix
service holds the **wanted state**: on or off, and where to.

- People set the wanted state, wherever they do it: the Phenix panel, `phenix-vpn`,
  the `nordvpn` command, or NordVPN's app and tray icon.
- Nothing else changes it. After a bad connection, the service brings back what
  was wanted.
- After a restart of the machine, the wanted state is `phenix.nordvpn.connectByDefault`.

## The model

There are two dimensions. **Wanted** is what people ask for, and **Is** is what
NordVPN does.

![Wanted off and on across, and what NordVPN does down](vpn-states.svg)

- Explicit actions change Wanted. Only a pause changes Is alone.
- The environment changes Is, never Wanted.
- The service moves Is towards Wanted. Every event only makes it compare the two
  again, so a lost or repeated event does no harm.

These are the only commands it sends to NordVPN after its setup:

| When | Command |
|---|---|
| Set on while disconnected or paused | `connect <place>` |
| Set on with a new place while connected | `connect <new place>`, without disconnecting first |
| The cause of a block is solved, or the retry timer is over | `connect <place>` |
| The connection dropped, and NordVPN is not reconnecting | `connect <place>` |
| Set off while connected or paused | `disconnect` |
| Set off while connecting | Cancel its own connect, or `disconnect` |
| NordVPN connects without being asked while Wanted is off | `disconnect` |
| A connect hangs for 2 minutes | Cancel it, then the retry timer |
| NordVPN is connecting on a network with a login page | `disconnect` until the login |
| The VPN does not work 15 seconds after joining another network | `disconnect`, then check the network |

A change made in NordVPN itself needs no command. The service only takes it over
as the new Wanted.

## Networks with a login page

A VPN that is on or reconnecting can keep the login page out of reach, and also
hide it from NetworkManager. So the service holds the VPN: it disconnects NordVPN, keeps
Wanted on, and connects as soon as NetworkManager reports internet. The desktop
shows a notification that opens the login page. Traffic is not protected until
the VPN is back.

`nordvpn pause` would not do for this, because it ends after a fixed time.

## Changing the network

NordVPN can say "connected" for minutes after a network change although nothing
gets through. So each time a network is joined with the VPN on, the service loads
NetworkManager's test page through the VPN. If that fails for 15 seconds, or NordVPN is still reconnecting by then, it disconnects NordVPN, checks the
network, and connects again. It does this once per joined network, and the journal
of `phenix-nordvpn` says what it decided.

NetworkManager's own result cannot answer this. On the EliteBook it stayed "full"
for 30 seconds after the tunnel had died, even without Wi-Fi, and later "limited"
although the VPN worked again.

## What happens when

| Event | Wanted on | Wanted off |
|---|---|---|
| Machine starts | Connect once there is internet | Stay off |
| Someone connects | Move to the chosen place | Becomes on |
| Someone disconnects | Becomes off | Stay off |
| Someone pauses in NordVPN | Leave it. NordVPN reconnects at the end of the pause | – |
| Connecting in NordVPN fails or is cancelled | Stays on, so the previous place returns | Stays off |
| Network lost | Wait for a network | – |
| Another network, or the same one again | Check that the VPN still works, otherwise reconnect | – |
| Network without internet, or with a login page | Wait until there is internet | – |
| Internet is back | Connect at once | – |
| VPN drops | Reconnect at once. If it had lasted less than 10 seconds, retry timer | – |
| Connecting fails with internet | Retry timer | – |
| Login ended | Wait for a login | – |
| Someone logs in | Connect at once | – |
| NordVPN's service restarts | Connect again | Stay off |
| NordVPN connects without being asked | – | Disconnect |

NordVPN reports a failed and a cancelled connect the same way, so the service
cannot tell them apart.

## How it notices

The service sleeps until something happens: a new wanted state, a change in
NetworkManager, or an update from NordVPN. It looks once every 5 minutes in case
an event got lost.

The **retry timer** covers what nothing announces: a failed connect, internet
that is missing although the network is connected, and a NordVPN that does not
answer. It starts at 10 seconds after the end of the failed attempt and doubles
up to 320 seconds. A connect may take as long as NordVPN needs. After 2 minutes,
the service treats it as hung.

NetworkManager finds out about the internet by asking a GNOME server, set in
`modules/nixos/networking.nix`. While the VPN is up, the service
ignores a "limited" result, because it can be wrong then.
