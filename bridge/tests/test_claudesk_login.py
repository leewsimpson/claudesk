"""ClauDesk's own Claude login: which file is used, renewed and written; what
counts as "sign in again" and what is only temporary; the sign-in attempt's
progress; and the "ends soon" warning. Fake HTTP, fake processes and temporary
directories only -- nothing here reads the real ~/.claude."""
import argparse
import io
import json
import os
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import claude_usage_bridge as bridge  # noqa: E402

NOW = 1_800_000_000.0
HOUR = 3600.0
DAY = 24 * HOUR
USAGE = {"five_hour": {"utilization": 20.0, "resets_at": None}, "seven_day": {"utilization": 30.0, "resets_at": None}}


def err(status=None, oauth_error=None):
    return bridge.UsageEndpointError(f"HTTP {status}", status=status, oauth_error=oauth_error)


def write_login(path: Path, access="access-1", refresh="refresh-1", expires_in=HOUR, ends_in=None, **extra):
    oauth = {"accessToken": access, "refreshToken": refresh, "scopes": ["user:profile"]}
    if expires_in is not None:
        oauth["expiresAt"] = int((NOW + expires_in) * 1000)
    if ends_in is not None:
        oauth["refreshTokenExpiresAt"] = int((NOW + ends_in) * 1000)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"claudeAiOauth": oauth, **extra}), encoding="utf-8")


def tokens(n, **extra):
    return {"access_token": f"access-{n}", "refresh_token": f"refresh-{n}", "expires_in": 8 * HOUR, **extra}


class Script:
    """A callable that plays back results (exceptions are raised) and records
    its arguments."""

    def __init__(self, *steps):
        self.steps, self.calls = list(steps), []

    def __call__(self, *args):
        self.calls.append(args)
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


class TempDirCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.own = self.root / "claudesk" / ".credentials.json"
        self.shared = self.root / "claude" / ".credentials.json"
        self.now = NOW
        self.log = []
        patch = mock.patch.object(bridge, "eprint", lambda *a, **k: self.log.append(" ".join(map(str, a))))
        patch.start()
        self.addCleanup(patch.stop)

    def poller(self, get=None, refresh=None):
        self.get = get or Script(USAGE)
        self.refresh = refresh or Script()
        return bridge.UsagePoller(
            interval=bridge.USAGE_INTERVAL_MIN, credentials_path=self.own, shared_credentials_path=self.shared,
            cli_version="9.9.9", http_get=self.get, http_refresh=self.refresh, clock=lambda: self.now)

    def used(self):
        return [c[0] for c in self.get.calls]

    def saved(self):
        return json.loads(self.own.read_text(encoding="utf-8"))["claudeAiOauth"]


class RefreshRequestTests(unittest.TestCase):
    """refresh_oauth_token(): what goes out, and what is made of a refusal."""

    def refuse(self, status, body):
        def urlopen(req, timeout=None):
            self.req = req
            raise urllib.error.HTTPError(req.full_url, status, "no", None, io.BytesIO(body))
        with mock.patch("urllib.request.urlopen", urlopen), self.assertRaises(bridge.UsageEndpointError) as cm:
            bridge.refresh_oauth_token("secret-refresh", ["a"])
        return cm.exception

    def test_says_who_it_is(self):
        self.refuse(500, b"")
        ua = self.req.get_header("User-agent")
        self.assertTrue(ua.startswith("ClauDesk"), ua)
        self.assertNotIn("claude-code", ua.lower())

    def test_oauth_error_code_is_captured(self):
        e = self.refuse(400, b'{"error":"invalid_grant","error_description":"Refresh token not found or invalid"}')
        self.assertEqual((e.status, e.oauth_error), (400, "invalid_grant"))

    def test_nested_error_shape(self):
        e = self.refuse(429, b'{"error":{"type":"rate_limit_error","message":"slow down"}}')
        self.assertEqual(e.oauth_error, "rate_limit_error")

    def test_cloudflare_block_is_named_and_is_not_an_oauth_error(self):
        e = self.refuse(403, b"error code: 1010\n")
        self.assertIsNone(e.oauth_error)
        self.assertIn("Cloudflare, error 1010", str(e))

    def test_body_text_never_reaches_the_message(self):
        for body in (b'{"error":"bad token secret-refresh"}', b"<html>secret-refresh</html>", b'["secret-refresh"]'):
            self.assertNotIn("secret-refresh", str(self.refuse(400, body)))


