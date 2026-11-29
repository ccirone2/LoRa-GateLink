"""The whole bench: house board, gate board, GateSim opener and the controller, plus the shared timeline.

Holds the test profile (shorter timings so scenarios run in seconds, applied unsaved and restored at the end),
the per-test baseline, the domain waits the scenarios use, and the invariant checks run after every test.
"""
import time
from collections import defaultdict

from gatelink_client.board import BoardError

from .controller import ControllerError, CtrlPower
from .gatesim import GateSimError

SIM_TRAVEL_S = 8
SIM_DEBOUNCE_MS = 20  # GateSim SENSE_DEBOUNCE_MS
# A status poll inside a wait: replies take ~0.1 s, so a lost one (a USB stall cut the line) mustn't use up the wait.
WAIT_STATUS_S = 1.5
PULSE_TOL_MS = 60  # measured pulse vs requested: relay operate/release and loop timing on both ends
INTERLOCK_MS = 100  # role_gate.cpp: no pulse within this of the other relay releasing
INTERLOCK_TOL_MS = 40  # the two events' serial delays (each press's own delay cancels) and the contacts' make/break
# A commanded pulse's log entry follows its cmd_rx's within this, by the board's clock (`bt`): sending the cmd_rx line
# can wait out a USB stall (console_io.cpp, 70 ms) and the UART's buffer.
PAIR_MS = 250
# Same order of timings as the defaults (heartbeat < link timeout, travel timeout < mismatch timeout), shorter.
# The rest are the firmware defaults (config.cpp), pinned because scenarios rely on them: the limit-chatter test
# needs debounce_ms > the GateSim's 30 ms flicker steps, and the waits assume the default windows.
PROFILE_COMMON = {"heartbeat_s": 5, "link_timeout_s": 15, "travel_timeout_s": 15, "cmd_ttl_s": 10,
                  "retries": 8, "debounce_ms": 50}
# The controller power senses are off: most scenarios fake IN2 (gatelink/controller.py, CtrlPower), and the board's
# supply sense (ctrl_power_pmic) can't be faked; ctrl_confirm_ms is the IN2-only value those fakes rely on. The power
# tests turn the real senses on with REAL_CTRL_POWER.
PROFILE_HOUSE = {"mismatch_timeout_s": 20, "ctrl_power_sense": 0, "ctrl_power_pmic": 0, "in2_invert": 0, "ctrl_sync": 1,
                 "sensor_invert": 0, "linkloss_open": 1, "sync_window_ms": 3000, "resync_ms": 1000,
                 "ctrl_confirm_ms": 3000, "ctrl_settle_ms": 10000}
# The install's controller power sensing (firmware defaults): IN2 opto and the board's supply, short confirm.
REAL_CTRL_POWER = {"ctrl_power_sense": 1, "ctrl_power_pmic": 1, "ctrl_confirm_ms": 500}
PROFILE_GATE = {"pulse_ms": 500, "power_sense": 1, "closed_sense": 0, "in1_invert": 0, "in2_invert": 0, "in3_invert": 0}

_ERRORS = (BoardError, GateSimError, ControllerError, KeyError, TypeError)


class NoUartTap(Exception):
    """A board the power tests need to hear boot has no UART tap."""


def _get(d, path):
    for part in path.split("__"):
        if not isinstance(d, dict):
            return None
        d = d.get(part)
    return d


