"""One owner for manual and automatic NordVPN connection intent."""
import argparse
import codecs
from dataclasses import asdict, dataclass
import math
import signal
import fcntl
import json
import os
from pathlib import Path
import re
import select
import subprocess
import tempfile
import time
import uuid

TARGET = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.\-]{0,80}\Z")
# Events start every check. This one only covers an event that got lost.
SAFETY_SECONDS = 300
# NordVPN ends a failing connect itself. This only catches a hung command.
HANG_SECONDS = 120
# How long NordVPN may take to answer after a start before that is a problem.
STARTING_SECONDS = 15
# How long an unexplained change in NordVPN may wait for its live update.
EXPLAIN_SECONDS = 3
# NordVPN disconnects before it ends a login, so check the login a bit later.
CONFIRM_OFF_SECONDS = 1.5
# How long updates about our own command may trail it.
TRAILING_SECONDS = 10
# How long the VPN may take to work again after the network changed. NordVPN can
# try forever behind a login page, or take minutes to notice a dead tunnel.
MOVED_SECONDS = 15
# How long one test of the VPN may take, and the pause before the next one.
PROBE_SECONDS = 4
PROBE_PAUSE = 2
# What NetworkManager expects from the address it tests the internet with.
PROBE_ANSWER = "NetworkManager is online"
# Pauses between attempts, for problems whose end nothing announces.
RETRY_MIN = 10
RETRY_MAX = 320
# Everything that NordVPN can say about itself. Anything else is no answer.
NORDVPN_STATES = {"connected", "disconnected", "connecting", "disconnecting", "paused"}
# What NetworkManager calls the connections that can carry the internet.
NETWORK_TYPES = {"802-3-ethernet", "802-11-wireless", "gsm", "cdma", "bluetooth"}


@dataclass(frozen=True)
class Intent:
    enabled: bool
    target: str
    revision: str