class WhichLoginTests(TempDirCase):
    def test_own_login_wins(self):
        write_login(self.own, access="own")
        write_login(self.shared, access="shared")
        self.poller().maybe_poll(0.0)
        self.assertEqual(self.used(), ["own"])

    def test_claude_codes_token_is_used_until_there_is_an_own_login(self):
        write_login(self.shared, access="shared", expires_in=60)  # inside the renewal margin, still valid
        before = self.shared.read_bytes()
        p = self.poller()
        p.maybe_poll(0.0)
        self.assertEqual((self.used(), self.refresh.calls, p.auth_needed), (["shared"], [], False))
        self.assertEqual(self.shared.read_bytes(), before)
        self.assertFalse(self.own.exists())

    def test_claude_codes_expired_token_means_sign_in_and_is_never_renewed(self):
        write_login(self.shared, expires_in=-1)
        before = self.shared.read_bytes()
        p = self.poller()
        p.maybe_poll(0.0)
        self.assertTrue(p.auth_needed)
        self.assertEqual((self.used(), self.refresh.calls), ([], []))
        self.assertEqual(self.shared.read_bytes(), before)

    def test_claude_codes_refused_token_means_sign_in(self):
        write_login(self.shared)
        p = self.poller(get=Script(err(401)))
        p.maybe_poll(0.0)
        self.assertTrue(p.auth_needed)
        self.assertEqual(self.refresh.calls, [])

    def test_claude_code_renewing_its_own_login_is_noticed(self):
        write_login(self.shared, expires_in=-1)
        p = self.poller()
        p.maybe_poll(0.0)
        write_login(self.shared, access="shared-2")
        os.utime(self.shared, (NOW + 5, NOW + 5))
        p.maybe_poll(1.0)
        self.assertEqual((self.used(), p.auth_needed), (["shared-2"], False))

    def test_own_renewal_leaves_claude_codes_file_alone(self):
        write_login(self.own, expires_in=-1)
        write_login(self.shared, refresh="cli-refresh")
        before = self.shared.read_bytes()
        self.poller(refresh=Script(tokens(2))).maybe_poll(0.0)
        self.assertEqual(self.refresh.calls[0][0], "refresh-1")
        self.assertEqual(self.saved()["refreshToken"], "refresh-2")
        self.assertEqual(self.shared.read_bytes(), before)


class ResolveLoginTests(unittest.TestCase):
    def test_default(self):
        args = bridge.parse_args(["--stdout"])
        login = bridge.resolve_login(args)
        self.assertEqual(login.own, Path.home() / ".claude-claudesk" / ".credentials.json")
        self.assertEqual(login.shared, Path.home() / ".claude" / ".credentials.json")
        self.assertEqual(Path(args.projects_root), Path.home() / ".claude" / "projects")

    def test_explicit_file_is_the_only_login(self):
        login = bridge.resolve_login(bridge.parse_args(["--stdout", "--credentials", "x/.credentials.json"]))
        self.assertEqual((login.own, login.shared), (Path("x/.credentials.json"), None))


