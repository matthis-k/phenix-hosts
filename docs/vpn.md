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
| NordVPN is still reconnecting 15 seconds after joining another network | `disconnect`, then check the network |

A change made in NordVPN itself needs no command. The service only takes it over
as the new Wanted.

## Networks with a login page

NordVPN's firewall can block the login page while it reconnects, and also hide it
from NetworkManager. So the service holds the VPN: it disconnects NordVPN, keeps
Wanted on, and connects as soon as NetworkManager reports internet. The desktop
shows a notification that opens the login page. Traffic is not protected until
the VPN is back.

If NetworkManager only reports missing internet, the service gives NordVPN 15
seconds to reconnect first. It does this once each time a network is joined.
`nordvpn pause` would not do for this, because it ends after a fixed time.

## What happens when

| Event | Wanted on | Wanted off |
|---|---|---|
| Machine starts | Connect once there is internet | Stay off |
| Someone connects | Move to the chosen place | Becomes on |
| Someone disconnects | Becomes off | Stay off |
| Someone pauses in NordVPN | Leave it. NordVPN reconnects at the end of the pause | – |
| Connecting in NordVPN fails or is cancelled | Stays on, so the previous place returns | Stays off |
| Network lost | Wait for a network | – |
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
`modules/nixos/networking.nix`. While the VPN is up, its firewall is expected to
block these requests, so the service ignores a "limited" result until the VPN is down.