class Bench:
    def __init__(self, house, gate, sim, ctrl, timeline, run_dir, tx_power=None):
        self.house, self.gate, self.sim, self.ctrl = house, gate, sim, ctrl
        self.power = CtrlPower(ctrl, house)
        self.timeline = timeline
        self.run_dir = run_dir
        self.backup = {"house": house.config_get(), "gate": gate.config_get()}
        self.profile = {
            "house": {**PROFILE_COMMON, **PROFILE_HOUSE, "net_id": self.backup["house"]["net_id"]},
            "gate": {**PROFILE_COMMON, **PROFILE_GATE, "net_id": self.backup["gate"]["net_id"]},
        }
        # --tx-power: a radio param, applied at once; both boards get it (the link works either way meanwhile).
        self.tx_power = tx_power
        if tx_power is not None:
            for n in ("house", "gate"):
                self.profile[n]["tx_power"] = tx_power
        self.pulse_ms = self.profile["gate"]["pulse_ms"]
        self.sim_travel_orig = sim.status()["travel"]
        self.latencies = defaultdict(list)
        self.facts = {}  # one-off measurements for the summary (RSSI, ping RTT, ...)
        self.anomalies = []  # tolerated oddities worth a look, listed in the summary
        self.saved = set()  # boards whose saved config something overwrote (e.g. a remote CFG_SET): see resave()
        self.begin_test("session")

    # --- profile ----------------------------------------------------------------------------------------------
    def board(self, name):
        return self.house if name == "house" else self.gate

    def apply_profile(self, name=None):
        for n in ([name] if name else ["house", "gate"]):
            self.board(n).config_set(**self.profile[n])
        if self.sim.status()["travel"] != SIM_TRAVEL_S:
            self.sim.travel(SIM_TRAVEL_S)  # saved in the Uno's EEPROM, so only when it differs

    def reboot(self, name):
        """Reboot a board and re-apply the profile (a reboot reloads the saved config)."""
        self.allow_reboot(name)
        self.board(name).reboot()
        self.board(name).config_set(**self.profile[name])

    def _put_back(self, name):
        """Apply the session-start backup on a board; save it too if something saved over it this session."""
        b = self.board(name)
        cur = b.config_get()
        diff = {k: v for k, v in self.backup[name].items() if k in cur and cur[k] != v}
        if diff:
            b.config_set(**diff)
        if name in self.saved:
            b.request("config.save")
            self.timeline.add("test", "action", text=f"{name} config.save (backup)")
            self.saved.discard(name)

    def resave(self, name):
        """A remote CFG_SET makes the gate save (the param; the whole config, test profile included, up to 0.3.4):
        save the backup again, then put the profile back on top, unsaved."""
        self.saved.add(name)
        self._put_back(name)
        self.board(name).config_set(**self.profile[name])

    def restore(self):
        """Put back every param that differs from the session-start backup, and the simulator's travel time."""
        for n in ("house", "gate"):
            try:
                self._put_back(n)
            except BoardError as e:
                print(f"\nWARNING: couldn't restore {n} config: {e}")
        try:
            self.sim.fault("none")
            self.sim.relay_auto()
            self.sim.power(True)
            self.sim.travel(self.sim_travel_orig)
        except GateSimError as e:
            print(f"\nWARNING: couldn't restore the simulator: {e}")
        try:
            self.power.ensure_on()
        except ControllerError as e:
            print(f"\nWARNING: couldn't switch the controller's supply back on: {e}")

    # --- waits ------------------------------------------------------------------------------------------------
    def mark(self):
        return self.timeline.now()

    def note(self, text):
        self.timeline.add("test", "note", text=text)

    def fail(self, msg, since=None):
        tail = self.timeline.tail(50, since=since if since is not None else self._test_start)
        raise AssertionError(f"{msg}\n--- timeline (host s, latest last) ---\n{tail}")

    def wait_for(self, pred, timeout, what, poll=0.25):
        deadline = time.monotonic() + timeout
        err = None
        while True:
            try:
                v = pred()
                if v:
                    return v
            except _ERRORS as e:
                err = e
            if time.monotonic() >= deadline:
                self.fail(f"timed out after {timeout}s waiting for {what}" + (f" (last error: {err})" if err else ""))
            time.sleep(poll)

    def wait_house(self, timeout=20, what=None, **fields):
        """Wait for house status fields (nested with __, e.g. io__k1=True). Returns the matching status."""
        def ok():
            st = self.house.status(timeout=WAIT_STATUS_S)
            return st if all(_get(st, k) == v for k, v in fields.items()) else None
        return self.wait_for(ok, timeout, what or f"house {fields}")

    def wait_gate(self, state, cause=None, timeout=20, **fields):
        want = {"gate": state, **({"cause": cause} if cause else {}), **fields}

        def ok():
            st = self.gate.status(timeout=WAIT_STATUS_S)
            return st if all(_get(st, k) == v for k, v in want.items()) else None
        return self.wait_for(ok, timeout, f"gate {want}")

    def wait_ctrl(self, level, timeout=30):
        """The controller's relay as the house sees it on IN1."""
        return self.wait_house(timeout, f"controller {'on' if level else 'off'} (house IN1)", ctrl=level)

    def wait_log(self, src, ev, a=None, b=None, since=None, timeout=20):
        since = self._test_start if since is None else since
        return self.wait_for(lambda: self.timeline.first(src, "log", since, ev=ev, a=a, b=b), timeout,
                             f"{src} log {ev}" + (f" a={a}" if a is not None else "") + (f" b={b}" if b is not None else ""),
                             poll=0.05)

    def wait_sim(self, line, since=None, timeout=SIM_TRAVEL_S + 6):
        """Wait for a simulator `evt` line (without the `evt ` prefix), e.g. 'state open'."""
        since = self._test_start if since is None else since
        return self.wait_for(lambda: self.timeline.first("sim", "evt", since, line=line), timeout,
                             f"simulator evt {line!r}", poll=0.05)

    def logs(self, src, ev, since=None, a=None, b=None):
        return self.timeline.logs(src, ev, self._test_start if since is None else since, a=a, b=b)

    def expect_no(self, src, ev, seconds=0, since=None, **match):
        """Assert `src` logged no `ev` since `since`, after waiting `seconds` more."""
        if seconds:
            time.sleep(seconds)
        found = self.logs(src, ev, since, **match)
        if found:
            self.fail(f"unexpected {src} {ev}: {found[0]}")

    def ping(self, name="house", timeout=5, required=True):
        """radio.ping from a board and wait for the pong event. Returns it, or None if lost and not `required`."""
        m = self.mark()
        self.board(name).request("radio.ping")
        try:
            return self.wait_for(lambda: self.timeline.first(name, "pong", m), timeout, f"pong at the {name}",
                                 poll=0.05)
        except AssertionError:
            if required:
                raise
            return None

    def power_cut(self, site, ms):
        """Cut a site's supply through the power rig (GateSim `rail <site> cut`, timed on the Uno): the gate board's
        buck feed (rig CH1) or the house 12 V rail (CH3: controller, IN2 opto and house board). Without its LiPo the
        board goes down (the gate holds ~0.6 s, the house ~0.1 s), so its reset is allowed."""
        self.allow_reboot(site)
        self.timeline.add("test", "action", text=f"power cut {site} {ms} ms", power_cut=site, ms=ms)
        self.sim.cut(site, ms)

    def find_lipos(self):
        """Which boards have their LiPo plugged in: cut each one's supply for 1.5 s (well past its buck's hold-up) and
        see whether it reboots. {"gate": bool, "house": bool}. A boot is heard only on the board's UART tap (its USB
        port is gone until after the event), so without a tap a reboot would read as a LiPo carrying the board, and
        the ride-through tests' reboot checks could never fail: raise NoUartTap instead."""
        untapped = [n for n in ("gate", "house") if self.board(n).uart is None]
        if untapped:
            raise NoUartTap(f"the power tests need a UART tap on the {' and '.join(untapped)} board: "
                            "its boot is heard only there (tests/e2e/README.md, UART taps)")
        self.begin_test("power_lipo_check")
        self.baseline()
        found = {}
        for site in ("gate", "house"):
            m = self.mark()
            self.power_cut(site, 1500)
            time.sleep(5)
            found[site] = not self.logs(site, "boot", since=m)
            if not found[site]:
                self.wait_power_return(site, m)
        self.facts["LiPos"] = ", ".join(f"{s} {'in' if v else 'out'}" for s, v in found.items())
        return found

    def wait_power_return(self, name, since, timeout=30, profile=True):
        """After a power cut took `name` down: wait for its boot (heard first on its UART tap, before USB is back)
        and its link, then put the test profile back (a boot loads the saved config) unless `profile` is False.
        Returns the boot log entry."""
        try:
            boot = self.wait_log(name, "boot", since=since, timeout=timeout)
        except AssertionError as e:
            raise AssertionError(f"{name} didn't reboot after the power cut: is its LiPo still fitted, or the rig "
                                 f"channel not wired?\n{e}") from None
        self.wait_for(lambda: self.board(name).status()["link"]["verified"], 30, f"{name} link verified after power return")
        if profile:
            self.board(name).config_set(**self.profile[name])
        return boot

    def relay_test(self, name, k, ms):
        """relay.test, recorded so the invariant checks can tell its pulse from one without a command."""
        self.timeline.add("test", "action", text=f"{name} relay.test K{k} {ms} ms", relay_test=name, k=k, ms=ms)
        self.board(name).request("relay.test", k=k, ms=ms)

    def latency(self, name, seconds):
        self.latencies[name].append(seconds)
        self.note(f"latency {name}: {seconds:.3f}s")

    # --- per-test bookkeeping ---------------------------------------------------------------------------------
    def begin_test(self, name):
        self.test_name = name
        self._test_start = self.timeline.now()
        self._allowed_reboot = set()
        self._allowed_counters = set()
        self._expected_cmds = (0, 0)
        self._k2_free = False
        self._k1_free = False

    def allow_k2_inverted(self):
        """The test changes sensor_invert: skip the "K2 closed only when the gate is closed" check."""
        self._k2_free = True

    def allow_k1_free(self):
        """The test turns ctrl_sync off: skip the "K1 shows the gate" check."""
        self._k1_free = True

    def allow_reboot(self, name):
        self._allowed_reboot.add(name)
        self._allowed_counters.add(name)

    def allow_counters(self, name):
        """The test expects mac_fail/replay changes (or a link restart that resets counters) on this board."""
        self._allowed_counters.add(name)

    def expect_commands(self, lo, hi=None):
        """How many commands (house cmd_sent) this test should cause. Checked after the test."""
        self._expected_cmds = (lo, lo if hi is None else hi)

    def baseline(self):
        """Known start: opener powered and healthy, gate closed, controller off, house synced and armed."""
        self.note(f"baseline for {self.test_name}")
        self.sim.fault("none")
        self.sim.relay_auto()
        self.sim.power_rig_auto()
        self.sim.power(True)
        self.power.ensure_on()
        self.apply_profile()
        self.wait_for(self._link_current, 45, "link up in the gate's current session")
        if self.sim.status()["state"] != "closed":
            self.sim.close_gate()
            self.wait_for(lambda: self.sim.status()["state"] == "closed", SIM_TRAVEL_S + 5, "simulator closed")
        self.wait_gate("closed", timeout=10)
        # The house must have heard it too: until then an OFF edge is a user CLOSE (the house still thinks the gate is
        # between). A STATUS 0.84 s late after a jam made one (run 20261020-233514).
        self.wait_house(10, gate="closed")
        if self.house.status()["ctrl"]:
            self.ctrl.off()  # gate already closed: the house suppresses this, no command
        self.wait_house(45, "house settled (gate closed, controller off and synced, armed, no window open)",
                        gate="closed", link_up=True, armed=True, cmd_pending=False, resyncing=False,
                        sync_window=False, ctrl=False, io__k1=False, io__k2=True)
        self.wait_for(lambda: self.gate.status()["target"] == "", 20, "gate command target cleared")
        # A controller that rebooted (house rail cuts and dips) and then followed K1 off can leave HA showing it on;
        # HA then ignores the next turn_on. The relay is off (ctrl False above), so this changes nothing on it.
        if self.ctrl.state() != "off":
            self.note("HA showed the controller on while its relay is off: turning it off in HA")
            m = self.mark()
            self.ctrl.off()
            self.expect_no("house", "cmd_sent", seconds=2, since=m)

    def _link_current(self):
        """The link is up in the gate's current session. After the gate restarts its session (a reboot, a radio or key
        change) the house keeps `link_up` from the old session's last STATUS until it times out, and verifying the
        new one can take seconds at 17 dBm: a test that started then cut a link that wasn't up (test_history_outage,
        run 20261014-231116). The house drops every frame not from the gate session it has verified (and challenges
        the sender), so a pong proves that session is the gate's current one."""
        return (self.house.status()["link_up"] and self.gate.status()["link"]["verified"]
                and self.ping(required=False) is not None)

    def snapshot(self):
        snap = {}
        for n in ("house", "gate"):
            b = self.board(n)
            asked = self.timeline.now()
            st = b.status()
            # The board read its uptime between `asked` and `took` (host s).
            snap[n] = {"uptime": st["uptime_ms"], "asked": asked, "took": self.timeline.now(),
                       "mac_fail": st["link"]["mac_fail"], "replay": st["link"]["replay"], "dropped": b.dropped,
                       "usb_cut": st.get("usb_cut", 0)}
        return snap

    @staticmethod
    def _reset_between(start, end):
        """A board's uptime grew less than the host time between the two reads: it restarted. Only the uptime
        falling would miss a reset early in a test on a board that had just booted (its new uptime outgrows the
        old one), when its USB port didn't drop either (requests over the UART). Slack: 0.5 s plus 0.2 % for the
        board's clock."""
        host_ms = (end["asked"] - start["took"]) * 1000
        return end["uptime"] - start["uptime"] < host_ms - 500 - host_ms * 0.002

    def check_invariants(self, since, snap):
        """CLAUDE.md's behavioural invariants, checked over everything the test caused."""
        problems = []
        for e in self.timeline.select(src="sim", kind="evt", since=since):
            if e["line"] == "pulse both":
                problems.append(f"opener saw OPEN and CLOSE together at {e['t']}s (K1/K2 interlock broken)")
        self._check_pulses(since, problems)
        self._check_k2(since, problems)
        self._check_k1(since, problems)
        for n in ("house", "gate"):
            for e in self.timeline.logs(n, "radio_fail", since):
                problems.append(f"{n} radio_fail at {e['t']}s (a={e['a']})")
            for e in self.timeline.logs(n, "lbt_forced", since):
                # Held back past the cap: a channel busy for twice the longest frame (noise taken for a signal, a stuck
                # modem), or frames heard so often the gaps never opened (a neighbour, a replay flood).
                self.anomalies.append(f"{self.test_name}: {n} sent type {e['a']} anyway after waiting {e['b']} ms "
                                      "for the channel")
        try:
            end = self.snapshot()
        except BoardError as e:
            problems.append(f"couldn't read status after the test: {e}")
            end = None
        if end:
            for n in ("house", "gate"):
                if n in self._allowed_reboot:
                    continue
                if self._reset_between(snap[n], end[n]) or end[n]["dropped"] != snap[n]["dropped"]:
                    problems.append(f"{n} reset during the test (reset_cause {self.board(n).status()['reset_cause']})")
                elif n not in self._allowed_counters and end[n]["mac_fail"] != snap[n]["mac_fail"]:
                    problems.append(f"{n} mac_fail went {snap[n]['mac_fail']} -> {end[n]['mac_fail']}")
            for n in ("house", "gate"):
                # Lines cut short on USB: what reached us, and what the board counted (only when the host left a
                # packet untaken for 70 ms; it restarts from 0 at a reset).
                seen = sum(1 for e in self.timeline.select(src=n, kind="raw", since=since) if "via" not in e)
                cut = end[n]["usb_cut"] - (0 if self._reset_between(snap[n], end[n]) else snap[n]["usb_cut"])
                if seen or cut:
                    self.anomalies.append(f"{self.test_name}: {n} USB lines cut: {seen} received, "
                                          f"{cut} counted by the board (usb_cut)")
        for n in ("house", "gate"):
            if n in self._allowed_counters:
                continue
            for e in self.timeline.logs(n, "replay", since):
                problems.append(f"{n} rejected a replayed frame at {e['t']}s (seq {e['a']}, last {e['b']})")
        cmds = len(self.timeline.logs("house", "cmd_sent", since))
        lo, hi = self._expected_cmds
        if not lo <= cmds <= hi:
            want = str(lo) if lo == hi else f"{lo}..{hi}"
            problems.append(f"house sent {cmds} command(s), expected {want}")
        if problems:
            self.fail("invariant check failed:\n  " + "\n  ".join(problems), since=since)

    def _check_pulses(self, since, problems):
        """Every gate pulse answers a command or a relay test, and the opener saw it for as long as it should; and
        the opener saw no press the gate didn't log (relay chatter, e.g. while a board powers up or down).

        handleCmd logs cmd_rx and the pulse back to back, so a commanded pulse directly follows a cmd_rx for the
        same action (OPEN = K1, CLOSE = K2) in the gate's log, within PAIR_MS by the board's clock; a refused,
        already-there or already-pulsing command logs no pulse, so a pulse later on with nothing logged in between
        isn't that command's. A relay test logs its pulse with the requested ms instead of pulse_ms."""
        tests = [e for e in self.timeline.select(src="test", kind="action", since=since)
                 if e.get("relay_test") == "gate"]
        gate_logs = self.timeline.logs("gate", since=since)
        pulses = []  # (log entry, expected ms)
        prev = None
        for e in gate_logs:
            if e["ev"] == "pulse":
                if (prev is not None and prev["ev"] == "cmd_rx" and prev["a"] == e["a"]
                        and (e["bt"] - prev["bt"]) & 0xFFFFFFFF <= PAIR_MS):
                    if e["b"] != self.pulse_ms:
                        problems.append(f"gate pulse of {e['b']} ms at {e['t']}s (pulse_ms {self.pulse_ms})")
                    pulses.append((e, self.pulse_ms))
                else:
                    rt = next((r for r in tests if r["k"] == e["a"] and r["ms"] == e["b"] and r["t"] <= e["t"]), None)
                    if rt is None:
                        problems.append(f"gate pulsed relay {e['a']} at {e['t']}s without a received command")
                        continue
                    tests.remove(rt)
                    pulses.append((e, e["b"]))
            prev = e
        # The release is reported when the pulse ends: give the last one time to arrive.
        end = max((e["t"] + want / 1000 for e, want in pulses), default=0) + 0.5
        if end > self.mark():
            time.sleep(end - self.mark())
        releases = {1: [], 2: []}  # relay -> [(t, held ms)]
        pressed = {1: [], 2: []}  # relay -> [t of its `evt pulse` line]
        for e in self.timeline.select(src="sim", kind="evt", since=since):
            parts = e["line"].split()
            if len(parts) == 2 and parts[0] == "pulse" and parts[1] in ("open", "close"):
                pressed[1 if parts[1] == "open" else 2].append(e["t"])
            # A press that began before the test (`since`) belongs to the one before.
            if (len(parts) == 3 and parts[0] == "release" and parts[1] in ("open", "close")
                    and e["t"] - int(parts[2]) / 1000 >= since):
                releases[1 if parts[1] == "open" else 2].append((e["t"], int(parts[2])))
        self._check_interlock_gap(releases, problems, pressed)
        tol = PULSE_TOL_MS + SIM_DEBOUNCE_MS
        # The gate's supply cut by the power rig: a pulse it overlapped ends when the board goes down.
        gate_cuts = [e["t"] for e in self.timeline.select(src="sim", kind="evt", since=since) if e["line"] == "rail gate off"]
        for e, want in pulses:
            found = next((r for r in releases[e["a"]] if e["t"] <= r[0] <= e["t"] + want / 1000 + 1.0), None)
            if found is None:
                problems.append(f"no simulator release for gate relay {e['a']}'s {want} ms pulse at {e['t']}s "
                                "(GateSim older than `evt release`, or the pulse never reached it)")
                continue
            releases[e["a"]].remove(found)
            held = found[1]
            # Interlock: a pulse on the other relay while this one is on cuts it short.
            cut = any(o["ev"] == "pulse" and o["a"] != e["a"] and e["t"] < o["t"] < e["t"] + want / 1000
                      for o in gate_logs)
            if any(e["t"] - 1.0 <= c <= e["t"] + want / 1000 for c in gate_cuts):
                continue  # cut short by the power cut, which is the point of that test
            if held > want + tol or (not cut and held < want - tol):
                problems.append(f"gate relay {e['a']} pulse at {e['t']}s held {held} ms at the opener, "
                                f"expected {want} ms ±{tol}" + (" (cut short by the other relay)" if cut else ""))
        for k, left in releases.items():
            for t, held in left:
                problems.append(f"opener {'OPEN' if k == 1 else 'CLOSE'} input pressed {held} ms at "
                                f"{t - held / 1000:.3f}s with no gate pulse logged (relay chatter?)")

    def _check_interlock_gap(self, releases, problems, pressed=None):
        """No press starts within INTERLOCK_MS of the other input's release (CLAUDE.md: a contact can make before the
        other breaks). A press started at its release's host time less the length held, or at its `evt pulse` line's
        if that came sooner: a line only ever arrives late (one read can carry several), so the earlier estimate is
        the closer one. The GateSim's debounce cancels out of each press; the closest gap seen goes in the summary."""
        def start(k, t, held):
            s = t - held / 1000
            lines = [p for p in (pressed or {}).get(k, ()) if s - 1.0 <= p <= t]
            return min([s] + lines[-1:])
        presses = [(k, s, s + held / 1000) for k, rs in releases.items() for t, held in rs for s in [start(k, t, held)]]
        for k, start, _ in presses:
            for o, _, end in presses:
                gap = round((start - end) * 1000)
                if o == k or gap < 0:
                    continue  # an overlap is the simulator's `evt pulse both`
                if gap < 1000:
                    best = self.facts.get("closest relay interlock gap (ms)")
                    self.facts["closest relay interlock gap (ms)"] = gap if best is None else min(best, gap)
                if gap < INTERLOCK_MS - INTERLOCK_TOL_MS:
                    problems.append(f"opener {'OPEN' if k == 1 else 'CLOSE'} pressed {gap} ms after "
                                    f"{'OPEN' if o == 1 else 'CLOSE'} released, at {start:.3f}s "
                                    f"(interlock {INTERLOCK_MS} ms)")

    def _check_k2(self, since, problems):
        """House K2 (contact sensor) reads closed only while the gate is known closed. The status event is sent
        after applyOutputs, so both fields are from the same instant; a house K2 relay test is exempt."""
        if self._k2_free:
            return
        tests = [e for e in self.timeline.select(src="test", kind="action", since=since)
                 if e.get("relay_test") == "house" and e["k"] == 2]
        for e in self.timeline.select(src="house", kind="status", since=since):
            if e["k2"] and e["gate"] != "closed":
                if any(r["t"] <= e["t"] <= r["t"] + r["ms"] / 1000 + 0.5 for r in tests):
                    continue
                problems.append(f"house K2 read closed with the gate {e['gate']} at {e['t']}s")

    def _check_k1(self, since, problems):
        """House K1 (the controller's SW input) shows the gate: energized unless it is closed, whenever the house
        knows a limit, AC lost or a fault (CLAUDE.md). Mid-travel (`between`) K1 holds the limit the gate left, so it
        isn't checked; nor during a resync (K1 cycled for resync_ms) or a house K1 relay test."""
        if self._k1_free:
            return
        resyncs = self.logs("house", "resync", since)
        resync_s = self.profile["house"]["resync_ms"] / 1000 if resyncs else 0
        free = [(e["t"], e["t"] + resync_s + 0.5) for e in resyncs]
        free += [(e["t"], e["t"] + e["ms"] / 1000 + 0.5)
                 for e in self.timeline.select(src="test", kind="action", since=since)
                 if e.get("relay_test") == "house" and e["k"] == 1]
        for e in self.timeline.select(src="house", kind="status", since=since):
            if e["gate"] not in ("open", "closed", "no_power", "fault") or e["k1"] is None:
                continue
            if e["k1"] != (e["gate"] != "closed") and not any(a - 0.1 <= e["t"] <= b for a, b in free):
                problems.append(f"house K1 {'on' if e['k1'] else 'off'} with the gate {e['gate']} at {e['t']}s")

    # --- summary ----------------------------------------------------------------------------------------------
    def latency_rows(self):
        rows = []
        for name, vals in self.latencies.items():
            s = sorted(vals)
            rows.append((name, len(s), s[0], s[len(s) // 2], s[-1]))
        return rows
