"""Remote updates of the shop PC: tools/shop/remote_agent.py, tools/shop_release.py and the shop status report.

Real: git (a bare origin + a shop clone), ssh-keygen signing and verification, the venv, the real feeder.py talking to a
mock Tally + mock intake, serve.py's real guard. Fake: only Windows Task Scheduler (schtasks and the PowerShell that
registers the task). The keys are throw-away ones made here without a passphrase. Windows only.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from tests import support
from tests import test_shop_update_bat as bat
from tests.support import ROOT

sys.path.insert(0, os.path.join(ROOT, "tools", "shop"))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import remote_agent  # noqa: E402
import shop_release  # noqa: E402
import shop_status  # noqa: E402

GIT = shutil.which("git")
USABLE = sys.platform == "win32" and sys.prefix != sys.base_prefix and bool(GIT)


def make_key(folder, name):
    path = os.path.join(folder, name)
    subprocess.run([remote_agent.find_ssh_keygen(GIT), "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", path], check=True)
    return path


class Instructions(unittest.TestCase):
    def test_only_the_listed_instructions_and_settings_are_understood(self):
        wanted = remote_agent.parse_instructions("note: hi\n# c\nrestart\nset SALES_SYNC=off\nset SALES_SHOP_HOURS=\n")
        self.assertEqual(wanted, {"restart": True, "set": {"SALES_SYNC": "off", "SALES_SHOP_HOURS": ""}})
        for minutes in ("10", "60", "999", "1000", "1439", "1440"):
            self.assertEqual(remote_agent.parse_instructions("set SALES_BACKFILL_EVERY_MINUTES=" + minutes)["set"],
                             {"SALES_BACKFILL_EVERY_MINUTES": minutes})
        for bad in ("run calc.exe", "set CLOUD_SYNC_URL=http://evil", "set CLOUD_SYNC_TOKEN=x", "set TALLY_URL=http://x",
                    "set MACHINE_ROLE=full", "set FEEDER_TASK_NAME=x", "set SALES_SYNC=maybe", "set SALES_SYNC=off & calc",
                    "set TALLY_EXPORT_INTERVAL=1", "restart now", "backfill-now", "set SALES_BACKFILL_EVERY_MINUTES=0",
                    "set SALES_BACKFILL_EVERY_MINUTES=1441", "set SALES_BACKFILL_EVERY_MINUTES=0"):
            with self.subTest(bad), self.assertRaises(ValueError):
                remote_agent.parse_instructions(bad)

    def test_env_editing_changes_only_the_named_lines(self):
        folder = tempfile.mkdtemp(prefix="envedit_"); self.addCleanup(shutil.rmtree, folder)
        path = os.path.join(folder, ".env")
        cases = (
            (b"A=1\r\nCLOUD_SYNC_TOKEN=secret", b"A=1\r\nCLOUD_SYNC_TOKEN=secret\r\nSALES_SYNC=off\r\n"),
            (b"SALES_SYNC=on\nA=1\n", b"SALES_SYNC=off\r\nA=1\n"),
            (b"\xef\xbb\xbfSALES_SYNC=on\r\nsales_sync = dryrun\r\nA=1\r\n", b"\xef\xbb\xbfSALES_SYNC=off\r\nA=1\r\n"),
            (b"#SALES_SYNC=on\r\n", b"#SALES_SYNC=on\r\nSALES_SYNC=off\r\n"),
        )
        for before, after in cases:
            with open(path, "wb") as handle:
                handle.write(before)
            remote_agent.write_env_settings(path, {"SALES_SYNC": "off"})
            with open(path, "rb") as handle:
                self.assertEqual(handle.read(), after, before)

    def test_every_setting_the_agent_may_change_is_one_the_feeder_reads(self):
        source = "".join(open(os.path.join(ROOT, name), encoding="utf-8").read() for name in ("sales_sync.py", "config.py", "feeder.py"))
        for key in remote_agent.SETTINGS:
            self.assertIn('"%s"' % key, source)


class StatusReport(unittest.TestCase):
    def test_the_header_is_small_ascii_and_holds_only_known_keys(self):
        folder = tempfile.mkdtemp(prefix="status_"); self.addCleanup(shutil.rmtree, folder)
        os.makedirs(os.path.join(folder, "data")); os.makedirs(os.path.join(folder, "logs"))
        os.makedirs(os.path.join(folder, ".git", "refs", "heads"))
        open(os.path.join(folder, ".git", "HEAD"), "w").write("ref: refs/heads/main\n")
        open(os.path.join(folder, ".git", "refs", "heads", "main"), "w").write("abcdef0123456789\n")
        open(os.path.join(folder, "logs", "feeder.log"), "w", encoding="utf-8").write(
            "x INFO fine\n2026 WARNING [feeder] Tally slow ₹" + "z" * 900 + "\nx INFO fine\n")
        json.dump({"result": "ok", "release": 3, "token": "secret", "note": "n" * 999},
                  open(os.path.join(folder, "data", "remote_update_status.json"), "w"))
        text = shop_status.header_value(folder)
        self.assertTrue(text.isascii()); self.assertLessEqual(len(text), shop_status.MAX_HEADER_CHARS)
        self.assertNotIn("secret", text); self.assertNotIn("\n", text)
        report = shop_status.parse_header(text)
        self.assertEqual((report["commit"], report["result"], report["release"], len(report["note"])), ("abcdef0", "ok", 3, 160))
        self.assertIn("Tally slow", report["problem"])
        lines = shop_status.lines_for_page(report, 0)
        self.assertIn("version abcdef0", lines[0]); self.assertIn("release 3 applied OK", lines[1])

    def test_times_are_shown_in_india_time_and_a_silent_agent_is_called_out(self):
        received = 1796128200                                                            # 2026-12-01 12:30:00 UTC
        report = {"result": "ok", "release": 1, "when": "2026-12-01T12:00:00Z", "checked": "2026-12-01T12:25:00Z"}
        lines = shop_status.lines_for_page(report, received)
        self.assertIn("push at 2026-12-01 18:00", lines[0])
        self.assertIn("(2026-12-01 17:30)", lines[1]); self.assertIn("2026-12-01 17:55", lines[2])
        self.assertNotIn("WARNING", " ".join(lines))
        lines = shop_status.lines_for_page(dict(report, checked="2026-12-01T09:00:00Z"), received)
        self.assertIn("WARNING: the shop has not looked for updates for 3 hours", " ".join(lines))

    def test_bad_input_never_raises_and_is_dropped(self):
        for text in (None, "", "not json", "[1]", "{}", '{"release":true}', '{"result":"<script>"}', "x" * 5000):
            self.assertIsNone(shop_status.parse_header(text), text)
        self.assertEqual(shop_status.header_value(os.path.join(tempfile.gettempdir(), "no_such_folder_xyz")), "")


class StatusOnTheWebsite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module, _ = support.bootstrap()

    def setUp(self):
        self.addCleanup(self.remove)
        self.remove()
        self.client = self.module.app.test_client()

    def remove(self):
        if os.path.exists(self.module.SHOP_STATUS_FILE):
            os.remove(self.module.SHOP_STATUS_FILE)

    def push(self, header):
        headers = dict(support.INTAKE_HEADERS)
        if header is not None:
            headers["X-Shop-Status"] = header
        return self.client.post("/admin/intake/sync_data", json=support.PAYLOAD, headers=headers)

    def shop_lines(self):
        admin = self.module.app.test_client()
        with admin.session_transaction() as session:
            session["user"] = support._state["users"]["admin"]
        return self.module._shop_status_lines()

    def test_a_report_with_an_accepted_push_is_shown_and_a_bad_one_changes_nothing(self):
        self.assertEqual(self.push(None).status_code, 200)
        self.assertEqual(self.shop_lines(), [])
        self.assertEqual(self.push('{"commit":"abc1234","result":"failed","release":2,"note":"pip"}').status_code, 200)
        lines = self.shop_lines()
        self.assertIn("version abc1234", lines[0]); self.assertIn("release 2 FAILED", lines[1])
        self.assertEqual(self.push("{broken").status_code, 200)
        self.assertEqual(self.shop_lines(), lines)

    def test_a_report_without_the_intake_token_is_ignored(self):
        response = self.client.post("/admin/intake/sync_data", json=support.PAYLOAD,
                                    headers={"X-Intake-Token": "wrong", "X-Shop-Status": '{"commit":"evil"}'})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.shop_lines(), [])


@unittest.skipUnless(USABLE, "needs Windows, git and a venv to junction")
class Shop(unittest.TestCase):
    """A shop PC that already runs the current code, and an origin that signed releases are pushed to."""
    build = bat.ShopUpdateBat.build
    cleanup = bat.ShopUpdateBat.cleanup
    read = bat.ShopUpdateBat.read
    calls = bat.ShopUpdateBat.calls
    env_bytes = bat.ShopUpdateBat.env_bytes
    start_old_feeder = bat.ShopUpdateBat.start_old_feeder

    @classmethod
    def setUpClass(cls):
        bat.ShopUpdateBat.setUpClass.__func__(cls)
        cls.keys = tempfile.mkdtemp(prefix="shopkeys_")
        cls.owner, cls.stranger = make_key(cls.keys, "owner"), make_key(cls.keys, "stranger")

    @classmethod
    def tearDownClass(cls):
        bat.ShopUpdateBat.tearDownClass.__func__(cls)
        shutil.rmtree(cls.keys, ignore_errors=True)

    def shop(self, **options):
        s = self.build(**options)
        bat.git(s["shop"], "reset", "-q", "--hard", s["new"])
        s["seed"] = os.path.join(s["root"], "seed")
        s["origin"] = os.path.join(s["root"], "origin.git")
        s["home"] = os.path.join(s["shop"], "remote_update")
        agent = remote_agent.write_home(s["shop"], s["home"], open(self.owner + ".pub").read(), GIT,
                                        remote_agent.find_ssh_keygen(GIT), "TallyFeeder", s["env"]["SHOP_UPDATE_SCHTASKS"])
        agent.config.update(wait_seconds=60, stop_seconds=15)
        remote_agent.write_json(os.path.join(s["home"], "config.json"), agent.config)
        patcher = mock.patch.dict(os.environ, s["env"], clear=True); patcher.start(); self.addCleanup(patcher.stop)
        return s

    def commit(self, s, name, text, mode="w"):
        with open(os.path.join(s["seed"], name), mode) as handle:
            handle.write(text)
        bat.git(s["seed"], "add", "-A"); bat.git(s["seed"], "commit", "-q", "-m", "change " + name)
        bat.git(s["seed"], "push", "-q", s["origin"], "main")
        return bat.git(s["seed"], "rev-parse", "HEAD")

    def sign(self, s, number, message="", key=None, commit="HEAD"):
        name = "shop-release-%d" % number
        bat.git(s["seed"], "-c", "gpg.format=ssh", "-c", "gpg.ssh.program=" + remote_agent.find_ssh_keygen(GIT),
                "-c", "user.signingkey=" + (key or self.owner).replace("\\", "/"), "tag", "-s", "-m",
                "note: test\n" + message, name, commit)
        bat.git(s["seed"], "push", "-q", s["origin"], "refs/tags/" + name)

    def head(self, s):
        return bat.git(s["shop"], "rev-parse", "HEAD")

    def check(self, s):
        agent = remote_agent.Agent(s["home"])
        agent.check()
        status = json.load(open(os.path.join(s["shop"], "data", "remote_update_status.json")))
        for text in (self.read(s, "remote_update", "agent.log"), json.dumps(status)):
            self.assertNotIn(bat.TOKEN, text, "the sync token must never be written to the log or the status")
        return agent, status

    def feeder_pushing(self, s):
        end = time.time() + 30
        while time.time() < end and "Cloud sync push succeeded" not in self.read(s, "logs", "feeder.log"):
            time.sleep(0.5)
        return "Cloud sync push succeeded" in self.read(s, "logs", "feeder.log")


class Applying(Shop):
    def test_a_signed_release_updates_code_and_settings_once_and_the_push_reports_it(self):
        s = self.shop()
        target = self.commit(s, "NEW_FILE.txt", "new\n")
        self.sign(s, 1, "set SALES_SYNC=off\n")
        agent, status = self.check(s)
        self.assertEqual((status["result"], status["release"]), ("ok", 1), self.read(s, "remote_update", "agent.log"))
        self.assertEqual(self.head(s), target)
        self.assertIn("SALES_SYNC=off", self.env_bytes(s).decode())
        self.assertIn("Signing key OK (release 1 verified)", status["key"])
        # the next push after the status was written carries it to the website
        count = len(s["rig"].push_headers)
        end = time.time() + 30
        while time.time() < end and not any('"result":"ok"' in h.get("X-Shop-Status", "") for h in s["rig"].push_headers[count:]):
            time.sleep(0.5)
        report = shop_status.parse_header(s["rig"].push_headers[-1].get("X-Shop-Status", ""))
        self.assertEqual((report["result"], report["release"], report["commit"]), ("ok", 1, target[:7]))
        ends = self.calls(s).count("/End")
        self.check(s)
        self.assertEqual(self.calls(s).count("/End"), ends, "the same release is never applied twice")

    def test_a_restart_release_on_the_same_code_restarts_the_feeder_as_run_by_the_task(self):
        s = self.shop(); self.start_old_feeder_new_code(s)
        self.sign(s, 1, "restart\n")
        code = subprocess.run([sys.executable, os.path.join(s["home"], "agent.py")], cwd=s["shop"], capture_output=True,
                              text=True, timeout=300)
        self.assertEqual(code.returncode, 0, code.stdout + code.stderr)
        state = json.load(open(os.path.join(s["home"], "state.json")))
        self.assertEqual((state["last_release"], state["last_event"]["result"]), (1, "ok"), code.stdout)
        self.assertEqual(self.head(s), s["new"])
        self.assertIn("/DISABLE", self.calls(s)); self.assertIn("/ENABLE", self.calls(s))

    def start_old_feeder_new_code(self, s):
        subprocess.run([s["env"]["SHOP_UPDATE_SCHTASKS"], "/Run", "/TN", "TallyFeeder"], check=True)
        self.assertTrue(self.feeder_pushing(s))

    def check_rolled_back(self, s, sabotage_file, text, mode, reason):
        env_before = self.env_bytes(s)
        with open(os.path.join(s["shop"], "feeder.py"), "a") as handle:
            handle.write("\n# edited on the shop PC\n")
        self.commit(s, sabotage_file, text, mode)
        self.sign(s, 1, "set SALES_SYNC=off\n")
        agent, status = self.check(s)
        self.assertEqual(status["result"], "failed", self.read(s, "remote_update", "agent.log"))
        self.assertIn(reason, status["note"])
        self.assertIn("the previous version was restored", status["note"])
        self.assertEqual(self.head(s), s["new"])
        self.assertEqual(self.env_bytes(s), env_before)
        self.assertIn("# edited on the shop PC", self.read(s, "feeder.py"))
        self.assertEqual((agent.state["last_release"], agent.state["in_progress"]), (1, None))
        self.assertTrue(self.feeder_pushing(s), "the old feeder runs again")

    def test_a_failed_package_install_is_rolled_back(self):
        s = self.shop()
        self.check_rolled_back(s, "requirements-feeder.txt", "no-such-package-zz==9.9.9\n", "a", "pip could not install")

    def test_a_web_app_that_is_no_longer_blocked_is_rolled_back(self):
        s = self.shop()
        self.check_rolled_back(s, "serve.py", "print('web app running')\n", "w", "safety guard")

    def test_a_feeder_that_never_pushes_is_rolled_back(self):
        s = self.shop()
        self.commit(s, "feeder.py", "import time\nif __name__ == '__main__':\n    time.sleep(3600)\n")
        config = json.load(open(os.path.join(s["home"], "config.json")))
        config["wait_seconds"] = 8
        remote_agent.write_json(os.path.join(s["home"], "config.json"), config)
        self.sign(s, 1)
        _, status = self.check(s)
        self.assertIn("did not push", status["note"])
        self.assertEqual(self.head(s), s["new"])

    def test_an_interrupted_update_is_undone_on_the_next_check(self):
        s = self.shop()
        target = self.commit(s, "NEW_FILE.txt", "new\n")
        self.sign(s, 1, "set SALES_SYNC=off\n")
        agent = remote_agent.Agent(s["home"])
        agent.fetch()
        with mock.patch.object(agent, "start_feeder", side_effect=KeyboardInterrupt):     # "power cut" before the restart
            with self.assertRaises(KeyboardInterrupt):
                agent.apply(1, target, remote_agent.parse_instructions("set SALES_SYNC=off"))
        self.assertEqual(self.head(s), target)
        open(os.path.join(s["shop"], ".git", "index.lock"), "w").close()                  # git was cut off too
        agent, status = self.check(s)
        self.assertIn("interrupted", status["note"])
        self.assertEqual(self.head(s), s["new"])
        self.assertNotIn("SALES_SYNC", self.env_bytes(s).decode())
        self.assertTrue(self.feeder_pushing(s))

    def test_the_agent_replaces_itself_only_with_a_copy_that_passes_its_selftest(self):
        s = self.shop()
        source = os.path.join("tools", "shop", "remote_agent.py")
        installed = os.path.join(s["home"], "agent.py")
        original = open(installed, "rb").read()
        self.commit(s, source, "\nthis is not python (\n", "a")
        self.sign(s, 1)
        _, status = self.check(s)
        self.assertEqual(status["result"], "ok", self.read(s, "remote_update", "agent.log"))
        self.assertEqual(open(installed, "rb").read(), original, "a broken agent is never installed")
        good = original.replace(b"AGENT_VERSION = 1\n", b"AGENT_VERSION = 1  # newer\n").replace(b"AGENT_VERSION = 1\r\n", b"AGENT_VERSION = 1  # newer\r\n")
        self.assertNotEqual(good, original)
        open(os.path.join(s["seed"], source), "wb").write(good)
        self.commit(s, "OTHER.txt", "x\n")
        self.sign(s, 2)
        self.check(s)
        self.assertIn(b"# newer", open(installed, "rb").read(), self.read(s, "remote_update", "agent.log"))


class Refusing(Shop):
    def refused(self, s, expect_result, note=None):
        with mock.patch.object(remote_agent.Agent, "apply") as apply:
            agent, status = self.check(s)
        apply.assert_not_called()
        self.assertEqual(status.get("result"), expect_result, status)
        if note:
            self.assertIn(note, status["note"])
        self.assertEqual(self.head(s), s["new"])
        self.assertNotIn("/End", self.calls(s))
        return agent, status

    def test_unsigned_wrong_key_renamed_and_lightweight_tags_are_all_refused(self):
        s = self.shop()
        self.sign(s, 1, "restart\n")
        agent = remote_agent.Agent(s["home"]); agent.state["last_release"] = 1; agent.save_state()
        genuine_old = bat.git(s["seed"], "rev-parse", "refs/tags/shop-release-1")
        bat.git(s["seed"], "tag", "-a", "-m", "restart", "shop-release-2")                      # unsigned
        self.sign(s, 3, "restart\n", key=self.stranger)                                         # someone else's key
        bat.git(s["seed"], "tag", "shop-release-4")                                             # lightweight
        bat.git(s["seed"], "push", "-q", s["origin"], "refs/tags/shop-release-2", "refs/tags/shop-release-4",
                genuine_old + ":refs/tags/shop-release-5")                                      # replay under a new number
        agent, _ = self.refused(s, "rejected")
        self.assertEqual(agent.state["last_release"], 1, "a forged number must not lock real releases out")
        self.assertEqual(len(agent.state["rejected"]), 4)
        fetched = agent.releases()
        for number, why in ((2, "SSH key"), (3, "owner's key"), (4, "not a signed tag"), (5, "does not match")):
            with self.subTest(number), self.assertRaisesRegex(remote_agent.Rejected, why):
                agent.verify(number, fetched[number])
        agent.verify(1, fetched[1])

    def test_a_genuine_release_still_works_after_forged_ones(self):
        s = self.shop()
        self.sign(s, 7, "restart\n", key=self.stranger)
        self.sign(s, 8, "restart\n")
        with mock.patch.object(remote_agent.Agent, "apply") as apply:
            self.check(s)
        self.assertEqual(apply.call_args[0][0], 8)

    def test_releases_run_oldest_first_one_per_check_and_old_numbers_never_again(self):
        s = self.shop()
        self.sign(s, 2, "restart\n"); self.sign(s, 3, "restart\n")
        applied = []

        def fake_apply(agent, number, commit, wanted):
            applied.append(number); agent.finish(number, "ok", "")
        with mock.patch.object(remote_agent.Agent, "apply", fake_apply):
            for _ in range(4):
                self.check(s)
            self.sign(s, 1, "restart\n")
            self.check(s)
        self.assertEqual(applied, [2, 3])

    def test_a_forbidden_instruction_in_a_genuine_release_changes_nothing(self):
        s = self.shop()
        before = self.env_bytes(s)
        self.sign(s, 1, "set CLOUD_SYNC_URL=http://elsewhere\n")
        self.refused(s, "failed", "may not be changed remotely")
        self.assertEqual(self.env_bytes(s), before)

    def test_it_waits_while_tally_is_closed_or_the_task_is_off_and_keeps_the_release(self):
        s = self.shop(tally_down=True)
        self.sign(s, 1, "restart\n")
        agent, _ = self.refused(s, "waiting", "Tally is not open")
        self.assertEqual(agent.state["last_release"], 0)
        with mock.patch.object(remote_agent.Agent, "feeder_disabled", return_value=True):
            self.refused(s, "waiting", "switched off")

    def test_a_switched_off_feeder_task_is_recognised_from_its_xml(self):
        s = self.shop()
        agent = remote_agent.Agent(s["home"])
        on = "<Task><Triggers><X><Enabled>false</Enabled></X></Triggers><Settings><Enabled>true</Enabled></Settings></Task>"
        off = "<Task><Settings><A>1</A><Enabled>false</Enabled></Settings></Task>"
        for xml, expected in ((on, False), (off, True)):
            with mock.patch.object(agent, "schtasks", return_value=(0, xml, "")):
                self.assertEqual(agent.feeder_disabled(), expected)

    def test_no_internet_is_reported_and_nothing_happens(self):
        s = self.shop()
        bat.git(s["shop"], "remote", "set-url", "origin", os.path.join(s["root"], "gone.git"))
        with mock.patch.object(remote_agent.Agent, "apply") as apply:
            _, status = self.check(s)
        apply.assert_not_called()
        self.assertIn("Could not reach GitHub", status["key"])


class Installing(Shop):
    def run_install(self, s, answer="YES"):
        shutil.rmtree(s["home"])
        shutil.copyfile(self.owner + ".pub", os.path.join(s["shop"], "tools", "shop", "shop_owner.pub"))
        said = []

        def fake_powershell(script, **env):
            if script == remote_agent.REGISTER_TASK_PS:
                self.assertEqual((env["TU_FEEDER_TASK"], env["TU_TASK"]), ("TallyFeeder", "TallyRemoteUpdate"))
                time.sleep(1.1)                                 # status times have one-second resolution
                remote_agent.Agent(s["home"]).check()           # what the new scheduled task would do
                return 0, "PC\\owner (Interactive)", ""
            return 0, "", ""
        with mock.patch.object(remote_agent, "powershell", fake_powershell):
            remote_agent.install(s["shop"], ask=lambda prompt: answer, say=said.append,
                                 schtasks=s["env"]["SHOP_UPDATE_SCHTASKS"], test_seconds=20)
        return "\n".join(said)

    def test_install_pins_the_key_marks_old_releases_done_and_tests_itself(self):
        s = self.shop()
        self.sign(s, 1, "restart\n")
        said = self.run_install(s)
        self.assertIn("PASS", said)
        self.assertIn(remote_agent.fingerprint_of(remote_agent.find_ssh_keygen(GIT), self.owner + ".pub"), said)
        agent = remote_agent.Agent(s["home"])
        self.assertEqual(agent.state["last_release"], 1)
        self.assertNotIn("/End", self.calls(s), "installing must not restart the feeder")

    def test_a_former_github_address_is_replaced_and_any_other_is_left_alone(self):
        s = self.shop()
        agent = remote_agent.Agent(s["home"])
        local = bat.git(s["shop"], "remote", "get-url", "origin")
        self.assertIsNone(agent.use_current_address())
        self.assertEqual(bat.git(s["shop"], "remote", "get-url", "origin"), local)
        for former in ("https://github.com/idris900323/tally-stock-viewer.git", "https://x@GitHub.com/idris900323/tally-stock-viewer"):
            bat.git(s["shop"], "remote", "set-url", "origin", former)
            current = agent.use_current_address()
            self.assertEqual(current, "https://github.com/idris-botics/" + former.rsplit("/", 1)[1])
            self.assertEqual(bat.git(s["shop"], "remote", "get-url", "origin"), current)
        for other in ("https://github.com/someone/tally-stock-viewer.git", "https://github.com/idris900323/other.git",
                      "https://github.com.example.invalid/idris900323/tally-stock-viewer.git"):
            bat.git(s["shop"], "remote", "set-url", "origin", other)
            self.assertIsNone(agent.use_current_address(), other)

    def test_an_unconfirmed_fingerprint_installs_nothing(self):
        s = self.shop()
        self.sign(s, 1)
        with self.assertRaisesRegex(remote_agent.UpdateError, "fingerprint was not confirmed"):
            self.run_install(s, answer="no")
        self.assertFalse(os.path.exists(s["home"]))

    def test_install_refuses_when_no_release_matches_the_key(self):
        s = self.shop()
        self.sign(s, 1, key=self.stranger)
        with self.assertRaisesRegex(remote_agent.UpdateError, "no release signed with this key"):
            self.run_install(s)


@unittest.skipUnless(USABLE, "needs Windows and git")
class ReleaseTool(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="release_"); self.addCleanup(shutil.rmtree, self.root, True)
        self.origin, self.laptop = os.path.join(self.root, "origin.git"), os.path.join(self.root, "laptop")
        bat.git(self.root, "init", "-q", "--bare", "-b", "main", self.origin)
        bat.git(self.root, "clone", "-q", self.origin, self.laptop)
        os.makedirs(os.path.join(self.laptop, "tools", "shop"))
        self.old = self.commit("old.txt", "before remote updates")
        for name in shop_release.NEEDED_FILES:
            open(os.path.join(self.laptop, *name.split("/")), "w").write("x\n")
        self.published = self.commit("new.txt", "with remote updates")
        bat.git(self.laptop, "config", "user.name", "t"); bat.git(self.laptop, "config", "user.email", "t@example.invalid")
        key = make_key(self.root, "owner")
        public = os.path.join(self.laptop, "tools", "shop", "shop_owner.pub")
        shutil.copyfile(key + ".pub", public)
        for patcher in (mock.patch.object(shop_release, "ROOT", self.laptop), mock.patch.object(shop_release, "PUBLIC_KEY", public),
                        mock.patch.dict(os.environ, {"SHOP_RELEASE_KEY": key})):
            patcher.start(); self.addCleanup(patcher.stop)

    def commit(self, name, message, push=True):
        open(os.path.join(self.laptop, name), "w").write(message)
        bat.git(self.laptop, "add", "-A"); bat.git(self.laptop, "commit", "-q", "-m", message)
        if push:
            bat.git(self.laptop, "push", "-q", "origin", "main")
        return bat.git(self.laptop, "rev-parse", "HEAD")

    def test_releases_are_numbered_signed_and_sent(self):
        self.assertEqual(shop_release.main(["new", "--yes"]), 0)
        self.assertEqual(shop_release.main(["new", "--yes", "--restart", "--set", "SALES_SYNC=off"]), 0)
        self.assertEqual(shop_release.remote_releases(), {1: self.published, 2: self.published})
        text = bat.git(self.origin, "cat-file", "tag", "shop-release-2")
        self.assertIn("set SALES_SYNC=off", text); self.assertIn("BEGIN SSH SIGNATURE", text)

    def test_unpublished_too_old_and_forbidden_releases_are_not_sent(self):
        local_only = self.commit("secret.txt", "not pushed", push=False)
        for arguments in (["new", "--yes", "--commit", local_only], ["new", "--yes", "--commit", self.old],
                          ["new", "--yes", "--set", "CLOUD_SYNC_TOKEN=x"]):
            self.assertEqual(shop_release.main(arguments), 1, arguments)
        self.assertEqual(shop_release.remote_releases(), {})

    def test_a_key_that_does_not_match_the_published_one_sends_nothing(self):
        with mock.patch.dict(os.environ, {"SHOP_RELEASE_KEY": make_key(self.root, "other")}):
            self.assertEqual(shop_release.main(["new", "--yes"]), 1)
        self.assertEqual(shop_release.remote_releases(), {})
        self.assertEqual(bat.git(self.laptop, "tag", "-l"), "")


if __name__ == "__main__":
    unittest.main()
