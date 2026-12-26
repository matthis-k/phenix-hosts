"""Replays NetworkManager / NordVPN state without changing the host network."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "modules/nixos/services/nordvpn-reconcile.py"
spec = importlib.util.spec_from_file_location("nordvpn_reconcile", SOURCE)
vpn = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = vpn
spec.loader.exec_module(vpn)


class Fake:
    def __init__(self):
        self.state = "disconnected"
        self.details = ""
        self.ready = False
        self.succeed = True
        self.calls = []
        self.after = None
        self.issue = "connect"
        self.auth_state = "ready"
        self.network = "offline"

    def status(self):
        return self.state

    def online(self):
        return self.ready

    def network_state(self):
        return "online" if self.ready else self.network

    def account(self):
        return self.auth_state

    def apply(self, args, current=None):
        self.calls.append(args)
        if self.succeed:
            self.state = "connected" if args[0] == "connect" else "disconnected"
        if self.after:
            self.after()
        return "done" if self.succeed else self.issue


class LocalAllowlistTests(unittest.TestCase):
    def test_silent_vendor_timeout_does_not_block_reconciler(self):
        helper = SOURCE.with_name("nordvpn-allowlist.sh")
        result = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", """
source "$1"
timeout() {
    shift
    case "$*" in
        *'port 5353 protocol UDP') echo "Port 5353 (UDP) is already on the allowlist."; return 1 ;;
        *'subnet 224.0.0.0/24') return 124 ;;
        *) printf '%s\n' "$*";;
    esac
}
nordvpn_local_allowlist fake-nordvpn
echo "reconciler reached"
""", "test", str(helper)],
            capture_output=True, text=True, check=True,
        )
        self.assertIn("already on the allowlist", result.stdout)
        self.assertIn("port 53317 protocol TCP", result.stdout)
        self.assertIn("port 53317 protocol UDP", result.stdout)
        self.assertIn("reconciler reached", result.stdout)
        self.assertEqual(
            result.stderr,
            "NordVPN local allowlist rule not applied (subnet 224.0.0.0/24; "
            "exit 124): no CLI output\n",
        )


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.store = vpn.Store(self.path, start_enabled=True, dedicated=True)
        self.fake = Fake()
        self.time = 0
        self.worker = self.reconciler()

    def reconciler(self):
        return vpn.Reconciler(self.store, self.fake, dedicated=True, clock=lambda: self.time)

    def test_boot_offline_connects_to_configured_group_on_link_recovery(self):
        self.worker.tick()
        self.assertEqual(self.fake.calls, [])
        self.fake.ready = True
        self.worker.tick()
        self.worker.tick()
        self.assertEqual(self.fake.calls, [["connect", "--group", "Dedicated_IP"]])

    def test_destination_survives_restart_and_tunnel_loss(self):
        self.store.set(True, "Germany")
        self.fake.ready = True
        self.worker.tick()
        self.worker = self.reconciler()
        self.worker.tick()
        self.assertEqual(self.fake.calls, [["connect", "Germany"]])
        self.fake.state = "disconnected"
        self.worker.tick()
        self.assertEqual(self.fake.calls[-1], ["connect", "Germany"])
        self.assertEqual(len(self.fake.calls), 2)

    def test_city_selection_reconnects_to_the_same_city(self):
        self.store.set(True, "Germany/Frankfurt_am_Main")
        self.worker.tick()
        self.assertEqual(self.fake.calls, [])
        self.fake.ready = True
        self.worker.tick()
        self.worker = self.reconciler()
        self.worker.tick()
        self.fake.state = "disconnected"
        self.worker.tick()
        self.assertEqual(self.fake.calls, [["connect", "Germany", "Frankfurt_am_Main"]] * 2)
        for target in ("Germany/--help", "Germany/Berlin/local", "Germany/"):
            with self.assertRaises(ValueError):
                self.store.set(True, target)

    def test_off_survives_service_restart_and_network_changes(self):
        self.store.set(True, "Germany")
        self.store.set(False)
        self.worker = self.reconciler()
        self.fake.state = "connected"
        self.worker.tick()
        self.fake.ready = True
        self.worker.tick()
        self.assertEqual(self.fake.calls, [["disconnect"]])
        self.assertEqual(self.store.set(True).target, "Germany")

    def test_next_boot_uses_config_not_previous_runtime_intent(self):
        for start_enabled in (False, True):
            with self.subTest(start_enabled=start_enabled), tempfile.TemporaryDirectory() as path:
                # Model systemd's empty /run on a new boot: do not copy any
                # files from the previous runtime directory.
                previous = vpn.Store(self.path, start_enabled)
                previous.set(not start_enabled, "Germany")
                next_boot = vpn.Store(Path(path), start_enabled)
                self.assertEqual(next_boot.get(), vpn.Intent(start_enabled, "default", "initial"))
                fake = Fake()
                worker = vpn.Reconciler(next_boot, fake, dedicated=True)
                worker.tick()
                self.assertEqual(fake.calls, [])
                fake.ready = True
                worker.tick()
                self.assertEqual(fake.calls, [["connect", "--group", "Dedicated_IP"]] if start_enabled else [])

    def test_off_accepted_while_connect_in_flight(self):
        self.fake.after = lambda: self.store.set(False)
        self.fake.ready = True
        self.worker.tick()
        self.fake.after = None
        self.worker.tick()
        self.assertEqual(self.fake.calls, [["connect", "--group", "Dedicated_IP"], ["disconnect"]])
        self.assertIsNone(self.store.applied())

    def test_no_attempt_while_nordvpn_reports_transitional_or_unavailable(self):
        self.fake.ready = True
        for state in ("connecting", "disconnecting", "unavailable"):
            self.fake.state = state
            self.worker.tick()
        self.assertEqual(self.fake.calls, [])

    def test_pause_is_left_alone_until_the_user_connects_or_disconnects(self):
        self.fake.ready = True
        self.worker.tick()
        self.worker.tick()
        connect = ["connect", "--group", "Dedicated_IP"]
        self.fake.state = "paused"
        self.worker.tick()
        self.assertEqual(self.snapshot()["phase"], "paused")
        self.assertEqual(self.fake.calls, [connect])
        self.store.set(True)
        self.worker.tick()
        self.assertEqual(self.fake.calls, [connect, connect])
        self.fake.state = "paused"
        self.store.set(False)
        self.worker.tick()
        self.assertEqual(self.fake.calls, [connect, connect, ["disconnect"]])

    def test_destination_change_on_existing_tunnel(self):
        self.fake.ready = True
        self.worker.tick()
        self.store.set(True, "fastest")
        self.worker.tick()
        self.assertEqual(self.fake.calls, [["connect", "--group", "Dedicated_IP"], ["connect"]])

    def test_backoff_and_fresh_connectivity(self):
        self.fake.ready = True
        self.fake.succeed = False
        self.worker.tick()
        for moment in (0, 1, 4):
            self.time = moment
            self.worker.tick()
        self.assertEqual(len(self.fake.calls), 1)
        self.time = 5
        self.worker.tick()
        self.assertEqual(len(self.fake.calls), 2)
        self.fake.ready = False
        self.worker.tick()
        self.fake.ready = True
        self.worker.tick()
        self.assertEqual(len(self.fake.calls), 3)
        for moment in (10, 20, 40, 80, 140, 200):
            self.time = moment
            self.worker.tick()
        self.assertLessEqual(self.worker.delay, vpn.RETRY_MAX)

    def test_transient_connected_before_first_success_not_assumed_correct_target(self):
        self.fake.state = "connected"
        self.fake.ready = True
        self.worker.tick()
        self.assertEqual(self.fake.calls, [["connect", "--group", "Dedicated_IP"]])

    def test_corrupt_state_never_falls_back_to_auto_on(self):
        (self.path / "intent.json").write_text('{"enabled":true,"target":"Germany"}')
        with self.assertRaises(ValueError):
            self.worker.tick()
        self.assertEqual(self.fake.calls, [])
        with self.assertRaises(ValueError):
            self.store.set(True)
        self.assertFalse(self.store.set(False).enabled)
        self.worker.tick()
        self.assertEqual(self.fake.calls, [])

    def test_selecting_already_applied_target_is_idempotent(self):
        choice = self.store.set(True, "Germany")
        self.fake.ready = True
        self.worker.tick()
        self.assertEqual(self.store.set(True, "Germany"), choice)
        self.worker.tick()
        self.assertEqual(self.fake.calls, [["connect", "Germany"]])

    def test_networkmanager_accepts_full_or_global_unknown_only(self):
        for state in ("connected:full", "connected:unknown"):
            self.assertTrue(vpn.internet_ready(state))
        for state in ("connected (local only):unknown", "connected:portal", "connected:limited",
                      "connecting:unknown", "disconnected:none", ""):
            self.assertFalse(vpn.internet_ready(state))

    def test_only_confirmed_vendor_connect_marks_destination(self):
        cmds = vpn.Commands("unused", "unused")
        for reply, expected in [
            ("You are already connected to NordVPN.", False),
            ("You are connected to Germany (de-fake)!", True),
            ("Connecting to Germany", False),
        ]:
            cmds.run = lambda args, timeout: (True, reply)
            self.assertEqual(cmds.apply(["connect", "Germany"]) == "done", expected)

    def test_explicit_target_is_not_a_command(self):
        self.assertEqual(vpn.connect_args("Switzerland", True), ["connect", "Switzerland"])
        self.assertEqual(vpn.connect_args("Dedicated IP", True), ["connect", "--group", "Dedicated_IP"])
        self.assertEqual(vpn.connect_args("default", False), ["connect"])
        for value in ("--group", "a; touch /tmp/x", "a\n", [], ""):
            with self.assertRaises(ValueError):
                self.store.set(True, value)

    def test_opt_out_default(self):
        self.store = vpn.Store(self.path, start_enabled=False)
        self.fake.ready = True
        self.reconciler().tick()
        self.assertEqual(self.fake.calls, [])

    def snapshot(self):
        return self.store.view(self.store.get())

    def test_waiting_portal_retry_and_connected_are_distinct(self):
        self.fake.network = "portal"
        self.worker.tick()
        self.assertEqual((self.snapshot()["phase"], self.snapshot()["issue"]), ("waiting", "portal"))
        self.fake.ready = True
        self.fake.succeed = False
        self.fake.issue = "timeout"
        self.worker.tick()
        self.assertEqual((self.snapshot()["phase"], self.snapshot()["issue"]), ("retrying", "timeout"))
        self.assertIn(self.snapshot()["retrySeconds"], (4, 5))
        self.time = 5
        self.fake.succeed = True
        self.worker.tick()
        self.worker.tick()
        self.assertEqual(self.snapshot()["phase"], "connected")

    def test_link_loss_drops_connected_label_before_vendor_does(self):
        self.fake.ready = True
        self.worker.tick()
        self.worker.tick()
        self.assertEqual(self.snapshot()["phase"], "connected")
        self.fake.ready = False
        self.worker.tick()
        self.assertTrue(self.snapshot()["enabled"])
        self.assertEqual(self.snapshot()["phase"], "waiting")
        self.assertEqual(len(self.fake.calls), 1)

    def test_auth_pauses_connect_attempts_and_resumes_same_destination(self):
        self.store.set(True, "Germany")
        self.fake.ready = True
        self.fake.succeed = False
        self.fake.issue = "auth"
        self.fake.auth_state = "auth"
        self.worker.tick()
        self.assertEqual(self.snapshot()["phase"], "sign-in")
        self.time = 62
        self.worker.tick()
        self.assertEqual(len(self.fake.calls), 1)
        self.fake.succeed = True
        self.fake.auth_state = "ready"
        self.worker.tick()
        self.assertEqual(self.fake.calls, [["connect", "Germany"], ["connect", "Germany"]])

    def test_newest_offline_intent_ignores_stale_status(self):
        self.worker.tick()
        self.store.set(False)
        self.store.set(True, "Sweden")
        self.assertEqual(self.snapshot()["phase"], "working")
        self.worker.tick()
        self.assertEqual((self.snapshot()["phase"], self.snapshot()["resolvedTarget"]), ("waiting", "Sweden"))
        self.fake.ready = True
        self.worker.tick()
        self.assertEqual(self.fake.calls, [["connect", "Sweden"]])

    def test_bootstrap_publishes_offline_then_auth_and_does_not_repeat_token(self):
        token_file = self.path / "token"
        token_file.write_text("test-only-token\n")
        self.fake.nordvpn = "fixture"
        self.fake.auth_state = "auth"
        login_calls, observed = [], []
        self.fake.run = lambda args, timeout: login_calls.append(args) or (False, "")
        def advance(_):
            observed.append(self.snapshot()["phase"])
            if len(observed) == 1: self.fake.ready = True
            if len(observed) == 3: self.fake.auth_state = "ready"
        with patch.object(vpn.time, "sleep", side_effect=advance):
            vpn.wait_for_account(self.store, self.fake, token_file)
        self.assertEqual(observed, ["waiting", "sign-in", "sign-in"])
        self.assertEqual(login_calls, [["fixture", "login", "--token", "test-only-token"]])
        self.assertEqual(self.snapshot()["phase"], "starting")
        self.assertNotIn("test-only-token", (self.path / "status.json").read_text())

    def test_stalled_worker_is_not_an_eternal_spinner(self):
        self.store.publish(self.store.get(), "connecting")
        st = vpn.read_json(self.path / "status.json")
        st["at"] -= 50
        vpn.atomic_json(self.path / "status.json", st)
        self.assertEqual(self.snapshot()["phase"], "unavailable")

    def test_idle_heartbeat_and_transition_wakeups(self):
        self.fake.ready = True
        self.worker.tick()
        self.fake.details = "Status: Connected\nCity: Berlin"
        self.assertEqual(self.worker.tick(), vpn.IDLE_SECONDS)
        path = self.path / "status.json"
        first = vpn.read_json(path)
        self.assertEqual(first["details"], self.fake.details)
        self.assertEqual(first["resolvedTarget"], self.snapshot()["resolvedTarget"])
        self.assertTrue(first["enabled"])
        with patch.object(vpn.os, "fsync") as sync:
            self.worker.tick()
            self.assertEqual(vpn.read_json(path), first)
            with patch.object(vpn.time, "monotonic", return_value=first["at"] + vpn.IDLE_SECONDS):
                self.worker.tick()
                self.assertGreater(vpn.read_json(path)["at"], first["at"])
            sync.assert_not_called()
        self.fake.ready = False
        self.worker.tick()
        self.assertEqual(vpn.read_json(path)["details"], "")
        self.assertEqual(self.snapshot()["phase"], "waiting")

    def test_status_shares_display_fields_only(self):
        commands = vpn.Commands("unused", "unused")
        commands.run = lambda *_: (True, "Status: Connected\nCity: Berlin\nDebug: private\n")
        self.assertEqual(commands.status(), "connected")
        self.assertEqual(commands.details, "Status: Connected\nCity: Berlin")
        commands.run = lambda *_: (False, "Status: Connected")
        self.assertEqual(commands.status(), "unavailable")
        self.assertEqual(commands.details, "")

    def test_classifies_known_vendor_messages_only(self):
        self.assertEqual(vpn.failure_kind("You're not logged in"), "auth")
        self.assertEqual(vpn.failure_kind("Your account has expired"), "subscription")
        self.assertEqual(vpn.failure_kind("You don’t have a dedicated IP subscription"), "destination")
        self.assertEqual(vpn.failure_kind("Network timeout"), "connect")



SERVER = {"hostname": "de1.example", "name": "Germany #1", "country": "Germany", "city": "Berlin"}


def update(state, details=True, source="MANUAL", **asked):
    """A status update as NordVPN 6.1.1 sends it."""
    message = {"state": state, "byUser": True, **(SERVER if details else {})}
    if state != "DISCONNECTED":
        message["parameters"] = {"source": source, "group": "UNDEFINED", **asked}
    return message


OFF = [update("DISCONNECTED"), update("DISCONNECTED", False)]


def connecting(**asked):
    return [update("CONNECTING", False, **asked), update("CONNECTING", **asked), update("CONNECTED", **asked)]


class FakeFeed:
    def __init__(self):
        self.updates = [update("DISCONNECTED", False)]

    def read(self):
        updates, self.updates = self.updates, []
        return updates

    def close(self):
        pass


class UserChangeTests(unittest.TestCase):
    """A person using NordVPN's own app or tray icon while the live feed runs."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = vpn.Store(Path(directory.name), start_enabled=True, dedicated=True)
        self.fake = Fake()
        self.fake.ready = True
        self.feed = FakeFeed()
        self.time = 0
        self.worker = vpn.Reconciler(self.store, self.fake, dedicated=True, clock=lambda: self.time)
        self.worker.follow(self.feed)
        # Our own commands show up in the feed exactly like a person's.
        apply = self.fake.apply

        def applied(args, current=None):
            if self.fake.succeed:
                self.feed.updates += connecting(group="DEDICATED_IP") if args[0] == "connect" else OFF
            return apply(args, current)
        self.fake.apply = applied

    def run_for(self, seconds):
        for _ in range(int(seconds * 2)):
            self.worker.tick()
            self.time += 0.5

    def vendor(self, state, *updates):
        self.fake.state = state
        self.feed.updates += updates

    def connect(self):
        self.run_for(2)
        self.assertEqual(self.fake.state, "connected")
        self.fake.calls.clear()

    def test_disconnect_in_the_app_stays_off(self):
        self.connect()
        self.vendor("disconnected", *OFF)
        self.run_for(30)
        self.assertFalse(self.store.get().enabled)
        self.assertEqual(self.fake.calls, [])

    def test_late_update_still_explains_a_disconnect(self):
        self.connect()
        self.vendor("disconnected", OFF[0])
        self.run_for(1)
        self.vendor("disconnected", OFF[1])
        self.run_for(30)
        self.assertFalse(self.store.get().enabled)
        self.assertEqual(self.fake.calls, [])

    def test_lost_connection_keeps_the_wanted_state(self):
        self.connect()
        self.vendor("connecting", update("CONNECTING"))
        self.run_for(5)
        self.vendor("connected", update("CONNECTED"))
        self.run_for(5)
        self.assertEqual(self.fake.calls, [])
        self.vendor("disconnected", update("DISCONNECTED"))
        self.run_for(5)
        self.assertTrue(self.store.get().enabled)
        self.assertEqual(len(self.fake.calls), 1)

    def test_ended_login_keeps_the_wanted_state(self):
        self.connect()
        self.fake.succeed = False
        self.fake.auth_state = "auth"
        self.vendor("disconnected", *OFF)
        self.run_for(5)
        self.assertTrue(self.store.get().enabled)

    def test_nordvpn_shutting_down_keeps_the_wanted_state(self):
        self.connect()
        self.fake.state = "unavailable"
        self.feed.read = lambda: None
        self.run_for(5)
        self.assertTrue(self.store.get().enabled)
        self.assertIsNone(self.worker.feed)

    def test_connect_in_the_app_turns_it_on_with_that_place(self):
        self.store.set(False)
        self.run_for(1)
        self.vendor("connecting", *connecting(country="United States")[:2])
        self.run_for(10)
        self.vendor("connected", update("CONNECTED", country="United States", city="New York"))
        self.run_for(30)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.store.get().target, "United_States/New_York")
        self.assertTrue(self.store.get().enabled)

    def test_switching_place_in_the_app_is_remembered(self):
        self.connect()
        self.vendor("connected", *connecting(country="France"))
        self.run_for(10)
        self.assertEqual(self.store.get().target, "France")
        self.assertEqual(self.fake.calls, [])

    def test_automatic_connect_is_not_a_users_choice(self):
        self.store.set(False)
        self.run_for(1)
        self.vendor("connected", *connecting(source="AUTO"))
        self.run_for(5)
        self.assertFalse(self.store.get().enabled)
        self.assertEqual(self.fake.calls, [["disconnect"]])

    def test_failed_connect_changes_nothing(self):
        self.connect()
        self.vendor("disconnected", *connecting(country="France")[:2], *OFF)
        self.run_for(5)
        self.assertTrue(self.store.get().enabled)
        self.assertEqual(self.store.get().target, "default")

    def test_newer_phenix_request_wins(self):
        self.connect()
        self.vendor("disconnected", *OFF)
        self.store.set(True, "France")
        self.run_for(5)
        self.assertEqual(self.store.get().target, "France")
        self.assertTrue(self.store.get().enabled)

    def test_requested_places(self):
        for asked, target in [
            ({}, "fastest"), ({"group": "DEDICATED_IP", "country": "Germany"}, "Dedicated_IP"),
            ({"group": "DOUBLE_VPN"}, "Double_VPN"), ({"serverName": "de12"}, "de12"),
            ({"group": "DEDICATED_SERVER"}, None),
        ]:
            self.assertEqual(vpn.place_target(vpn.requested_place(update("CONNECTED", **asked))), target)

    def test_feed_reads_messages_split_anywhere(self):
        text = "".join(json.dumps(m, indent=2) + "\n" for m in (
            {"connectionStatus": update("CONNECTED")}, {"updateEvent": "RECENTS_LIST_UPDATE"},
            {"connectionStatus": OFF[1]}))
        script = "import sys,time\nfor part in sys.argv[1:]: print(end=part, flush=True); time.sleep(0.2)"
        feed = vpn.Feed(subprocess.Popen([sys.executable, "-c", script, text[:30], text[30:]],
                                         stdout=subprocess.PIPE))
        self.addCleanup(feed.close)
        seen = []
        while (updates := feed.read()) is not None:
            seen += updates
            time.sleep(0.02)
        self.assertEqual([item["state"] for item in seen], ["CONNECTED", "DISCONNECTED"])


class VendorCommandTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = vpn.Store(Path(self.directory.name), True, True)

    def run_command(self, *words):
        with patch.object(vpn, "settle", return_value=(0, "")):
            return vpn.vendor_command(self.store, "/vendor/nordvpn", list(words))

    def test_connect_and_disconnect_change_the_intent(self):
        for words, enabled, target in [
            (["d"], False, "default"),
            (["connect", "Germany", "Berlin"], True, "Germany/Berlin"),
            (["disconnect"], False, "Germany/Berlin"),
            (["c"], True, "Germany/Berlin"),
            (["c", "united", "states", "new", "york"], True, "united states new york"),
            (["c", "--group", "Dedicated_IP"], True, "Dedicated_IP"),
            (["c", "-g", "Double_VPN"], True, "Double_VPN"),
        ]:
            self.run_command(*words)
            intent = self.store.get()
            self.assertEqual((intent.enabled, intent.target), (enabled, target), words)

    def test_completion_help_and_other_commands_reach_nordvpn_unchanged(self):
        for words in (["connect", "--generate-bash-completion"], ["d", "--help"], ["pause", "5m"], ["status"], []):
            with patch.object(vpn.os, "execv", side_effect=SystemExit) as execv:
                with self.assertRaises(SystemExit):
                    self.run_command(*words)
            execv.assert_called_once_with("/vendor/nordvpn", ["nordvpn", *words])
        self.assertEqual(self.store.get().revision, "initial")

    def test_rejected_commands_leave_the_intent_alone(self):
        self.assertEqual(self.run_command("d", "now")[0], 2)
        with patch.object(vpn.os, "geteuid", return_value=os.geteuid() + 1):
            self.assertEqual(self.run_command("d")[0], 1)
        for words in (["c", "--unknown"], ["c", "-g", "Double_VPN", "Germany"]):
            with patch.object(sys, "stderr"), self.assertRaises(SystemExit):
                self.run_command(*words)
        self.assertEqual(self.store.get().revision, "initial")

    def test_reports_how_the_request_settled(self):
        intent = self.store.set(True, "Germany")
        for phase, issue, status in [("connected", "", 0), ("sign-in", "", 1),
                                     ("waiting", "offline", 1), ("retrying", "connect", 1)]:
            self.store.publish(intent, phase, issue=issue)
            self.assertEqual(vpn.settle(self.store, intent)[0], status, phase)
        self.store.publish(intent, "connecting")
        self.assertIsNone(vpn.outcome(self.store.view(intent), 1))
        self.assertEqual(vpn.outcome(self.store.view(intent), vpn.SETTLE_SECONDS)[0], 1)
        off = self.store.set(False)
        self.assertEqual(vpn.settle(self.store, intent)[0], 1)
        self.store.publish(off, "off")
        self.assertEqual(vpn.settle(self.store, off)[0], 0)


