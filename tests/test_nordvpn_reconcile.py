"""Replays NetworkManager / NordVPN state without changing the host network."""
import importlib.util
import json
import os
import random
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
        self.checks = 0
        self.on_check = None
        self.works = False
        self.joined = frozenset({"home"})

    def status(self):
        return self.state

    def network_state(self):
        return "online" if self.ready else self.network

    def networks(self):
        return self.joined

    def check_network(self, current=None, timeout=30):
        self.checks += 1
        if self.on_check:
            self.on_check()
        return self.network_state()

    def vpn_works(self, current=None):
        self.checks += 1
        if self.on_check:
            self.on_check()
        return self.works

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
        for moment in (0, 1, 9):
            self.time = moment
            self.assertEqual(self.worker.tick(), 10 - moment)
        self.assertEqual(len(self.fake.calls), 1)
        self.time = 10
        self.worker.tick()
        self.assertEqual(len(self.fake.calls), 2)
        self.fake.ready = False
        self.worker.tick()
        self.fake.ready = True
        self.worker.tick()
        self.assertEqual(len(self.fake.calls), 3)
        pauses = []
        for _ in range(7):
            pauses.append(self.worker.tick())
            self.time += pauses[-1]
            self.worker.tick()
        self.assertEqual(pauses, [10, 20, 40, 80, 160, 320, 320])

    def test_pause_starts_when_the_attempt_ends(self):
        self.fake.ready = True
        self.fake.succeed = False
        def slow():
            self.time += 90
        self.fake.after = slow
        self.assertEqual(self.worker.tick(), 10)
        self.time += 9
        self.worker.tick()
        self.assertEqual(len(self.fake.calls), 1)

    def test_drop_reconnects_at_once_unless_it_keeps_breaking(self):
        self.fake.ready = True
        self.worker.tick()
        self.worker.tick()
        self.time = 5
        self.fake.state = "disconnected"
        self.assertEqual(self.worker.tick(), 5)
        self.time = 10
        self.worker.tick()
        self.worker.tick()
        self.time = 25
        self.fake.state = "disconnected"
        self.worker.tick()
        self.assertEqual(len(self.fake.calls), 3)

    def test_vpn_blocking_the_internet_check_is_no_problem(self):
        self.fake.ready = True
        self.worker.tick()
        self.fake.ready = False
        self.fake.network = "limited"
        self.worker.tick()
        self.assertEqual(self.snapshot()["phase"], "connected")
        self.store.set(True, "France")
        self.worker.tick()
        self.assertEqual(self.fake.calls[-1], ["connect", "France"])
        self.assertEqual(self.fake.checks, 0)
        # After a drop the last result is old, so ask once.
        self.time = 60
        self.worker.tick()
        self.fake.state = "disconnected"
        self.fake.check_network = lambda current=None: "online"
        self.worker.tick()
        self.assertEqual(len(self.fake.calls), 3)

    def join(self, network, joined="hotel"):
        """Connect at home, then go to another network. NordVPN has not noticed yet."""
        self.fake.ready = True
        self.worker.tick()
        self.worker.tick()
        self.assertEqual(self.fake.state, "connected")
        self.fake.calls.clear()
        self.fake.ready, self.fake.network = False, network
        self.fake.joined = frozenset({joined})

    def restore_on(self, network, joined="hotel"):
        """The same, but NordVPN reconnects at once."""
        self.join(network, joined)
        self.fake.state = "connecting"

    def test_dead_tunnel_after_a_network_change_is_replaced(self):
        self.join("limited")
        self.assertEqual(self.worker.tick(), vpn.PROBE_PAUSE)
        self.assertEqual(json.loads((self.path / "status.json").read_text())["phase"], "connecting")
        self.assertEqual(self.fake.calls, [])
        self.time += vpn.MOVED_SECONDS
        self.worker.tick()
        self.assertEqual(self.fake.calls, [["disconnect"]])
        self.assertTrue(self.store.get().enabled)
        self.fake.ready = True
        self.worker.tick()
        self.assertEqual(self.fake.calls[1:], [["connect", "--group", "Dedicated_IP"]])

    def test_silent_nordvpn_does_not_end_the_check(self):
        self.join("limited")
        self.worker.tick()
        self.fake.state = "unavailable"
        self.time += 3
        self.worker.tick()
        self.fake.state = "connected"
        self.time += vpn.MOVED_SECONDS
        self.worker.tick()
        self.assertEqual(self.fake.calls, [["disconnect"]])

    def test_tunnel_that_survives_a_network_change_stays(self):
        self.join("limited")
        self.worker.tick()
        self.time += 5
        self.fake.on_check = lambda: setattr(self.fake, "works", True)
        for _ in range(3):
            self.worker.tick()
            self.time += 60
        self.assertEqual(self.fake.calls, [])
        # Once it has proven itself, no further checks are needed.
        self.assertEqual(self.fake.checks, 2)

    def test_connected_vpn_behind_a_login_page_is_held_at_once(self):
        self.join("portal")
        self.worker.tick()
        self.assertEqual(self.fake.calls, [["disconnect"]])

    def test_old_result_does_not_hide_that_the_network_is_gone(self):
        self.join("limited")
        self.fake.ready, self.fake.joined = True, frozenset()
        self.worker.tick()
        status = json.loads((self.path / "status.json").read_text())
        self.assertEqual((status["phase"], status["issue"]), ("waiting", "offline"))
        self.assertEqual(self.fake.calls, [])

    def test_turned_off_while_the_tunnel_is_checked(self):
        self.join("limited")
        self.time += 100
        self.fake.on_check = lambda: self.store.set(False)
        self.assertEqual(self.worker.tick(), 0)
        self.worker.tick()
        self.assertEqual(self.fake.calls, [["disconnect"]])
        self.assertFalse(self.store.get().enabled)

    def test_leaving_the_new_network_sends_nothing(self):
        self.join("limited")
        self.worker.tick()
        self.fake.network, self.fake.joined = "offline", frozenset()
        self.time += 100
        self.worker.tick()
        self.assertEqual(self.fake.calls, [])

    def test_login_page_appears_when_nordvpn_cannot_reconnect_on_a_new_network(self):
        self.restore_on("limited")
        self.assertEqual(self.worker.tick(), vpn.MOVED_SECONDS)
        self.time += vpn.MOVED_SECONDS - 1
        self.worker.tick()
        self.assertEqual(self.fake.calls, [])
        self.time += 1
        self.worker.tick()
        self.assertEqual(self.fake.calls, [["disconnect"]])
        self.assertTrue(self.store.get().enabled)
        # Without NordVPN's firewall, the check can see the login page.
        self.fake.network = "portal"
        self.worker.tick()
        self.assertEqual(self.fake.checks, 1)
        self.assertEqual(json.loads((self.path / "status.json").read_text())["issue"], "portal")
        self.fake.ready = True
        self.worker.tick()
        self.assertEqual(self.fake.calls[1:], [["connect", "--group", "Dedicated_IP"]])

    def test_login_page_holds_the_vpn_at_once_until_the_login(self):
        self.restore_on("portal")
        self.worker.tick()
        self.assertEqual(self.fake.calls, [["disconnect"]])
        for _ in range(5):
            self.worker.tick()
            self.time += 100
        self.assertEqual(len(self.fake.calls), 1)
        self.assertTrue(self.store.get().enabled)
        self.fake.ready = True
        self.worker.tick()
        self.assertEqual(self.fake.calls[1:], [["connect", "--group", "Dedicated_IP"]])

    def test_turned_off_during_the_hold_stays_off_after_the_login(self):
        self.restore_on("portal")
        self.worker.tick()
        self.store.set(False)
        self.fake.ready = True
        self.worker.tick()
        self.assertEqual(self.fake.calls, [["disconnect"]])

    def test_new_network_is_cleared_only_once(self):
        self.restore_on("limited")
        self.worker.tick()
        self.time += vpn.MOVED_SECONDS
        self.worker.tick()
        self.fake.state = "connecting"
        self.time += 100
        self.worker.tick()
        self.time += 100
        self.worker.tick()
        self.assertEqual(self.fake.calls, [["disconnect"]])

    def test_failed_disconnect_on_a_new_network_is_tried_again(self):
        self.restore_on("limited")
        self.worker.tick()
        self.fake.succeed = False
        self.time += vpn.MOVED_SECONDS
        self.assertEqual(self.worker.tick(), vpn.MOVED_SECONDS)
        self.worker.tick()
        self.time += vpn.MOVED_SECONDS
        self.worker.tick()
        self.assertEqual(self.fake.calls, [["disconnect"]] * 2)

    def test_nordvpn_may_reconnect_on_the_same_network(self):
        self.restore_on("limited", joined="home")
        for _ in range(5):
            self.worker.tick()
            self.time += 60
        self.assertEqual(self.fake.calls, [])

    def test_quick_reconnect_on_a_new_network_is_left_alone(self):
        self.restore_on("limited")
        self.worker.tick()
        self.time += 5
        self.fake.state = "connected"
        self.worker.tick()
        # The new network is now the known one.
        self.fake.state = "connecting"
        self.worker.tick()
        self.time += 60
        self.worker.tick()
        self.assertEqual(self.fake.calls, [])

    def test_wanted_changes_without_internet_send_nothing(self):
        self.worker.tick()
        self.store.set(False)
        self.worker.tick()
        self.store.set(True, "Germany")
        self.worker.tick()
        self.assertEqual(self.fake.calls, [])

    def test_joined_networks_leave_out_tunnels(self):
        commands = vpn.Commands("nordvpn", "nmcli")
        output = ("/ActiveConnection/7:802-11-wireless:activated\n/ActiveConnection/8:wireguard:activated\n"
                  "/ActiveConnection/9:tun:activated\n/ActiveConnection/10:802-3-ethernet:activating\n")
        with patch.object(commands, "run", return_value=(True, output)):
            self.assertEqual(commands.networks(), frozenset({"/ActiveConnection/7"}))
        with patch.object(commands, "run", return_value=(False, "")):
            self.assertIsNone(commands.networks())
        with patch.object(commands, "run", return_value=(True, "")):
            self.assertEqual(commands.networks(), frozenset())

    def test_joined_network_without_any_answer_is_not_offline(self):
        commands = vpn.Commands("nordvpn", "nmcli")
        with patch.object(commands, "run", return_value=(True, "connected (local only):none")):
            with patch.object(commands, "networks", return_value=frozenset({"home"})):
                self.assertEqual(commands.network_state(), "limited")
            with patch.object(commands, "networks", return_value=frozenset()):
                self.assertEqual(commands.network_state(), "offline")

    def test_few_checks_on_a_network_without_internet(self):
        self.fake.network = "limited"
        pauses = []
        for _ in range(4):
            pauses.append(self.worker.tick())
            self.assertEqual(self.worker.tick(), pauses[-1])
            self.time += pauses[-1]
        self.assertEqual(pauses, [10, 20, 40, 80])
        self.assertEqual(self.fake.checks, 4)
        self.store.set(False)
        self.assertEqual(self.worker.tick(), vpn.SAFETY_SECONDS)
        self.assertEqual(self.fake.checks, 4)

    def test_silent_nordvpn_is_starting_then_a_problem(self):
        self.fake.ready = True
        self.fake.state = "unavailable"
        self.assertEqual(self.worker.tick(), 15)
        self.assertEqual(self.snapshot()["phase"], "starting")
        self.time = 15
        self.assertEqual(self.worker.tick(), 10)
        self.assertEqual(self.snapshot()["phase"], "unavailable")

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
        self.assertIn(self.snapshot()["retrySeconds"], (9, 10))
        self.time = 10
        self.fake.succeed = True
        self.worker.tick()
        self.worker.tick()
        self.assertEqual(self.snapshot()["phase"], "connected")

    def test_link_loss_drops_connected_label_before_vendor_does(self):
        self.fake.ready = True
        self.worker.tick()
        self.worker.tick()
        self.assertEqual(self.snapshot()["phase"], "connected")
        self.fake.ready, self.fake.joined = False, frozenset()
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
        class FakeEvents:
            feed = None

            def wait(_, *args):
                observed.append(self.snapshot()["phase"])
                if len(observed) == 1: self.fake.ready = True
                if len(observed) == 3: self.fake.auth_state = "ready"
        vpn.wait_for_account(self.store, self.fake, token_file, FakeEvents())
        self.assertEqual(observed, ["waiting", "sign-in", "sign-in"])
        self.assertEqual(login_calls, [["fixture", "login", "--token", "test-only-token"]])
        self.assertEqual(self.snapshot()["phase"], "starting")
        self.assertNotIn("test-only-token", (self.path / "status.json").read_text())

    def test_status_is_written_only_when_it_changes(self):
        self.fake.ready = True
        self.worker.tick()
        self.fake.details = "Status: Connected\nCity: Berlin"
        self.assertEqual(self.worker.tick(), vpn.SAFETY_SECONDS)
        path = self.path / "status.json"
        first = vpn.read_json(path)
        self.assertEqual(first["details"], self.fake.details)
        self.assertEqual(first["resolvedTarget"], self.snapshot()["resolvedTarget"])
        self.assertTrue(first["enabled"] and first["untilChange"])
        self.worker.tick()
        self.assertEqual(vpn.read_json(path), first)
        self.fake.ready, self.fake.joined = False, frozenset()
        with patch.object(vpn.os, "fsync") as sync:
            self.worker.tick()
            sync.assert_not_called()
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


