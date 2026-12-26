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
import sys
import tempfile
import time
import uuid

TARGET = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.\-]{0,80}\Z")
RECHECK_SECONDS = 5
# Leave room for both CLI timeouts before the 35s stale-worker deadline.
IDLE_SECONDS = 22
STALE_SECONDS = 35
# A connect attempt may use its whole 25s CLI timeout.
SETTLE_SECONDS = 45
SETTLE_GRACE = 5
# How long an unexplained change in NordVPN may wait for its live update.
EXPLAIN_SECONDS = 3
# A person's connect that has not finished by then no longer holds us back.
ATTEMPT_SECONDS = 60
# NordVPN disconnects before it ends a login, so check the login a bit later.
CONFIRM_OFF_SECONDS = 1.5
# How long updates about our own command may trail it.
TRAILING_SECONDS = 10
RETRY_MIN = 5
RETRY_MAX = 60


@dataclass(frozen=True)
class Intent:
    enabled: bool
    target: str
    revision: str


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
        # Coalesce duplicate link events, but keep a heartbeat for stale-worker detection.
        if self.last_snapshot and self.last_snapshot[0] == data and now - self.last_snapshot[1] < RECHECK_SECONDS:
            return
        atomic_json(self.path / "status.json", {
            **data, "at": now, "retryAt": now + seconds, "publishedMs": round(time.time() * 1000),
        }, durable=False)
        self.last_snapshot = (data, now)

    def view(self, intent):
        snapshot = read_json(self.path / "status.json") or {}
        match = snapshot.get("revision") == intent.revision
        phase = snapshot.get("phase", "working") if match else "working"
        age = time.monotonic() - snapshot.get("at", 0)
        # A stopped/crashed worker doesn't leave a permanent spinner or countdown.
        if (match or snapshot) and age > STALE_SECONDS:
            phase = "unavailable"
        return {
            **asdict(intent), "phase": phase,
            "issue": snapshot.get("issue", "") if match and phase != "unavailable" else "",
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
    """Tells a person's changes in NordVPN's app or tray icon from everything else.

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
        return (self.attempt_since is not None and not self.ours("connect")
                and self.clock() - self.attempt_since < ATTEMPT_SECONDS)

    def observe(self, status):
        """Return "off", a requested place, or None if no person changed anything."""
        state = status.get("state")
        details = any(status.get(key) for key in ("hostname", "name", "country", "city"))
        # The first update describes the present, not a change.
        first, self.started = not self.started, True
        if state == "CONNECTING" and not details and not first:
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
            if isinstance(message, dict) and isinstance(message.get("connectionStatus"), dict):
                updates.append(message["connectionStatus"])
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
    def __init__(self, nordvpn, nmcli, feed_command=()):
        self.nordvpn = nordvpn
        self.nmcli = nmcli
        self.feed_command = feed_command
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
        fields = output.strip().split(":")
        return fields[-1] if fields[-1] in {"portal", "limited"} else "offline"

    def online(self):
        return self.network_state() == "online"

    def account(self):
        ok, output = self.run([self.nordvpn, "account"], 5)
        return "ready" if ok and not login_required(output) else "auth" if login_required(output) else "unknown"

    def apply(self, args, current=None):
        if current is None:
            ok, output = self.run([self.nordvpn, *args], 25)
        else:
            try:
                with subprocess.Popen([self.nordvpn, *args], stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True, env=self.env) as process:
                    deadline = time.monotonic() + 25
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
        self.deadline = 0
        self.delay = RETRY_MIN
        self.ever_connected = False
        self.last_message = None
        self.blocked_auth = False
        self.last_issue = ""
        self.unready_since = None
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
            return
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
        """Whether NordVPN's state may be a person's change whose update is still due."""
        if not self.feed:
            return False
        if self.off_since is not None or not intent.enabled and self.changes.attempting():
            return True
        surprising = (
            status == "disconnected" and self.changes.up if intent.enabled
            else status in {"connected", "connecting"} and not self.changes.up
            and not self.changes.ours("connect", "disconnect"))
        if not surprising:
            self.unexplained_since = None
            return False
        if self.unexplained_since is None:
            self.unexplained_since = self.clock()
        return self.clock() - self.unexplained_since < EXPLAIN_SECONDS

    def report(self, message):
        if message != self.last_message:
            print(message, flush=True)
            self.last_message = message

    def reset_retry(self):
        self.deadline = 0
        self.delay = RETRY_MIN

    def tick(self):
        # Read NordVPN's state before its updates, so they can explain it.
        status = self.commands.status()
        self.adopt_changes()
        intent = self.store.get()
        if intent.revision != self.revision:
            self.reset_retry()
            self.revision = intent.revision
            self.ever_connected = False

        def publish(phase, seconds=0, issue=""):
            details = self.commands.details if phase in {"connected", "off"} else ""
            self.store.publish(intent, phase, seconds, issue, details)
            return IDLE_SECONDS if phase in {"connected", "off", "waiting"} else RECHECK_SECONDS

        if status in {"connected", "disconnected", "connecting", "disconnecting", "paused"}:
            self.unready_since = None
        elif self.unready_since is None:
            self.unready_since = self.clock()
        if self.unexplained(status, intent):
            if status == "connecting":
                publish("connecting")
            return 0.5
        if not intent.enabled:
            if status == "disconnected":
                return publish("off")
            if status not in {"connected", "connecting", "disconnecting", "paused"}:
                return publish("unavailable")
            if status == "disconnecting" or self.clock() < self.deadline:
                return publish("disconnecting", issue="disconnect" if self.clock() < self.deadline else "")
            action = ["disconnect"]
        else:
            args = connect_args(intent.target, self.dedicated)
            network = self.commands.network_state()
            online = network == "online"
            if online and not self.was_online:
                self.reset_retry()
            self.was_online = online
            if not online:
                return publish("waiting", issue=network)
            already_selected = self.store.applied() == [intent.revision, args]
            if status == "connected" and already_selected:
                if not self.ever_connected:
                    self.reset_retry()
                    self.ever_connected = True
                self.blocked_auth = False
                return publish("connected")
            if status == "disconnecting":
                return publish("disconnecting")
            if status == "paused" and already_selected:
                # NordVPN reconnects by itself when the chosen time is over.
                return publish("paused")
            if status not in {"connected", "disconnected", "connecting", "paused"}:
                return publish("unavailable" if self.clock() - self.unready_since >= 15 else "starting")
            if self.blocked_auth:
                if self.commands.account() != "ready":
                    return publish("sign-in")
                self.blocked_auth = False
                self.reset_retry()
            if status == "connecting":
                return publish("connecting")
            if self.clock() < self.deadline:
                return publish("retrying", self.deadline - self.clock(), self.last_issue)
            action = args

        if self.store.get() != intent:
            return
        publish("connecting" if intent.enabled else "disconnecting")
        if self.changes:
            self.changes.expect(action[0])
        result = self.commands.apply(action, lambda: self.store.get() == intent)
        if self.changes:
            self.changes.finished()
        if self.store.get() != intent or result == "canceled":
            self.reset_retry()
            return
        if result == "auth" and intent.enabled:
            self.blocked_auth = True
            return publish("sign-in")
        if result == "done" and intent.enabled:
            self.store.mark_applied(intent, action)
        self.last_issue = result if result != "done" else ""
        self.deadline = self.clock() + self.delay
        self.delay = min(RETRY_MAX, self.delay * 2)
        self.ever_connected = False
        publish("connecting" if result == "done" and intent.enabled else
                "retrying" if intent.enabled else "disconnecting",
                self.deadline - self.clock(), self.last_issue)
        self.report(f"VPN {action[0]} requested." if result == "done"
                    else f"VPN {action[0]} did not complete; will retry.")
        # Confirm a finished change right away, a waiting command reports it.
        return 1 if result == "done" else RECHECK_SECONDS


def wait_for_account(store, commands, token_file):
    attempted = store.path / "bootstrap-token-attempted"
    started = time.monotonic()
    while True:
        intent = store.get()
        account = commands.account()
        if account == "ready":
            store.publish(intent, "starting")
            return
        network = commands.network_state()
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
            store.publish(intent, "unavailable" if time.monotonic() - started >= 15 else "starting")
        time.sleep(RECHECK_SECONDS)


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


def supervise(reconciler, commands):
    monitor = None
    feed_retry = 0
    events = watch_intent(reconciler.store.path)

    def changed():
        try:
            return reconciler.store.get().revision != reconciler.revision
        except (OSError, ValueError):
            return False
    try:
        while True:
            if monitor is None:
                try:
                    monitor = commands.monitor()
                except OSError:
                    pass
            if reconciler.feed is None and time.monotonic() >= feed_retry:
                feed_retry = time.monotonic() + RECHECK_SECONDS
                try:
                    reconciler.follow(commands.feed())
                except OSError:
                    pass
            interval = RECHECK_SECONDS
            try:
                interval = reconciler.tick() or RECHECK_SECONDS
            except (OSError, ValueError):
                # Do not silently restore the default on a corrupt intent.
                reconciler.report("Cannot read or persist VPN intent; no default applied.")
            if monitor is None or events is None:
                interval = min(interval, RECHECK_SECONDS)
            deadline = time.monotonic() + interval
            readers = [monitor.stdout] if monitor is not None else []
            if events is not None:
                readers.append(events)
            feed = reconciler.feed
            if feed is not None:
                readers.append(feed.process.stdout)
            while (remaining := deadline - time.monotonic()) > 0:
                ready = select.select(readers, [], [], remaining if events is not None else min(1, remaining))[0]
                if events in ready:
                    os.read(events, 65536)
                if changed() or (feed is not None and feed.process.stdout in ready):
                    break
                if monitor is None or monitor.stdout not in ready:
                    continue
                if not os.read(monitor.stdout.fileno(), 65536):
                    monitor.wait(timeout=2)
                    monitor.stdout.close()
                    monitor = None
                else:
                    time.sleep(0.25)
                    break
                readers = [reader for reader in readers if not getattr(reader, "closed", False)]
                deadline = min(deadline, time.monotonic() + RECHECK_SECONDS)
    finally:
        if reconciler.feed is not None:
            reconciler.feed.close()
        if events is not None:
            os.close(events)
        if monitor is not None:
            monitor.terminate()
            monitor.wait(timeout=2)
            monitor.stdout.close()


def vendor_target(words):
    """Translate `nordvpn connect` arguments to a destination, None for a plain connect."""
    parser = argparse.ArgumentParser(prog="nordvpn connect", add_help=False, allow_abbrev=False)
    parser.add_argument("-g", "--group")
    parser.add_argument("place", nargs="*")
    args = parser.parse_intermixed_args(words)
    if args.group is None:
        # A country and city stay separate; NordVPN joins longer names with spaces itself.
        return ("/" if len(args.place) == 2 else " ").join(args.place) or None
    if args.place:
        parser.error("choose either a group or a place, Phenix cannot remember both")
    # NordVPN also accepts a group in place of a destination.
    return "Dedicated_IP" if args.group.lower() == "dedicated_ip" else args.group


def outcome(view, waited):
    """Exit status and message once a requested change has settled, else None."""
    phase, issue, place = view["phase"], view["issue"], view["resolvedTarget"]
    if not view["enabled"]:
        if phase == "off":
            return 0, "VPN is off and stays off until you connect again or reboot."
    elif phase == "connected":
        return 0, f"VPN is connected ({place})."
    elif phase == "sign-in":
        return 1, "VPN is switched on, but NordVPN needs you to sign in: nordvpn login"
    elif phase == "waiting":
        return 1, f"VPN is switched on and connects once the network is ready ({issue})."
    elif phase == "retrying":
        return 1, f"VPN is switched on, but connecting to {place} failed ({issue}). Phenix keeps retrying."
    # A snapshot can look stale until the service picks up the change.
    if phase == "unavailable" and waited >= SETTLE_GRACE:
        return 1, "The change is saved, but the VPN service is not responding: systemctl status phenix-nordvpn"
    if waited >= SETTLE_SECONDS:
        return 1, "The change is saved, but the VPN has not settled yet: nordvpn status"
    return None


def settle(store, intent, poll=0.2):
    started = time.monotonic()
    while True:
        current = store.get()
        if current.revision != intent.revision:
            return 1, "Another VPN request replaced this one."
        result = outcome(store.view(current), time.monotonic() - started)
        if result:
            return result
        time.sleep(poll)


def vendor_command(store, nordvpn, words):
    """Run a `nordvpn` command line, recording connect and disconnect as intent."""
    command = {"c": "connect", "d": "disconnect"}.get(words[0], words[0]) if words else ""
    # Shell completion reruns the typed command with its own flag, so a Tab
    # press must never change the VPN.
    if (command not in {"connect", "disconnect"}
            or any(word in {"-h", "--help", "--generate-bash-completion"} for word in words)):
        os.execv(nordvpn, ["nordvpn", *words])
    if command == "disconnect" and len(words) > 1:
        return 2, "nordvpn disconnect takes no arguments."
    # Files written by another user, such as root, would lock the service out.
    if os.geteuid() != store.path.stat().st_uid:
        return 1, "Run this as the desktop user, without sudo."
    target = vendor_target(words[1:]) if command == "connect" else None
    return settle(store, store.set(command == "connect", target))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--nordvpn", required=True)
    parser.add_argument("--nmcli", required=True)
    parser.add_argument("--dedicated", action="store_true")
    parser.add_argument("--start-enabled", action="store_true")
    parser.add_argument("--token-file", type=Path)
    parser.add_argument("--feed", action="append", default=[], metavar="ARG",
                        help="command that prints NordVPN's live updates, one argument each")
    parser.add_argument("command", choices=["connect", "disconnect", "intent", "prepare-account", "run", "nordvpn"])
    parser.add_argument("rest", nargs=argparse.REMAINDER, metavar="target")
    args = parser.parse_args()
    if args.rest and args.command not in {"connect", "nordvpn"}:
        parser.error("only connect accepts a target")
    if len(args.rest) > 1 and args.command == "connect":
        parser.error("connect accepts one target")
    store = Store(args.state_dir, args.start_enabled, args.dedicated)
    try:
        if args.command == "prepare-account":
            wait_for_account(store, Commands(args.nordvpn, args.nmcli), args.token_file)
        elif args.command == "run":
            # Protect against accidentally starting a second owner by hand.
            with (args.state_dir / "supervisor.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                commands = Commands(args.nordvpn, args.nmcli, args.feed)
                supervise(Reconciler(store, commands, args.dedicated), commands)
        elif args.command == "nordvpn":
            status, message = vendor_command(store, args.nordvpn, args.rest)
            print(message, file=sys.stderr if status else sys.stdout)
            raise SystemExit(status)
        else:
            target = args.rest[0] if args.rest else None
            intent = (store.get() if args.command == "intent"
                      else store.set(args.command == "connect", target))
            print(json.dumps(store.view(intent)))
    except (OSError, ValueError) as error:
        parser.exit(1, f"phenix-vpn: {error}\n")
    except KeyboardInterrupt:
        parser.exit(130, "Stopped waiting. The VPN request stays in place.\n")


if __name__ == "__main__":
    main()