class SignInOrWaitTests(TempDirCase):
    """Only a finished login asks for a sign-in; everything else is retried."""

    def poll_expired(self, *refresh):
        write_login(self.own, expires_in=-1)
        p = self.poller(refresh=Script(*refresh))
        p.maybe_poll(0.0)
        return p

    def test_invalid_grant_needs_sign_in(self):
        self.assertTrue(self.poll_expired(err(400, "invalid_grant")).auth_needed)

    def test_everything_else_is_temporary(self):
        for e in (err(403), err(429, "rate_limit_error"), err(500), err(503), err(None),
                  err(400, "invalid_request"), err(400), err(401, "invalid_client")):
            with self.subTest(status=e.status, code=e.oauth_error):
                p = self.poll_expired(e)
                self.assertFalse(p.auth_needed)
                self.assertIsNone(p.problem)  # not worth a notification yet
                self.assertGreater(p.next_poll_mono, 0.0)
                self.assertGreater(p.backoff, bridge.USAGE_INTERVAL_MIN)

    def test_long_block_is_reported_as_what_it_is(self):
        p = self.poll_expired(bridge.UsageEndpointError("token refresh HTTP 403 (blocked by Cloudflare, error 1010)",
                                                        status=403), err(403))
        self.refresh.steps[:] = [bridge.UsageEndpointError("token refresh HTTP 403 (blocked by Cloudflare)", status=403)]
        p._poll(bridge.USAGE_PROBLEM_GRACE_SECONDS)
        self.assertIn("blocked by Cloudflare", p.problem)
        self.assertNotIn("sign", p.problem.lower())
        self.assertFalse(p.auth_needed)

    def test_refused_after_renewing_needs_sign_in_without_a_second_renewal(self):
        write_login(self.own, expires_in=-1)
        p = self.poller(get=Script(err(401)), refresh=Script(tokens(2)))
        p.maybe_poll(0.0)
        self.assertTrue(p.auth_needed)
        self.assertEqual(len(self.refresh.calls), 1)

    def test_401_renew_401_needs_sign_in(self):
        write_login(self.own)
        p = self.poller(get=Script(err(401), err(401)), refresh=Script(tokens(2)))
        p.maybe_poll(0.0)
        self.assertTrue(p.auth_needed)
        self.assertEqual(self.used(), ["access-1", "access-2"])

    def test_usage_403_is_temporary(self):
        write_login(self.own)
        p = self.poller(get=Script(err(403)))
        p.maybe_poll(0.0)
        self.assertFalse(p.auth_needed)
        self.assertEqual(self.refresh.calls, [])

    def test_early_renewal_refused_keeps_using_the_current_token(self):
        write_login(self.own, expires_in=60)
        p = self.poller(refresh=Script(err(503)))
        p.maybe_poll(0.0)
        self.assertEqual((self.used(), p.h5), (["access-1"], 20))

    def test_network_error_does_not_withdraw_a_needed_sign_in(self):
        p = self.poll_expired(err(400, "invalid_grant"), err(None))
        p._poll(p.next_poll_mono)
        self.assertTrue(p.auth_needed)
        self.assertIn("sign-in needed", p.problem)

    def test_new_login_is_judged_afresh_even_if_its_first_request_fails(self):
        p = self.poll_expired(err(400, "invalid_grant"))
        write_login(self.own, access="fresh", refresh="fresh-r")
        os.utime(self.own, (NOW + 5, NOW + 5))
        self.get.steps[:] = [err(503)]
        p.maybe_poll(1.0)
        self.assertEqual((self.used(), p.auth_needed, p.problem), (["fresh"], False, None))

    def test_no_token_is_ever_logged(self):
        p = self.poll_expired(err(400, "invalid_grant"), tokens(2))
        p._poll(p.next_poll_mono)
        text = "\n".join(self.log)
        for secret in ("access-1", "refresh-1", "access-2", "refresh-2"):
            self.assertNotIn(secret, text)