# More runs find rarer orders of events, for example with SEEDS=5000.
SEEDS = int(os.environ.get("SEEDS", 200))


class Laptop(Fake):
    """Wi-Fi that comes and goes, and programs that are slow or wrong about it.

    NordVPN never notices a dead tunnel, which is the worst case.
    """

    def __init__(self, dice):
        super().__init__()
        self.dice = dice
        self.rough = True
        self.wifi = 1
        self.path = 1
        self.tunnel = 0
        self.known = "online"

    def fails(self, chance):
        return self.rough and self.dice.random() < chance

    def status(self):
        return "unavailable" if self.fails(0.3) else self.state

    def networks(self):
        return None if self.fails(0.2) else frozenset({self.path}) if self.wifi else frozenset()

    def network_state(self):
        # Often the result from before.
        if not self.fails(0.5) and not (self.state == "connected" and self.dice.random() < 0.5):
            self.known = "online" if self.wifi and self.state != "connected" else "limited" if self.wifi else "offline"
        return self.known

    def check_network(self, current=None, timeout=30):
        if self.wifi and self.state != "connected" and not self.fails(0.3):
            self.known = "online"
            return "online"
        return "limited"

    def tunnel_works(self):
        return bool(self.wifi and self.state == "connected" and self.tunnel == self.path)

    def vpn_works(self, current=None):
        return self.tunnel_works() and not self.fails(0.3)

    def apply(self, args, current=None):
        if args[0] == "connect" and (not self.wifi or self.fails(0.3)):
            return "connect"
        if args[0] == "disconnect" and self.fails(0.2):
            return "timeout"
        self.state = "connected" if args[0] == "connect" else "disconnected"
        self.tunnel = self.path
        self.calls.append(args)
        return "done"

    def shake(self):
        """Change something at random."""
        if self.dice.random() < 0.5:
            self.wifi = not self.wifi
            if self.wifi and self.dice.random() < 0.8:
                self.path += 1
        elif self.dice.random() < 0.2:
            self.state = "disconnected"