class Backoff:
    """Pauses that double from RETRY_MIN to RETRY_MAX, counted from a failure's end."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.reset()

    def reset(self):
        self.deadline = 0
        self.delay = RETRY_MIN

    def failed(self):
        self.deadline = self.clock() + self.delay
        self.delay = min(RETRY_MAX, self.delay * 2)

    def remaining(self):
        return max(0, self.deadline - self.clock())


def valid_target(target):
    return isinstance(target, str) and TARGET.fullmatch(target) is not None


def valid_destination(target):
    if not isinstance(target, str):
        return False
    parts = target.split("/")
    return len(parts) <= 2 and all(valid_target(part) for part in parts)


def read_json(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None


def atomic_json(path, value, *, durable=True):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        temp = handle.name
        try:
            json.dump(value, handle)
            handle.flush()
            if durable:
                os.fsync(handle.fileno())
            os.replace(temp, path)
            if not durable:
                return
            descriptor = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        finally:
            Path(temp).unlink(missing_ok=True)


def resolved_target(target, dedicated):
    if target == "default":
        return "Dedicated IP" if dedicated else "Fastest"
    if target in {"Dedicated_IP", "dedicated"}:
        return "Dedicated IP"
    return "Fastest" if target == "fastest" else ", ".join(
        part.replace("_", " ") for part in reversed(target.split("/"))
    )


class Store:
    def __init__(self, path, start_enabled, dedicated=False):
        self.path = path
        self.default = Intent(start_enabled, "default", "initial")
        self.dedicated = dedicated
        self.last_snapshot = None

    def get(self):
        obj = read_json(self.path / "intent.json")
        if obj is None:
            return self.default
        if not isinstance(obj, dict) or type(obj.get("enabled")) is not bool:
            raise ValueError("Invalid VPN intent")
        if not valid_destination(obj.get("target")) or not valid_target(obj.get("revision")):
            raise ValueError("Invalid VPN intent target or revision")
        return Intent(obj["enabled"], obj["target"], obj["revision"])

    def set(self, enabled, target=None):
        with (self.path / "intent.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                previous = self.get()
            except ValueError:
                if enabled:
                    raise
                # A deliberate Off remains possible after manual edits or
                # corruption, without silently recovering as enabled.
                previous = self.default
            # Plain Connect resumes the last selection; explicit "default"
            # reselects the host's default and "fastest" bypasses it.
            target = target if target is not None else previous.target
            if not valid_destination(target):
                raise ValueError("Invalid VPN destination")
            applied = self.applied() if enabled else None
            if (previous.enabled and enabled and target == previous.target
                    and isinstance(applied, list) and applied and applied[0] == previous.revision
                    # Connecting again is how a pause ends early.
                    and self.view(previous)["phase"] != "paused"):
                return previous
            intent = Intent(enabled, target, uuid.uuid4().hex)
            atomic_json(self.path / "intent.json", asdict(intent))
            return intent

    def adopt(self, enabled, target=None):
        """Record a change that a person already made in NordVPN itself."""
        with (self.path / "intent.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            target = target if target is not None else self.get().target
            intent = Intent(enabled, target, uuid.uuid4().hex)
            if enabled:
                self.mark_applied(intent, connect_args(target, self.dedicated))
            atomic_json(self.path / "intent.json", asdict(intent))
            return intent

    def applied(self):
        return read_json(self.path / "applied.json")

    def mark_applied(self, intent, connect_args):
        atomic_json(self.path / "applied.json", [intent.revision, connect_args])


    def publish(self, intent, phase, seconds=0, issue="", details=""):
        now = time.monotonic()
        data = {
            **asdict(intent), "phase": phase, "issue": issue,
            "resolvedTarget": resolved_target(intent.target, self.dedicated),
            "details": details, "retrySeconds": max(0, math.ceil(seconds)),
        }
        if self.last_snapshot == data:
            return
        atomic_json(self.path / "status.json", {
            **data, "at": now, "retryAt": now + seconds, "publishedMs": round(time.time() * 1000),
            # Stays true until the next one, so readers must not let it expire.
            # systemd publishes the end of the service, even after a crash.
            "untilChange": True,
        }, durable=False)
        self.last_snapshot = data

    def view(self, intent):
        snapshot = read_json(self.path / "status.json") or {}
        match = snapshot.get("revision") == intent.revision
        phase = snapshot.get("phase", "working") if match else "working"
        return {
            **asdict(intent), "phase": phase,
            "issue": snapshot.get("issue", "") if match else "",
            "retrySeconds": max(0, math.ceil(snapshot.get("retryAt", 0) - time.monotonic()))
                            if phase == "retrying" else 0,
            "resolvedTarget": resolved_target(intent.target, self.dedicated),
        }


def connect_args(target, dedicated):
    if target == "fastest" or (target == "default" and not dedicated):
        return ["connect"]
    if target in {"default", "dedicated", "Dedicated_IP", "Dedicated IP"}:
        return ["connect", "--group", "Dedicated_IP"]
    return ["connect", *target.split("/")]


def internet_ready(output):
    # With connectivity checks disabled, NetworkManager can report unknown
    # while already globally connected. Do not treat portal/limited as ready.
    fields = output.strip().split(":")
    return len(fields) == 2 and (
        fields[1] == "full" or fields == ["connected", "unknown"]
    )


def login_required(output):
    text = output.lower().replace("’", "'")
    return any(s in text for s in (
        "not logged in", "please log in", "access token has expired",
        "access token is not valid", "token has been revoked",
    ))


def failure_kind(output):
    text = output.lower()
    if login_required(text):
        return "auth"
    if any(s in text for s in ("account has expired", "subscription has expired", "subscription expired")):
        return "subscription"
    if any(s in text for s in ("no dedicated ip", "dedicated ip subscription", "preferred dedicated ip location", "you haven't selected a location")):
        return "destination"
    return "connect"


GROUPS = {"DEDICATED_IP": "Dedicated_IP", "DOUBLE_VPN": "Double_VPN",
          "ONION_OVER_VPN": "Onion_Over_VPN", "OVPN_OBFUSCATED": "Obfuscated_Servers"}


def requested_place(status):
    """What a connection was asked for, not the server NordVPN picked for it."""
    asked = status.get("parameters") or {}
    group = asked.get("group", "UNDEFINED")
    return tuple(asked.get(key, "") for key in ("serverName", "country", "city")) + (
        "" if group == "UNDEFINED" else group,)


def place_target(place):
    """The destination for a requested place, None if it cannot be expressed."""
    server, country, city, group = place
    if group == "DEDICATED_IP":
        return GROUPS[group]
    if server or country:
        target = server or "/".join(part.replace(" ", "_") for part in (country, city) if part)
    else:
        target = GROUPS.get(group) if group else "fastest"
    return target if valid_destination(target) else None


class UserChanges:
    """Tells a person's changes in NordVPN from everything else.

    It makes no difference whether they used the `nordvpn` command, the app or
    the tray icon: all of them reach NordVPN's daemon the same way.

    NordVPN's `byUser` field is always true, so this relies on how its updates
    differ (seen in 6.1.1, OpenVPN). A command to connect starts with a
    CONNECTING update without server details. A commanded disconnect ends with
    a DISCONNECTED update without them, while a lost connection keeps them or
    goes back to CONNECTING. Our own commands look the same as a person's, so
    `expect` announces them. Anything unclear is not reported.
    """

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.started = False
        self.up = False
        self.place = None
        self.attempt_since = None
        self.expected = None
        self.expected_until = 0

    def expect(self, action):
        self.expected = action
        self.expected_until = math.inf

    def finished(self):
        self.expected_until = self.clock() + TRAILING_SECONDS

    def ours(self, *actions):
        return self.expected in actions and self.clock() < self.expected_until

    def attempting(self):
        """Seconds that a person's own connect may still need."""
        if self.attempt_since is None or self.ours("connect"):
            return 0
        return max(0, self.attempt_since + HANG_SECONDS - self.clock())

    def observe(self, status):
        """Return "off", a requested place, or None if no person changed anything."""
        state = status.get("state")
        details = any(status.get(key) for key in ("hostname", "name", "country", "city"))
        # The first update describes the present, not a change.
        first, self.started = not self.started, True
        if state == "CONNECTING" and not details and not first:
            if not self.ours("connect"):
                self.attempt_since = self.clock()
        elif state == "PAUSED":
            self.up, self.attempt_since = True, None
        elif state == "CONNECTED":
            commanded, self.attempt_since = self.attempt_since is not None, None
            previous, self.place = self.place, requested_place(status)
            was_up, self.up = self.up, True
            if self.ours("connect"):
                self.expected = None
            elif (commanded and (status.get("parameters") or {}).get("source") == "MANUAL"
                    and not (was_up and previous == self.place)):
                return self.place
        elif state == "DISCONNECTED" and not details:
            attempted, self.attempt_since = self.attempt_since is not None, None
            was_up, self.up = self.up, False
            if self.ours("connect", "disconnect"):
                self.expected = None
            elif was_up and not attempted:
                return "off"
        return None