class SaveRenewedLoginTests(TempDirCase):
    def test_saved_before_the_new_token_is_used(self):
        write_login(self.own, expires_in=-1, organizationUuid="org")
        seen = []

        def get(token, version):
            seen.append((token, self.saved()["refreshToken"]))
            raise err(None)
        self.poller(get=get, refresh=Script(tokens(2))).maybe_poll(0.0)
        self.assertEqual(seen, [("access-2", "refresh-2")])
        self.assertEqual(json.loads(self.own.read_text())["organizationUuid"], "org")

    def test_failed_save_keeps_working_and_is_retried(self):
        write_login(self.own, expires_in=-1)
        p = self.poller(get=Script(USAGE, USAGE, USAGE), refresh=Script(tokens(2), tokens(3)))
        with mock.patch.object(bridge.os, "replace", side_effect=PermissionError("locked")):
            p.maybe_poll(0.0)
            self.now += 9 * HOUR
            p._poll(1.0)  # renews again, from the unsaved token
        self.assertEqual([c[0] for c in self.refresh.calls], ["refresh-1", "refresh-2"])
        self.assertEqual(self.saved()["refreshToken"], "refresh-1")
        p._poll(2.0)
        self.assertEqual(self.saved()["refreshToken"], "refresh-3")
        self.assertEqual(self.used(), ["access-2", "access-3", "access-3"])
        self.assertEqual(list(self.own.parent.glob("*.bridge-tmp")), [])

    def test_sign_in_during_a_renewal_is_not_overwritten(self):
        write_login(self.own, expires_in=-1)

        def refresh(token, scopes):
            write_login(self.own, access="signed-in", refresh="signed-in-r")
            return tokens(2)
        p = self.poller(get=Script(USAGE, USAGE), refresh=refresh)
        p.maybe_poll(0.0)
        p._poll(1.0)
        self.assertEqual(self.saved()["refreshToken"], "signed-in-r")
        self.assertEqual(self.used()[-1], "signed-in")

    def test_logout_while_a_save_is_pending_is_respected(self):
        write_login(self.own, expires_in=-1)
        p = self.poller(refresh=Script(tokens(2)))
        with mock.patch.object(bridge.os, "replace", side_effect=PermissionError("locked")):
            p.maybe_poll(0.0)
        write_login(self.own, access="", refresh="")
        p._poll(1.0)
        self.assertTrue(p.auth_needed)
        self.assertEqual(self.saved()["refreshToken"], "")


class LoginEndsTests(TempDirCase):
    def test_known_only_for_the_own_login(self):
        write_login(self.shared, ends_in=DAY)
        p = self.poller(get=Script(USAGE, USAGE, USAGE))
        p.maybe_poll(0.0)
        self.assertIsNone(p.login_ends_at)
        write_login(self.own, ends_in=2 * DAY)
        p._poll(1.0)
        self.assertEqual(p.login_ends_at, NOW + 2 * DAY)
        write_login(self.own)
        p._poll(2.0)
        self.assertIsNone(p.login_ends_at)

    def test_kept_across_a_renewal(self):
        write_login(self.own, expires_in=-1, ends_in=2 * DAY)
        p = self.poller(refresh=Script(tokens(2)))
        p.maybe_poll(0.0)
        self.assertEqual(p.login_ends_at, NOW + 2 * DAY)


class FakeProc:
    def __init__(self):
        self.code, self.terminated = None, False

    def poll(self):
        return self.code

    def terminate(self):
        self.terminated = True