class RoughNetworkTests(unittest.TestCase):
    def test_vpn_works_in_the_end_whatever_happened(self):
        for seed in range(SEEDS):
            with self.subTest(seed=seed), tempfile.TemporaryDirectory() as path, patch("builtins.print"):
                now = [0]
                dice = random.Random(seed)
                laptop = Laptop(dice)
                worker = vpn.Reconciler(vpn.Store(Path(path), start_enabled=True, dedicated=True),
                                        laptop, dedicated=True, clock=lambda: now[0])
                for _ in range(40):
                    laptop.shake()
                    # Every change is an event. Until the next one, the service sets the pace.
                    end = now[0] + dice.choice([0, 1, 5, 20, 60])
                    while now[0] <= end:
                        now[0] += max(worker.tick(), 0.1)
                    now[0] = max(end, min(now[0], end + 1))
                laptop.rough = False
                laptop.wifi = True
                end = now[0] + 2 * vpn.SAFETY_SECONDS + vpn.RETRY_MAX
                while now[0] < end:
                    now[0] += max(worker.tick(), 0.1)
                self.assertTrue(laptop.tunnel_works())
                calls = len(laptop.calls)
                worker.tick()
                self.assertEqual(len(laptop.calls), calls, "touches a VPN that works")


class FakeFeed:
    def __init__(self):
        self.updates = [update("DISCONNECTED", False)]
        self.account_changed = False

    def read(self):
        updates, self.updates = self.updates, []
        return updates

    def close(self):
        pass