class Feed:
    """NordVPN's live status updates, read without blocking."""

    def __init__(self, process):
        self.process = process
        self.pending = ""
        # Whether NordVPN reported a login or a new end of the subscription.
        self.account_changed = False
        self.expiry = None
        self.decoder = json.JSONDecoder()
        self.text = codecs.getincrementaldecoder("utf-8")("replace")
        os.set_blocking(process.stdout.fileno(), False)

    def read(self):
        """Return new status updates, or None once the feed has ended."""
        ended = False
        while True:
            try:
                chunk = os.read(self.process.stdout.fileno(), 65536)
            except BlockingIOError:
                break
            if not chunk:
                ended = True
                break
            self.pending += self.text.decode(chunk)
        updates = []
        while self.pending.strip():
            self.pending = self.pending.lstrip()
            try:
                message, end = self.decoder.raw_decode(self.pending)
            except ValueError:
                break
            self.pending = self.pending[end:]
            if not isinstance(message, dict):
                continue
            if isinstance(message.get("connectionStatus"), dict):
                updates.append(message["connectionStatus"])
            # LOGIN is the default value, which the feed leaves out.
            if message.get("loginEvent", {}).get("type", "LOGIN") == "LOGIN" and "loginEvent" in message:
                self.account_changed = True
            # A failed connect also sends this, with the date unchanged.
            expiry = message.get("accountModification", {}).get("subscriptionExpiresAt", self.expiry)
            if self.expiry not in {None, expiry}:
                self.account_changed = True
            self.expiry = expiry
        # Updates right before the end can come from NordVPN shutting down.
        return None if ended else updates

    def close(self):
        self.process.terminate()
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.process.stdout.close()