class LoginLauncherTests(TempDirCase):
    def setUp(self):
        super().setUp()
        self.t = 100.0
        self.procs, self.started = [], []
        self.launcher = self.make()

    def make(self, path=None, which=lambda name: "/x/claude"):
        def popen(cmd, **kw):
            self.started.append((cmd, kw))
            self.procs.append(FakeProc())
            return self.procs[-1]
        return bridge.LoginLauncher(path or self.own, popen=popen, which=which, clock=lambda: self.t)

    def after(self, seconds):
        self.t += seconds
        return self.launcher.update()

    def to_waiting(self):
        self.assertTrue(self.launcher.request())
        self.launcher.update()
        self.assertEqual(self.after(bridge.LOGIN_OPENING_SECONDS), "wait")

    def test_idle_until_asked(self):
        self.assertEqual(self.after(1), "")
        self.assertEqual(self.started, [])

    def test_runs_the_cli_for_our_directory_only(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "elsewhere"}):
            self.to_waiting()
            self.assertEqual(os.environ["CLAUDE_CONFIG_DIR"], "elsewhere")
        (cmd, kw), = self.started
        self.assertEqual(cmd, ["/x/claude", "auth", "login", "--claudeai"])
        self.assertEqual(kw["env"]["CLAUDE_CONFIG_DIR"], str(self.own.parent))
        self.assertTrue(self.own.parent.is_dir())

    def test_claude_codes_default_directory_is_left_implicit(self):
        with mock.patch.object(bridge, "CLAUDE_CODE_CONFIG_DIR", self.shared.parent), \
                mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "elsewhere"}):
            self.launcher = self.make(self.shared)
            self.launcher.request()
            self.launcher.update()
        self.assertNotIn("CLAUDE_CONFIG_DIR", self.started[0][1]["env"])

    def test_signed_in(self):
        self.to_waiting()
        write_login(self.own)
        self.assertEqual(self.after(1), "ok")
        self.assertEqual(self.after(bridge.LOGIN_OK_SECONDS), "")

    def test_same_old_login_is_not_a_success(self):
        write_login(self.own)
        self.to_waiting()
        self.assertEqual(self.after(1), "wait")
        self.procs[0].code = 0
        self.assertEqual(self.after(1), "fail")
        self.assertIn("closed", self.launcher.detail)

    def test_window_closed_fails_and_can_be_retried_at_once(self):
        self.to_waiting()
        self.procs[0].code = 1
        self.assertEqual(self.after(0.25), "fail")
        self.assertTrue(self.launcher.request())
        self.assertEqual((self.launcher.state, self.launcher.detail), ("open", ""))
        self.launcher.update()
        self.assertEqual(len(self.started), 2)

    def test_in_progress_blocks_a_second(self):
        self.assertTrue(self.launcher.request())
        self.assertFalse(self.launcher.request())
        self.launcher.update()
        self.after(60)
        self.assertFalse(self.launcher.request())
        self.assertEqual(len(self.started), 1)

    def test_missing_cli_shows_opening_first_then_fails(self):
        # The board takes `open` as "the PC heard the tap", so even an instant
        # failure has to pass through it.
        self.launcher = self.make(which=lambda name: None)
        self.launcher.request()
        self.assertEqual(self.launcher.update(), "open")
        self.assertEqual(self.after(bridge.LOGIN_OPENING_SECONDS), "fail")
        self.assertIn("PATH", self.launcher.detail)

    def test_cannot_start(self):
        self.launcher._popen = mock.Mock(side_effect=OSError("nope"))
        self.launcher.request()
        self.launcher.update()
        self.assertEqual(self.after(2), "fail")

    def test_wrong_file_name_is_refused(self):
        self.launcher = self.make(self.root / "creds.json")
        self.launcher.request()
        self.launcher.update()
        self.assertEqual(self.after(2), "fail")
        self.assertEqual(self.started, [])

    def test_times_out(self):
        self.to_waiting()
        self.assertEqual(self.after(bridge.LOGIN_TIMEOUT_SECONDS), "fail")
        self.assertTrue(self.procs[0].terminated)
        self.assertIn("10 minutes", self.launcher.detail)

    def test_reset_clears_only_a_failure(self):
        self.to_waiting()
        self.launcher.reset()
        self.assertEqual(self.launcher.state, "wait")
        self.procs[0].code = 1
        self.after(1)
        self.launcher.reset()
        self.assertEqual(self.launcher.state, "")


class SerialOpenTests(unittest.TestCase):
    def test_dtr_high_rts_low_before_opening(self):
        test = self

        class Port:
            opened = False

            def open(self):
                test.assertEqual((self.dtr, self.rts), (True, False))
                self.opened = True
        out = bridge.SerialOutput.__new__(bridge.SerialOutput)
        out.port_name, out.baud, out._serial = "COMX", 115200, types.SimpleNamespace(Serial=Port)
        self.assertTrue(out._open_without_reset().opened)


class RunLoopTests(TempDirCase):
    """Tap -> sign-in -> rings back, through run_loop itself."""

    def test_tap_to_signed_in(self):
        t = [0.0]
        launcher = bridge.LoginLauncher(self.own, popen=lambda *a, **k: FakeProc(),
                                        which=lambda n: "claude", clock=lambda: t[0])
        stop, snaps = threading.Event(), []

        class Board:
            inbox = ['fps:16', '{"t":"login"}']

            def write(self, line):
                pass

            def read_lines(self):
                lines, self.inbox = self.inbox, []
                return lines

            def describe(self):
                return "board"

            def close(self):
                pass

        def on_snapshot(snap):
            snaps.append((snap.au, snap.lg, snap.h5))
            t[0] += 1.0
            if len(snaps) == 5:
                write_login(self.own, expires_in=None)
            if snap.lg == "ok" or len(snaps) > 20:
                stop.set()

        (self.root / "projects").mkdir()
        args = argparse.Namespace(
            tick_ms=50, fake=False, projects_root=str(self.root / "projects"), no_usage=False, usage_interval=300,
            cli_version="9", credentials=str(self.own), script=None, duration=None, session_mode=None, pin=None,
            rotate_interval=None, pet=None)
        with mock.patch.object(bridge.UsagePoller.__init__, "__defaults__",
                               (Script(USAGE), Script(), lambda: NOW, None)):
            bridge.run_loop(args, [Board()], on_snapshot=on_snapshot, stop_event=stop, login_launcher=launcher)
        stages = [s for i, s in enumerate(snaps) if i == 0 or s != snaps[i - 1]]
        self.assertEqual(stages, [(1, "", -1), (1, "open", -1), (1, "wait", -1), (0, "ok", 20)])