class UserChangeTests(unittest.TestCase):
    """A person using NordVPN's command, app or tray icon while the live feed runs."""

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

    def test_replacing_a_dead_tunnel_is_not_a_users_disconnect(self):
        self.connect()
        self.fake.ready, self.fake.network = False, "limited"
        self.fake.joined = frozenset({"hotel"})
        self.run_for(20)
        self.assertEqual(self.fake.calls, [["disconnect"]])
        self.assertTrue(self.store.get().enabled)

    def test_own_cancelled_connect_is_forgotten_at_once(self):
        def cancelled(args, current=None):
            self.fake.calls.append(args)
            if args[0] == "connect":
                self.store.set(False)
                self.vendor("connecting", update("CONNECTING", False))
                return "canceled"
            # NordVPN does not always report the end of a cancelled connect.
            self.vendor("disconnected")
            return "done"
        self.fake.apply = cancelled
        self.run_for(2)
        self.assertEqual([call[0] for call in self.fake.calls], ["connect", "disconnect"])
        status = json.loads((self.store.path / "status.json").read_text())
        self.assertEqual(status["phase"], "off")

    def test_holding_for_a_login_is_not_a_users_disconnect(self):
        self.connect()
        self.fake.ready, self.fake.network = False, "portal"
        self.vendor("connecting", update("CONNECTING", False))
        self.run_for(20)
        self.assertEqual(self.fake.calls, [["disconnect"]])
        self.assertTrue(self.store.get().enabled)

    def test_disconnect_in_nordvpn_stays_off(self):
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

    def test_connect_in_nordvpn_turns_it_on_with_that_place(self):
        self.store.set(False)
        self.run_for(1)
        self.vendor("connecting", *connecting(country="United States")[:2])
        self.run_for(10)
        self.vendor("connected", update("CONNECTED", country="United States", city="New York"))
        self.run_for(30)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.store.get().target, "United_States/New_York")
        self.assertTrue(self.store.get().enabled)

    def test_switching_place_in_nordvpn_is_remembered(self):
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

    def test_login_ends_the_pause(self):
        self.fake.succeed = False
        self.worker.tick()
        self.time = 1
        self.worker.tick()
        self.assertEqual(len(self.fake.calls), 1)
        self.feed.account_changed = True
        self.worker.tick()
        self.assertEqual(len(self.fake.calls), 2)

    def test_only_real_account_changes_count(self):
        def changed(*messages):
            script = "import sys; print(sys.argv[1])"
            feed = vpn.Feed(subprocess.Popen(
                [sys.executable, "-c", script, "".join(map(json.dumps, messages))], stdout=subprocess.PIPE))
            self.addCleanup(feed.close)
            while feed.read() is not None:
                time.sleep(0.02)
            return feed.account_changed
        old, new = ({"accountModification": {"subscriptionExpiresAt": day}} for day in ("2026", "2027"))
        self.assertTrue(changed({"loginEvent": {}}))
        self.assertFalse(changed({"loginEvent": {"type": "LOGOUT"}}))
        self.assertFalse(changed(old, old))
        self.assertTrue(changed(old, new))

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

    def test_new_intent_interrupts_a_slow_network_check(self):
        with tempfile.TemporaryDirectory() as path:
            nmcli = Path(path) / "nmcli"
            nmcli.write_text('#!/bin/sh\n[ "$1" = networking ] && exec sleep 20\necho connected:limited\n')
            nmcli.chmod(0o700)
            start = time.monotonic()
            self.assertEqual(vpn.Commands("unused", str(nmcli)).check_network(lambda: False), "limited")
            self.assertLess(time.monotonic() - start, 2)

    def laptop(self, path):
        """The real commands against what the EliteBook showed after a Wi-Fi cut.

        Both programs keep saying that everything works, and nothing gets an
        answer through a dead tunnel. NetworkManager's check hangs with `hangs`.
        """
        script = Path(path) / "fixture"
        script.write_text(f"""#!/bin/sh
cd {path}
case "$*" in
    *"general status") echo connected:full ;;
    *"connection show --active") echo "/ActiveConnection/$(cat network):802-11-wireless:activated" ;;
    *"connectivity check") [ -e hangs ] && exec sleep 20; exit 0 ;;
    *http://test.example) echo >> checks; [ -e dead ] && exec sleep 20; echo "NetworkManager is online" ;;
    status) [ -e connected ] && echo "Status: Connected" || echo "Status: Disconnected" ;;
    connect*) echo connect >> calls; touch connected; rm -f dead; echo "You are connected to Germany!" ;;
    disconnect) echo disconnect >> calls; rm -f connected ;;
esac
""")
        script.chmod(0o700)
        (Path(path) / "network").write_text("1")
        store = vpn.Store(Path(path) / "state", start_enabled=True, dedicated=True)
        return vpn.Reconciler(store, vpn.Commands(
            str(script), str(script), curl=str(script), probe="http://test.example"), dedicated=True)

    def test_hanging_check_through_a_dead_tunnel(self):
        with (tempfile.TemporaryDirectory() as path, patch.object(vpn, "MOVED_SECONDS", 2),
              patch.object(vpn, "RETRY_MIN", 0.5), patch.object(vpn, "PROBE_SECONDS", 0.2)):
            base = Path(path)
            (base / "state").mkdir()
            worker = self.laptop(path)
            worker.tick()
            worker.tick()
            self.assertEqual((base / "calls").read_text().split(), ["connect"])
            (base / "network").write_text("2")
            (base / "dead").touch()
            (base / "hangs").touch()
            self.assertGreater(worker.tick(), 0)
            self.assertEqual((base / "calls").read_text().split(), ["connect"])
            time.sleep(1)
            worker.tick()
            self.assertEqual((base / "calls").read_text().split(), ["connect", "disconnect"])
            # The old "full" must not count for the bare network either.
            commands_check = worker.commands.check_network
            worker.commands.check_network = lambda current: commands_check(current, 0.5)
            worker.tick()
            self.assertEqual((base / "calls").read_text().split(), ["connect", "disconnect"])
            (base / "hangs").unlink()
            time.sleep(0.6)
            worker.tick()
            worker.tick()
            self.assertEqual((base / "calls").read_text().split(), ["connect", "disconnect", "connect"])
            checks = (base / "checks").stat().st_size
            self.assertEqual(checks, 2)
            worker.tick()
            self.assertEqual((base / "checks").stat().st_size, checks, "checks although the VPN is new")

    def test_working_tunnel_passes_the_check(self):
        with tempfile.TemporaryDirectory() as path:
            base = Path(path)
            (base / "state").mkdir()
            worker = self.laptop(path)
            worker.tick()
            worker.tick()
            (base / "network").write_text("2")
            worker.tick()
            worker.tick()
            self.assertEqual((base / "calls").read_text().split(), ["connect"])
            self.assertEqual((base / "checks").read_text(), "\n")

    def test_login_page_is_no_proof_that_the_vpn_works(self):
        with tempfile.TemporaryDirectory() as path:
            curl = Path(path) / "curl"
            curl.write_text("#!/bin/sh\necho '<html>Please log in</html>'\n")
            curl.chmod(0o700)
            self.assertFalse(vpn.Commands("unused", "unused", curl=str(curl), probe="http://x").vpn_works())

    def test_hung_connect_is_cancelled(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(vpn, "HANG_SECONDS", 0.5):
            marker = Path(directory) / "cancelled"
            nordvpn = Path(directory) / "nordvpn"
            nordvpn.write_text(f"#!/bin/sh\ntrap 'touch {marker}; exit 1' INT\nwhile :; do sleep 0.1; done\n")
            nordvpn.chmod(0o755)
            self.assertEqual(vpn.Commands(str(nordvpn), "nmcli").apply(["connect"], lambda: True), "timeout")
            self.assertTrue(marker.exists())

    def test_live_monitor_connects_after_offline_boot_and_then_rests(self):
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
    with (root / "status-calls").open("a") as calls:
        calls.write(".")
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
            feed = [f"--feed={fake}", "--feed=feed"]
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
                time.sleep(1.5)
                asked = (base / "status-calls").stat().st_size
                time.sleep(1.5)
                self.assertEqual((base / "status-calls").stat().st_size, asked, "polls while nothing happens")
                subprocess.run([*base_args, "disconnect"], stdout=subprocess.DEVNULL,
                               env=env, check=True, timeout=1)
                # The intent write alone must wake the worker.
                deadline = time.monotonic() + 3
                while (base / "connected").exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertFalse((base / "connected").exists())
                self.assertFalse(json.loads((state / "intent.json").read_text())["enabled"])
            finally:
                os.killpg(service.pid, 15)
                service.wait(timeout=3)


if __name__ == "__main__":
    unittest.main()