class Commands:
    def __init__(self, nordvpn, nmcli, feed_command=(), curl="curl", probe=""):
        self.nordvpn = nordvpn
        self.nmcli = nmcli
        self.feed_command = feed_command
        self.curl = curl
        self.probe = probe
        self.env = {**os.environ, "LC_ALL": "C"}
        self.details = ""

    def run(self, args, timeout):
        try:
            result = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=self.env)
        except (OSError, subprocess.TimeoutExpired):
            return False, ""
        return result.returncode == 0, result.stdout + "\n" + result.stderr

    def status(self):
        self.details = ""
        ok, output = self.run([self.nordvpn, "status"], 3)
        if ok:
            # Share only the fields displayed by the shell, never arbitrary CLI diagnostics.
            fields = {"Status", "Server", "Hostname", "IP", "Country", "City", "Current technology",
                      "Current protocol", "Post-quantum VPN", "Transfer", "Uptime"}
            self.details = "\n".join(line for line in output.splitlines() if line.partition(":")[0] in fields)
            for line in output.splitlines():
                if line.startswith("Status:"):
                    return line.split(":", 1)[1].strip().lower()
        return "unavailable"

    def network_state(self):
        ok, output = self.run([self.nmcli, "-t", "-f", "STATE,CONNECTIVITY", "general", "status"], 3)
        if not ok:
            return "networkmanager"
        if internet_ready(output):
            return "online"
        connectivity = output.strip().split(":")[-1]
        if connectivity == "none" and self.networks():
            # The network is there, only the check got no answer at all.
            return "limited"
        return connectivity if connectivity in {"portal", "limited"} else "offline"

    def networks(self):
        """Identify the joined networks. Empty without any, None if unknown.

        NetworkManager numbers every activation, so joining the same network
        again also counts as a change. Tunnels are left out.
        """
        ok, output = self.run([self.nmcli, "-t", "-f", "ACTIVE-PATH,TYPE,STATE",
                               "connection", "show", "--active"], 3)
        if not ok:
            return None
        rows = [line.split(":") for line in output.splitlines()]
        return frozenset(row[0] for row in rows if len(row) == 3
                         and row[1] in NETWORK_TYPES and row[2] == "activated")

    def check_network(self, current=lambda: True, timeout=30):
        """Let NetworkManager test the internet connection now.

        Without internet this takes a while, so stop once `current` is false.
        Until the test ends, NetworkManager reports the result of the last one.
        So an unfinished test counts as no internet, whatever it reports.
        """
        finished, _ = self.run_while(
            [self.nmcli, "networking", "connectivity", "check"], timeout, current)
        network = self.network_state()
        return "limited" if network == "online" and not finished else network

    def vpn_works(self, current=lambda: True):
        """Load the test page the way every program would, through the VPN.

        NetworkManager's own result is no answer. It stays the old one for a
        while, and it can say "limited" although the VPN works.
        """
        if not self.probe:
            return self.check_network(current, PROBE_SECONDS) == "online"
        finished, output = self.run_while(
            [self.curl, "--silent", "--fail", "--max-time", str(PROBE_SECONDS), "--noproxy", "*", self.probe],
            PROBE_SECONDS + 1, current)
        return finished and output.startswith(PROBE_ANSWER)

    def run_while(self, args, timeout, current):
        """Run a command, but stop it once `current` is false.

        Return if it ended by itself, and its output.
        """
        try:
            process = subprocess.Popen(args, env=self.env, text=True, errors="replace",
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError:
            return True, ""
        deadline = time.monotonic() + timeout
        with process:
            while True:
                try:
                    return True, process.communicate(timeout=0.1)[0]
                except subprocess.TimeoutExpired:
                    if not current() or time.monotonic() >= deadline:
                        process.kill()
                        return False, ""

    def account(self):
        ok, output = self.run([self.nordvpn, "account"], 5)
        return "ready" if ok and not login_required(output) else "auth" if login_required(output) else "unknown"

    def apply(self, args, current=None):
        if current is None:
            ok, output = self.run([self.nordvpn, *args], HANG_SECONDS)
        else:
            try:
                with subprocess.Popen([self.nordvpn, *args], stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True, env=self.env) as process:
                    deadline = time.monotonic() + HANG_SECONDS
                    while True:
                        try:
                            output, _ = process.communicate(timeout=0.2)
                            ok = process.returncode == 0
                            break
                        except subprocess.TimeoutExpired:
                            canceled = not current()
                            if canceled or time.monotonic() >= deadline:
                                # The Nord CLI forwards SIGINT to the daemon as a
                                # ConnectCancel request. Follow up with the current
                                # desired state even if the vendor races completion.
                                try:
                                    process.send_signal(signal.SIGINT)
                                except ProcessLookupError:
                                    pass
                                try:
                                    process.communicate(timeout=1)
                                except subprocess.TimeoutExpired:
                                    process.kill()
                                    process.communicate()
                                return "canceled" if canceled else "timeout"
            except OSError:
                return "connect"
        # "Already connecting" does not prove this target was applied.
        if ok and (args[0] != "connect" or "You are connected to " in output):
            return "done"
        return failure_kind(output)

    def feed(self):
        return Feed(subprocess.Popen(self.feed_command, env=self.env, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL)) if self.feed_command else None

    def monitor(self):
        return subprocess.Popen([self.nmcli, "monitor"], env=self.env, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL)


class Reconciler:
    def __init__(self, store, commands, dedicated, clock=time.monotonic):
        self.store = store
        self.commands = commands
        self.dedicated = dedicated
        self.clock = clock
        self.revision = None
        self.was_online = False
        # Failed connects, internet checks on a network without internet, and
        # questions NordVPN did not answer.
        self.retry = Backoff(clock)
        self.internet = Backoff(clock)
        self.silence = Backoff(clock)
        self.connected_since = None
        self.last_message = None
        self.blocked_auth = False
        self.last_issue = ""
        self.unready_since = None
        self.last_status = None
        self.start_seen = False
        # The networks on which the VPN was established (None before the first
        # connection, empty if unknown), and other ones on which
        # it still has to prove itself, with the time it started there.
        self.vpn_networks = None
        self.restoring = None
        self.networks = None
        # NetworkManager's result can still be the one from before a hold.
        self.unproven = False
        self.feed = None
        self.changes = None
        self.unexplained_since = None
        self.off_since = None

    def follow(self, feed):
        """Take over a new live feed, or None when there is none."""
        self.feed = feed
        self.changes = UserChanges(self.clock) if feed else None
        self.unexplained_since = None
        self.off_since = None

    def adopt_changes(self):
        """Make changes a person made in NordVPN itself the wanted state."""
        updates = self.feed.read() if self.feed else []
        if updates is None:
            self.feed.close()
            self.follow(None)
            self.report("NordVPN's live updates stopped. Until they return, VPN changes made in NordVPN are undone.")
            return
        if self.feed and self.feed.account_changed:
            self.feed.account_changed = False
            self.retry.reset()
        change = None
        for update in updates:
            change = self.changes.observe(update) or change
        intent = self.store.get()
        if self.revision is not None and intent.revision != self.revision:
            # A newer request through Phenix wins over what happened before it.
            self.off_since = None
            return
        if change == "off":
            self.off_since = self.clock()
        elif change is not None:
            self.off_since = None
            target = place_target(change)
            if target is None:
                self.report("VPN was connected in NordVPN to a place that cannot be remembered.")
            self.store.adopt(True, target)
            self.report("VPN was connected in NordVPN; keeping it on.")
        if self.off_since is not None and self.clock() - self.off_since >= CONFIRM_OFF_SECONDS:
            self.off_since = None
            if intent.enabled and self.commands.account() != "auth":
                self.store.adopt(False)
                self.report("VPN was disconnected in NordVPN; staying off.")

    def unexplained(self, status, intent):
        """Seconds to wait for the update that explains NordVPN's state.

        Until then the state may be a person's change, so leave it alone.
        """
        if not self.feed:
            return 0
        if self.off_since is not None:
            return max(0.05, self.off_since + CONFIRM_OFF_SECONDS - self.clock())
        if not intent.enabled and status != "disconnected" and (seconds := self.changes.attempting()):
            return seconds
        surprising = (
            status == "disconnected" and self.changes.up if intent.enabled
            else status in {"connected", "connecting"} and not self.changes.up
            and not self.changes.ours("connect", "disconnect"))
        if not surprising:
            self.unexplained_since = None
            return 0
        if self.unexplained_since is None:
            self.unexplained_since = self.clock()
        return max(0, self.unexplained_since + EXPLAIN_SECONDS - self.clock())

    def report(self, message):
        if message != self.last_message:
            print(message, flush=True)
            self.last_message = message

    def network(self, status):
        """The network's state as far as it matters for the VPN."""
        network = self.commands.network_state()
        if self.networks is not None and not self.networks:
            # The tunnel alone keeps NetworkManager's last result alive.
            return "offline"
        if self.networks and network == "offline":
            # That result is old too, because a network is there.
            network = "limited"
        if network != "online" or status == "connected":
            self.unproven = False
        elif self.unproven:
            if self.internet.remaining():
                return "limited"
            network = self.commands.check_network(lambda: self.store.get().revision == self.revision)
            self.unproven = network != "online"
            if self.unproven:
                self.internet.failed()
                return network
        if network in {"limited", "portal"}:
            if status in {"connected", "connecting", "disconnecting"}:
                # This can be the VPN's own problem, so do not wait for the
                # network. After a network change, the VPN is checked.
                return "online"
            if not self.internet.remaining():
                # The result can be old, for example from before the VPN dropped.
                network = self.commands.check_network(lambda: self.store.get().revision == self.revision)
                if network in {"limited", "portal"}:
                    self.internet.failed()
        if network not in {"limited", "portal"}:
            self.internet.reset()
        return network

    def observe_networks(self, status):
        """Notice when a connection has to survive a change of the network."""
        answered = status in NORDVPN_STATES
        if not answered:
            # No answer is no news. The connection is still the same one.
            status = self.last_status
        if status == "connected" and self.last_status != "connected":
            # A connection whose start this service did not see has to prove
            # itself too. The network may have changed since.
            self.vpn_networks = (self.commands.networks() if self.start_seen else None) or frozenset()
        self.start_seen = answered
        self.last_status = status
        self.networks = None
        if status not in {"connecting", "connected"} or self.vpn_networks is None:
            self.restoring = None
            return
        self.networks = networks = self.commands.networks()
        if not networks or networks == self.vpn_networks:
            self.restoring = None
        elif self.restoring is None or self.restoring[0] != networks:
            self.restoring = networks, self.clock()

    def leave_connecting(self, intent):
        """Let NordVPN connect, unless the network has to be sorted out first.

        A login page is out of reach while NordVPN's firewall is up, so hold the
        VPN until NetworkManager reports internet. The firewall can also hide
        that there is a login page, so do not wait endlessly on a new network.
        """
        self.store.publish(intent, "connecting")
        if self.commands.network_state() == "portal":
            return self.hold(intent, "This network needs a login. VPN waits until then.")
        if self.restoring is None:
            return SAFETY_SECONDS
        if self.changes and not self.changes.up and (seconds := self.changes.attempting()):
            # A person started this connect, so it restores nothing.
            return seconds
        if remaining := max(0, self.restoring[1] + MOVED_SECONDS - self.clock()):
            return remaining
        return self.hold(intent, "NordVPN could not reconnect on the new network. Checking the network without it.")

    def check_tunnel(self, intent):
        """Find out if the VPN still works on another network than its first.

        NordVPN can say "connected" for minutes although nothing gets through.
        Return None if it works, or after how many seconds to look again.
        """
        networks, since = self.restoring
        self.report("The network changed. Checking that the VPN still works.")
        works = self.commands.vpn_works(lambda: self.store.get() == intent)
        if self.store.get() != intent:
            return 0
        if works:
            self.report("The VPN still works after the network change.")
            self.vpn_networks, self.restoring = networks, None
            return None
        self.store.publish(intent, "connecting")
        network = self.commands.network_state()
        if network != "portal" and (remaining := max(0, since + MOVED_SECONDS - self.clock())):
            return min(remaining, PROBE_PAUSE)
        return self.hold(intent, "The VPN stopped working after a network change. Connecting it again.")

    def hold(self, intent, message):
        """Disconnect without changing the wanted state, so the network can be checked."""
        if self.changes:
            self.changes.expect("disconnect")
        result = self.commands.apply(["disconnect"], lambda: self.store.get() == intent)
        if self.changes:
            self.changes.finished()
        if self.store.get() != intent:
            return 0
        if result != "done":
            if self.restoring is not None:
                self.restoring = self.restoring[0], self.clock()
            return MOVED_SECONDS
        # Once per network. From here on the usual checks and retries apply.
        if self.restoring is not None:
            self.vpn_networks, self.restoring = self.restoring[0], None
        self.connected_since = None
        self.retry.reset()
        self.internet.reset()
        self.unproven = True
        self.report(message)
        return 1

    def tick(self):
        """Bring NordVPN closer to the wanted state.

        Returns after how many seconds to look again if no event comes first.
        """
        # Read NordVPN's state before its updates, so they can explain it.
        status = self.commands.status()
        self.observe_networks(status)
        self.adopt_changes()
        intent = self.store.get()
        if intent.revision != self.revision:
            self.retry.reset()
            self.internet.reset()
            self.revision = intent.revision
            self.connected_since = None

        def publish(phase, seconds=0, issue=""):
            details = self.commands.details if phase in {"connected", "off"} else ""
            self.store.publish(intent, phase, seconds, issue, details)
            return seconds or SAFETY_SECONDS

        def silent(phase):
            self.silence.failed()
            publish(phase)
            return self.silence.remaining()

        answered = status in NORDVPN_STATES
        if answered:
            self.unready_since = None
            if not self.blocked_auth:
                self.silence.reset()
        elif self.unready_since is None:
            self.unready_since = self.clock()
        if seconds := self.unexplained(status, intent):
            if status == "connecting":
                publish("connecting")
            return seconds
        if not intent.enabled:
            if status == "disconnected":
                return publish("off")
            if not answered:
                return silent("unavailable")
            if status == "disconnecting":
                return publish("disconnecting")
            if self.retry.remaining():
                return publish("disconnecting", self.retry.remaining(), "disconnect")
            action = ["disconnect"]
        else:
            args = connect_args(intent.target, self.dedicated)
            network = self.network(status)
            online = network == "online"
            if online and not self.was_online:
                self.retry.reset()
            self.was_online = online
            if not online:
                return publish("waiting", self.internet.remaining(), network)
            already_selected = self.store.applied() == [intent.revision, args]
            if status == "connected" and already_selected:
                if self.connected_since is None:
                    self.connected_since = self.clock()
                self.blocked_auth = False
                if self.restoring is not None and (seconds := self.check_tunnel(intent)) is not None:
                    return seconds
                return publish("connected")
            if status == "disconnecting":
                return publish("disconnecting")
            if status == "paused" and already_selected:
                # NordVPN reconnects by itself when the chosen time is over.
                return publish("paused")
            if not answered:
                waited = self.clock() - self.unready_since
                if waited < STARTING_SECONDS:
                    publish("starting")
                    return STARTING_SECONDS - waited
                return silent("unavailable")
            if self.blocked_auth:
                account = self.commands.account()
                if account == "auth":
                    # NordVPN announces the next login.
                    return publish("sign-in")
                if account != "ready":
                    return silent("sign-in")
                self.blocked_auth = False
                self.retry.reset()
            if status == "connecting":
                return self.leave_connecting(intent)
            if self.connected_since is not None:
                # Reconnect at once, unless connections keep breaking right away.
                if self.clock() - self.connected_since >= RETRY_MIN:
                    self.retry.reset()
                self.connected_since = None
            if self.retry.remaining():
                return publish("retrying", self.retry.remaining(), self.last_issue)
            action = args

        if self.store.get() != intent:
            return 0
        publish("connecting" if intent.enabled else "disconnecting")
        if self.changes:
            self.changes.expect(action[0])
        result = self.commands.apply(action, lambda: self.store.get() == intent)
        if self.changes:
            self.changes.finished()
        if self.store.get() != intent or result == "canceled":
            self.retry.reset()
            return 0
        if result == "auth" and intent.enabled:
            self.blocked_auth = True
            return publish("sign-in")
        if result == "done" and intent.enabled:
            self.store.mark_applied(intent, action)
        self.last_issue = result if result != "done" else ""
        self.connected_since = None
        self.retry.failed()
        self.report(f"VPN {action[0]} requested." if result == "done"
                    else f"VPN {action[0]} did not complete; will retry.")
        if result == "done":
            # Confirm the finished change right away.
            publish("connecting" if intent.enabled else "disconnecting")
            return 1
        return publish("retrying" if intent.enabled else "disconnecting",
                       self.retry.remaining(), self.last_issue)


def wait_for_account(store, commands, token_file, events):
    attempted = store.path / "bootstrap-token-attempted"
    started = time.monotonic()
    silence = Backoff()
    while True:
        intent = store.get()
        account = commands.account()
        if account == "ready":
            store.publish(intent, "starting")
            return
        network = commands.network_state()
        seconds = SAFETY_SECONDS
        if account == "auth" and network == "online":
            if token_file and not attempted.exists():
                try:
                    token = token_file.read_text().strip()
                except OSError:
                    token = ""
                attempted.touch(mode=0o600)
                if token:
                    store.publish(intent, "starting")
                    commands.run([commands.nordvpn, "login", "--token", token], 25)
                    continue
            store.publish(intent, "sign-in" if intent.enabled else "off")
        elif not intent.enabled:
            store.publish(intent, "off")
        elif network != "online":
            store.publish(intent, "waiting", issue=network)
        else:
            store.publish(intent, "unavailable" if time.monotonic() - started >= STARTING_SECONDS else "starting")
        if account != "auth":
            # NordVPN gave no usable answer, and nothing says when it will.
            silence.failed()
            seconds = silence.remaining()
        events.wait(seconds, intent.revision)
        if events.feed is not None and events.feed.read() is None:
            events.feed.close()
            events.feed_closed()


def watch_intent(path):
    # Watch the directory, not the inode replaced by atomic_json. Re-read the
    # revision on wake so our own status writes never trigger another probe.
    import ctypes
    libc = ctypes.CDLL(None)
    fd = libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
    if fd < 0:
        return None
    # IN_CLOSE_WRITE | IN_MOVED_FROM | IN_MOVED_TO | IN_DELETE
    if libc.inotify_add_watch(fd, os.fsencode(path), 0x008 | 0x040 | 0x080 | 0x200) < 0:
        os.close(fd)
        return None
    return fd


class Events:
    """Everything that can call for a new look at the VPN.

    That is a new wanted state, a change in NetworkManager and an update from
    NordVPN. A source that ended is reopened, with growing pauses if it fails.
    """

    def __init__(self, store, commands):
        self.store = store
        self.commands = commands
        self.intent = watch_intent(store.path)
        self.monitor = None
        self.monitor_retry = Backoff()
        self.feed = None
        self.feed_retry = Backoff()
        self.feed_since = 0

    def open(self):
        if self.monitor is None and not self.monitor_retry.remaining():
            self.monitor_retry.failed()
            try:
                self.monitor = self.commands.monitor()
            except OSError:
                pass
        if self.feed is None and not self.feed_retry.remaining():
            self.feed_retry.failed()
            try:
                self.feed = self.commands.feed()
                self.feed_since = time.monotonic()
            except OSError:
                pass

    def feed_closed(self):
        self.feed = None
        if time.monotonic() - self.feed_since >= RETRY_MIN:
            # NordVPN itself restarted, so there is no reason to hold back.
            self.feed_retry.reset()

    def wait(self, seconds, revision=None):
        """Return at the next event, or after so many seconds."""
        self.open()
        deadline = time.monotonic() + seconds
        for source, retry in ((self.monitor, self.monitor_retry), (self.feed, self.feed_retry)):
            if source is None:
                deadline = min(deadline, retry.deadline)
        if self.intent is None:
            deadline = min(deadline, time.monotonic() + 1)
        monitor = self.monitor.stdout if self.monitor is not None else None
        feed = self.feed.process.stdout if self.feed is not None else None
        readers = [reader for reader in (self.intent, monitor, feed) if reader is not None]
        while (remaining := deadline - time.monotonic()) > 0:
            ready = select.select(readers, [], [], remaining)[0]
            if self.intent in ready:
                os.read(self.intent, 65536)
                # Our own status writes also arrive here.
                try:
                    if self.store.get().revision != revision:
                        return
                except (OSError, ValueError):
                    return
            if feed in ready:
                # The reader of the feed collects the update itself.
                return
            if monitor in ready:
                if os.read(monitor.fileno(), 65536):
                    self.monitor_retry.reset()
                    # One change in the network prints several lines.
                    time.sleep(0.25)
                else:
                    self.monitor.wait(timeout=2)
                    monitor.close()
                    self.monitor = None
                return

    def close(self):
        if self.feed is not None:
            self.feed.close()
        if self.intent is not None:
            os.close(self.intent)
        if self.monitor is not None:
            self.monitor.terminate()
            self.monitor.wait(timeout=2)
            self.monitor.stdout.close()


def supervise(reconciler, events):
    while True:
        events.open()
        if reconciler.feed is not events.feed:
            reconciler.follow(events.feed)
        interval = SAFETY_SECONDS
        try:
            interval = reconciler.tick()
        except (OSError, ValueError):
            # Do not silently restore the default on a corrupt intent.
            reconciler.report("Cannot read or persist VPN intent; no default applied.")
        if events.feed is not None and reconciler.feed is None:
            events.feed_closed()
        events.wait(interval, reconciler.revision)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--nordvpn", required=True)
    parser.add_argument("--nmcli", required=True)
    parser.add_argument("--curl", default="curl")
    parser.add_argument("--probe", default="", metavar="URL",
                        help="address with which NetworkManager tests the internet")
    parser.add_argument("--dedicated", action="store_true")
    parser.add_argument("--start-enabled", action="store_true")
    parser.add_argument("--token-file", type=Path)
    parser.add_argument("--feed", action="append", default=[], metavar="ARG",
                        help="command that prints NordVPN's live updates, one argument each")
    parser.add_argument("command", choices=["connect", "disconnect", "intent", "prepare-account", "run", "stopped"])
    parser.add_argument("target", nargs="?")
    args = parser.parse_args()
    if args.target is not None and args.command != "connect":
        parser.error("only connect accepts a target")
    store = Store(args.state_dir, args.start_enabled, args.dedicated)
    try:
        if args.command in {"prepare-account", "run"}:
            # Protect against accidentally starting a second owner by hand.
            with (args.state_dir / "supervisor.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                commands = Commands(args.nordvpn, args.nmcli, args.feed, args.curl, args.probe)
                events = Events(store, commands)
                try:
                    if args.command == "run":
                        supervise(Reconciler(store, commands, args.dedicated), events)
                    else:
                        wait_for_account(store, commands, args.token_file, events)
                finally:
                    events.close()
        elif args.command == "stopped":
            store.publish(store.get(), "unavailable")
        else:
            intent = (store.get() if args.command == "intent"
                      else store.set(args.command == "connect", args.target))
            print(json.dumps(store.view(intent)))
    except (OSError, ValueError) as error:
        parser.exit(1, f"phenix-vpn: {error}\n")


if __name__ == "__main__":
    main()