class TrayTests(TempDirCase):
    def setUp(self):
        super().setUp()
        try:
            import tray
        except BaseException:  # tray.py sys.exit()s without pystray/Pillow
            self.skipTest("pystray/Pillow not installed")
        self.tray = tray
        for p in (mock.patch.object(tray, "SESSION_CONFIG_PATH", self.root / "cfg.json"),
                  mock.patch.object(tray.BridgeSupervisor, "start", lambda s: None),
                  mock.patch.object(tray, "tray_log", lambda *a: None),
                  mock.patch.object(tray.time, "time", lambda: self.now)):
            p.start()
            self.addCleanup(p.stop)
        self.sup = self.make()

    def make(self):
        return self.tray.BridgeSupervisor(bridge.parse_args(["--stdout", "--credentials", str(self.own)]))

    def test_launcher_signs_in_to_the_same_file(self):
        self.assertEqual(self.sup.login.credentials_path, self.own)

    def test_warns_once_a_day_across_restarts(self):
        self.assertIsNone(self.sup.take_login_warning())  # date unknown: quiet
        self.sup._on_login_ends(NOW + 4 * DAY)
        self.assertIsNone(self.sup.take_login_warning())
        self.sup._on_login_ends(NOW + 2.5 * DAY)
        self.assertIn("2 days", self.sup.take_login_warning()[1])
        self.assertIsNone(self.sup.take_login_warning())
        again = self.make()
        again._on_login_ends(NOW + 2.5 * DAY)
        self.assertIsNone(again.take_login_warning())
        again.login_warned_on = "2000-01-01"
        self.assertIsNotNone(again.take_login_warning())
        again.set_pet("crab")  # other settings keep it
        self.assertIn("login_warned_on", json.loads((self.root / "cfg.json").read_text()))

    def test_no_warning_once_it_has_ended_or_a_sign_in_is_needed(self):
        self.sup._on_login_ends(NOW - 1)
        self.assertIsNone(self.sup.take_login_warning())
        self.sup._on_login_ends(NOW + HOUR)
        self.sup.snapshot = bridge.Snapshot(au=1)
        self.assertIsNone(self.sup.take_login_warning())

    def items(self):
        menu = self.tray.build_menu(self.sup, mock.Mock())
        return [i for i in menu.items if i.visible and ("ign" in i.text and "Claude" in i.text or "Sign" in i.text
                                                        or i.text.startswith("Last try"))]

    def test_menu(self):
        self.assertEqual(self.items(), [])
        self.sup._on_login_ends(NOW + DAY)
        item, = self.items()
        self.assertEqual((item.text, item.default), ("Sign in to Claude...", False))
        item(None)
        self.assertEqual(self.sup.login.state, "open")
        item, = self.items()
        self.assertFalse(item.enabled)
        self.sup.login._state, self.sup.login.detail = "fail", "why"
        self.assertEqual([i.text for i in self.items()], ["Sign-in failed - try again...", "Last try: why"])
        self.sup.snapshot = bridge.Snapshot(au=1)
        self.assertTrue(self.items()[0].default)

    def test_progress_notifications(self):
        n = self.tray.login_notification
        self.assertIsNone(n("", "open"))
        self.assertIn("Finish", n("open", "wait")[0])
        self.assertIsNone(n("wait", "wait"))
        self.assertIn("Signed in", n("wait", "ok")[0])
        self.assertIn("because", n("wait", "fail", "because")[1])
        self.assertNotIn("tap the display", n("wait", "fail", "because", False)[1])


if __name__ == "__main__":
    unittest.main()