class ProcessTests(unittest.TestCase):
    def test_new_intent_interrupts_a_stalled_connect_cli(self):
        with tempfile.TemporaryDirectory() as path:
            script = Path(path) / "fake"
            script.write_text("#!/bin/sh\nexec sleep 20\n")
            script.chmod(0o700)
            commands = vpn.Commands(str(script), "unused")
            start = time.monotonic()
            self.assertEqual(commands.apply(["connect", "Germany"], lambda: False), "canceled")
            self.assertLess(time.monotonic() - start, 2)

    def test_live_monitor_wakes_before_periodic_probe_after_offline_boot(self):
        self.run_service()

    def test_live_feed_turns_a_click_into_the_wanted_state(self):
        self.run_service(click=True)

    def run_service(self, click=False):
        with tempfile.TemporaryDirectory() as path:
            base = Path(path)
            state = base / "state"
            state.mkdir()
            fake = base / "fixture"
            fake.write_text("#!" + sys.executable + """
import json, os, pathlib, sys, time
root = pathlib.Path(os.environ["VPN_FIXTURE"])
args = sys.argv[1:]
if args == ["monitor"]:
    (root / "monitor-ready").touch()
    while not (root / "online").exists():
        time.sleep(0.02)
    print("NetworkManager is now in the 'connected' state", flush=True)
    time.sleep(30)
elif args[-2:] == ["general", "status"]:
    print("connected:full" if (root / "online").exists() else "disconnected:none")
    (root / "network-checked").touch()
elif args == ["feed"]:
    def show(state, **details):
        print(json.dumps({"connectionStatus": {"state": state, **details}}, indent=2), flush=True)
    show("DISCONNECTED")
    while not (root / "connected").exists():
        time.sleep(0.02)
    show("CONNECTING")
    show("CONNECTED", hostname="de1.example", parameters={"source": "MANUAL", "country": "Germany"})
    while not (root / "clicked").exists():
        time.sleep(0.02)
    (root / "connected").unlink()
    show("DISCONNECTED", hostname="de1.example")
    time.sleep(0.4)
    show("DISCONNECTED")
    time.sleep(30)
elif args == ["status"]:
    print("Status: Connected" if (root / "connected").exists() else "Status: Disconnected")
elif args[:1] == ["connect"]:
    (root / "args").write_text(" ".join(args))
    (root / "connected").touch()
    print("You are connected to Germany (fixture)!")
elif args == ["disconnect"]:
    (root / "connected").unlink(missing_ok=True)
else:
    raise SystemExit(2)
""")
            fake.chmod(0o700)
            base_args = [sys.executable, str(SOURCE), "--state-dir", str(state), "--nordvpn", str(fake),
                         "--nmcli", str(fake), "--dedicated", "--start-enabled"]
            env = dict(os.environ, VPN_FIXTURE=str(base))
            feed = [f"--feed={fake}", "--feed=feed"] if click else []
            service = subprocess.Popen([*base_args, *feed, "run"], env=env, stdout=subprocess.DEVNULL,
                                       start_new_session=True)
            def wait_for(filename, timeout):
                deadline = time.monotonic() + timeout
                while (base / filename).exists() is False and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue((base / filename).exists(), filename)
            try:
                wait_for("network-checked", 3)
                wait_for("monitor-ready", 3)
                self.assertFalse((base / "args").exists())
                subprocess.run([*base_args, "connect", "Germany"], stdout=subprocess.DEVNULL,
                               env=env, check=True, timeout=1)
                (base / "online").touch()
                wait_for("connected", 3)
                self.assertEqual((base / "args").read_text(), "connect Germany")
                if click:
                    time.sleep(1.5)
                    (base / "args").unlink()
                    (base / "clicked").touch()
                    deadline = time.monotonic() + 6
                    while time.monotonic() < deadline:
                        if not json.loads((state / "intent.json").read_text())["enabled"]:
                            break
                        time.sleep(0.02)
                    self.assertFalse(json.loads((state / "intent.json").read_text())["enabled"])
                    self.assertFalse((base / "args").exists())
                    return
                subprocess.run([*base_args, "disconnect"], stdout=subprocess.DEVNULL,
                               env=env, check=True, timeout=1)
                # The intent write alone must wake the worker before a 5s poll.
                deadline = time.monotonic() + 3
                while (base / "connected").exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertFalse((base / "connected").exists())
                self.assertFalse(json.loads((state / "intent.json").read_text())["enabled"])
                for words, connected in (["c", "Germany"], True), (["d"], False):
                    subprocess.run([*base_args, "nordvpn", *words], stdout=subprocess.DEVNULL,
                                   env=env, check=True, timeout=5)
                    self.assertEqual((base / "connected").exists(), connected)
            finally:
                os.killpg(service.pid, 15)
                service.wait(timeout=3)


if __name__ == "__main__":
    unittest.main()
