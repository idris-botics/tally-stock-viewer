"""Shop PC remote update agent (docs/REMOTE_UPDATE.md). Standard library only.

A scheduled task runs this every 10 minutes. It asks GitHub for tags called shop-release-N and acts on one only if
  * the tag is signed with the ONE SSH key pinned on this PC at install time (its private half stays with the owner),
  * the number inside the signed tag matches its name and is higher than the last release handled (no replays),
  * every instruction in it is on the short list below. There is no "run this command" instruction.
The PC opens no port and accepts no incoming connection. A GitHub account or website that someone else got into cannot
make this PC run anything through this agent, because neither holds the signing key.

A release moves the feeder to the signed commit and can restart it, change a few settings and ask for the sales history.
If anything fails, the previous code and .env are put back and the old feeder is restarted. A power cut in the middle is
put right on the next run. The installed copy lives in <feeder folder>\\remote_update\\agent.py, outside the checkout, and
replaces itself only after a successful release, with a version that passes its own --selftest.

    python tools\\shop\\remote_agent.py --install     once, at the shop (INSTALL_REMOTE_UPDATE.bat does this)
    python remote_update\\agent.py                    one check (what the scheduled task does)
    python remote_update\\agent.py --status           what it last did
"""
import argparse
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit

AGENT_VERSION = 1
SIGNER = "shop-owner"
TAG_PREFIX = "shop-release-"
LOCAL_REFS = "refs/shop-releases/"
FETCH_SPEC = "+refs/tags/%s*:%s%s*" % (TAG_PREFIX, LOCAL_REFS, TAG_PREFIX)
AGENT_TASK = "TallyRemoteUpdate"
REPO_OWNER = "idris-botics"
FORMER_ADDRESS = re.compile(r"(?i)^https://(?:[^/@]+@)?github\.com/idris900323/(tally-stock-viewer(?:\.git)?/?)$")
SSH_SIGNATURE = "-----BEGIN SSH SIGNATURE-----"
# The only .env settings a release may change. Never the token, the website address, Tally's address or MACHINE_ROLE.
SETTINGS = {
    "SALES_SYNC": r"on|off|dryrun",
    "SALES_BACKFILL": r"on|off",
    "SALES_BACKFILL_DAYS": r"[1-9]\d{0,2}",
    "SALES_INCREMENTAL_MINUTES": r"[1-9]\d{0,3}",
    "SALES_NIGHTLY_HOUR": r"\d|1\d|2[0-3]",
    "SALES_SHOP_HOURS": r"|([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d",
    "TALLY_EXPORT_INTERVAL": r"[6-9]\d|[1-9]\d{2,3}",
    "FEEDER_FULL_REFRESH_HOURS": r"[1-9]|1\d|2[0-4]",
}
PASS_MARKERS = ("machine role=feeder", "reason=startup", "Cloud sync push succeeded")
KEEP_BACKUPS = 5
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class Rejected(Exception):
    """A release that is not genuinely signed by the owner: ignored completely."""


class UpdateError(Exception):
    """A step of an update failed; the message is safe to show on the website."""


def utc_text():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_instructions(message):
    """{"restart": bool, "backfill_now": bool, "set": {KEY: VALUE}} from a release's signed text. ValueError for any line
    that is not a known instruction: a release is applied completely or not at all."""
    wanted = {"restart": False, "backfill_now": False, "set": {}}
    for raw in message.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("note:"):
            continue
        if line == "restart":
            wanted["restart"] = True
        elif line == "backfill-now":
            wanted["backfill_now"] = True
        elif line.startswith("set ") and "=" in line:
            key, _, value = line[4:].partition("=")
            key, value = key.strip(), value.strip()
            if key not in SETTINGS:
                raise ValueError("setting %s may not be changed remotely" % key[:40])
            if not re.fullmatch("(?:%s)" % SETTINGS[key], value):
                raise ValueError("bad value for %s" % key)
            wanted["set"][key] = value
        else:
            raise ValueError("unknown instruction: %s" % line[:60])
    return wanted


def read_env(path):
    values = {}
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, _, value = line.partition("=")
                    values[key.strip().upper()] = value.strip().strip("\"'")
    except OSError:
        pass
    return values


def write_env_settings(path, settings):
    """Changes only the given lines of .env (adds missing ones); every other byte stays as it was."""
    with open(path, "rb") as handle:
        data = handle.read()
    lines = data.splitlines(True)
    for key, value in settings.items():
        pattern = re.compile(rb"^(\xef\xbb\xbf)?\s*(export\s+)?" + key.encode() + rb"\s*=", re.IGNORECASE)
        new_line = ("%s=%s\r\n" % (key, value)).encode()
        found = [i for i, line in enumerate(lines) if pattern.match(line)]
        if found:
            bom = b"\xef\xbb\xbf" if lines[found[0]].startswith(b"\xef\xbb\xbf") else b""
            lines[found[0]] = bom + new_line
            for i in reversed(found[1:]):
                del lines[i]
        else:
            if lines and not lines[-1].endswith((b"\n", b"\r")):
                lines[-1] += b"\r\n"
            lines.append(new_line)
    temp = path + ".tmp"
    with open(temp, "wb") as handle:
        handle.write(b"".join(lines))
    os.replace(temp, path)


def write_json(path, data):
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=1)
        handle.flush()
        os.fsync(handle.fileno())
    for attempt in range(10):
        try:
            os.replace(temp, path)
            return
        except PermissionError:                      # the feeder is reading it this instant
            time.sleep(0.1 * (attempt + 1))
    os.replace(temp, path)


def run(command, cwd=None, timeout=120, env=None):
    """(exit code, stdout, stderr). Never opens a window, never waits for typing; a command that hangs is killed with
    everything it started."""
    try:
        process = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, creationflags=NO_WINDOW)
    except OSError as exc:
        return 127, "", "could not start %s (%s)" % (os.path.basename(command[0]), type(exc).__name__)
    try:
        out, err = process.communicate(timeout=timeout)
        code = process.returncode
    except subprocess.TimeoutExpired:
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True, creationflags=NO_WINDOW)
        process.kill()
        out, err = process.communicate()
        code = -1
    return code, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


class Agent:
    def __init__(self, home):
        self.home = os.path.abspath(home)
        with open(os.path.join(self.home, "config.json"), encoding="utf-8") as handle:
            self.config = json.load(handle)
        self.folder = self.config["folder"]
        self.signers = os.path.join(self.home, "allowed_signers")
        self.state_path = os.path.join(self.home, "state.json")
        self.status_path = os.path.join(self.folder, "data", "remote_update_status.json")
        self.state = {"last_release": 0, "in_progress": None, "last_event": {}, "rejected": []}
        try:
            with open(self.state_path, encoding="utf-8") as handle:
                self.state.update(json.load(handle))
        except FileNotFoundError:
            pass
        # A damaged state file raises on purpose: starting from 0 would replay old releases.

    # ------------------------------------------------------------------ small helpers
    def log(self, message):
        line = "%s %s" % (utc_text(), message)
        path = os.path.join(self.home, "agent.log")
        try:
            if os.path.exists(path) and os.path.getsize(path) > 1000000:
                os.replace(path, path + ".1")
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            pass
        if sys.stdout:
            try:
                print(line, flush=True)
            except (OSError, UnicodeError):
                pass

    def save_state(self):
        write_json(self.state_path, self.state)

    def event(self, result, release, note=""):
        previous = self.state["last_event"]
        if (previous.get("result"), previous.get("release"), previous.get("note", "")) != (result, release, note):
            self.state["last_event"] = {"result": result, "release": release, "note": note, "when": utc_text()}
            self.log("release %s: %s %s" % (release, result, note))
        self.save_state()

    def heartbeat(self, key_note):
        report = dict(self.state["last_event"], agent=AGENT_VERSION, checked=utc_text(), key=key_note)
        try:
            os.makedirs(os.path.dirname(self.status_path), exist_ok=True)
            write_json(self.status_path, report)
        except OSError as exc:
            self.log("could not write the status file (%s)" % type(exc).__name__)

    def git(self, *args, timeout=120, extra=()):
        command = [self.config["git"], "-c", "safe.directory=" + self.folder.replace("\\", "/"), "-c", "credential.helper="]
        for setting in extra:
            command += ["-c", setting]
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
        return run(command + list(args), cwd=self.folder, timeout=timeout, env=env)

    def must_git(self, *args, why, **options):
        code, out, err = self.git(*args, **options)
        if code != 0:
            self.log("git %s failed: %s" % (args[0], err.strip()[-400:]))
            raise UpdateError(why)
        return out.strip()

    # ------------------------------------------------------------------ releases
    def use_current_address(self):
        """The repository's GitHub address changed: store the current one instead of relying on GitHub to redirect.
        Returns the new address, or None when there was nothing to change."""
        url = self.must_git("remote", "get-url", "origin", why="this git checkout has no remote called origin")
        match = FORMER_ADDRESS.match(url)
        if not match:
            return None
        current = "https://github.com/%s/%s" % (REPO_OWNER, match.group(1))
        self.must_git("remote", "set-url", "origin", current, why="could not change the GitHub address")
        return current

    def fetch(self):
        code, _, err = self.git("fetch", "--quiet", "--no-tags", "--prune", "origin", FETCH_SPEC, timeout=300)
        if code != 0:
            self.log("could not fetch from GitHub: %s" % err.strip()[-300:])
        return code == 0

    def releases(self):
        """{number: object id} of the fetched release tags."""
        code, out, _ = self.git("for-each-ref", "--format=%(refname) %(objectname)", LOCAL_REFS)
        found = {}
        for line in out.splitlines() if code == 0 else []:
            name, _, object_id = line.partition(" ")
            match = re.fullmatch(re.escape(LOCAL_REFS + TAG_PREFIX) + r"([1-9]\d{0,8})", name)
            if match:
                found[int(match.group(1))] = object_id.strip()
        return found

    def verify(self, number, object_id):
        """(commit id, signed message) of a genuine release, else Rejected. Everything is read from the one object id."""
        code, kind, _ = self.git("cat-file", "-t", object_id)
        if code != 0 or kind.strip() != "tag":
            raise Rejected("not a signed tag")
        code, text, _ = self.git("cat-file", "tag", object_id)
        if code != 0:
            raise Rejected("unreadable tag")
        head, _, body = text.partition("\n\n")
        headers = dict(line.split(" ", 1) for line in head.splitlines() if " " in line)
        if SSH_SIGNATURE not in body or "-----BEGIN PGP" in text or "-----BEGIN SIGNED MESSAGE" in text:
            raise Rejected("not signed with an SSH key")
        if headers.get("type") != "commit" or not re.fullmatch(r"[0-9a-f]{40,64}", headers.get("object", "")):
            raise Rejected("does not point at a commit")
        if headers.get("tag") != "%s%d" % (TAG_PREFIX, number):
            raise Rejected("the signed number does not match the tag name")
        extra = ["gpg.format=ssh", "gpg.ssh.allowedSignersFile=" + self.signers.replace("\\", "/"),
                 "gpg.program=disabled-on-purpose", "gpg.x509.program=disabled-on-purpose",
                 "gpg.ssh.program=" + (self.config.get("ssh_keygen") or "ssh-keygen")]
        code, out, err = self.git("verify-tag", object_id, extra=extra)
        if code != 0 or ('Good "git" signature for %s with ' % SIGNER) not in out + err:
            self.log("signature check failed: %s" % err.strip()[-300:])
            raise Rejected("the signature is not from the owner's key")
        return headers["object"], body.split(SSH_SIGNATURE)[0]

    def newest_verified(self, releases):
        for number in sorted(releases, reverse=True):
            if releases[number] in self.state["rejected"]:
                continue
            try:
                self.verify(number, releases[number])
                return number
            except Rejected:
                continue
        return None

    # ------------------------------------------------------------------ the feeder task
    def schtasks(self, *args):
        return run([self.config["schtasks"]] + list(args), cwd=self.folder, timeout=60)

    def feeder_disabled(self):
        code, out, _ = self.schtasks("/Query", "/TN", self.config["task"], "/XML")
        settings = re.search(r"<Settings>.*?</Settings>", out.replace("\0", ""), re.DOTALL)
        return code == 0 and bool(settings) and "<Enabled>false</Enabled>" in settings.group(0)

    def stop_feeder(self, label):
        """Switches the task off (its 5-minute safety trigger must not restart it half-way), stops it and moves the log
        aside. A log that cannot be moved means a feeder is still running."""
        self.schtasks("/Change", "/TN", self.config["task"], "/DISABLE")
        self.schtasks("/End", "/TN", self.config["task"])
        log_path = os.path.join(self.folder, "logs", "feeder.log")
        deadline = time.time() + self.config.get("stop_seconds", 30)
        while os.path.exists(log_path):
            try:
                os.replace(log_path, log_path + ".before_" + label)
            except OSError:
                if time.time() >= deadline:
                    raise UpdateError("the old feeder did not stop")
                time.sleep(1)

    def start_feeder(self):
        self.schtasks("/Change", "/TN", self.config["task"], "/ENABLE")
        return self.schtasks("/Run", "/TN", self.config["task"])[0] == 0

    def wait_for_push(self):
        log_path = os.path.join(self.folder, "logs", "feeder.log")
        deadline = time.time() + self.config.get("wait_seconds", 300)
        while True:
            try:
                with open(log_path, encoding="utf-8", errors="replace") as handle:
                    text = handle.read()
            except OSError:
                text = ""
            if all(marker in text for marker in PASS_MARKERS):
                return True
            if time.time() >= deadline:
                return False
            time.sleep(2)

    # ------------------------------------------------------------------ applying a release
    def not_ready(self):
        """Why this is a bad moment (the release is kept and tried again), or None. Updating while Tally or the website is
        down would look like a failed update."""
        if self.feeder_disabled():
            return "the feeder task is switched off on the shop PC"
        env = read_env(os.path.join(self.folder, ".env"))
        if env.get("MACHINE_ROLE", "").lower() != "feeder":
            return "this PC's .env does not say MACHINE_ROLE=feeder"
        try:
            tally = urlsplit(env.get("TALLY_URL") or "http://localhost:9000")
            socket.create_connection((tally.hostname, tally.port or 80), timeout=5).close()
        except (OSError, ValueError):
            return "Tally is not open on the shop PC"
        site = urlsplit(env.get("CLOUD_SYNC_URL", ""))
        try:
            urllib.request.urlopen(urlunsplit((site.scheme, site.netloc, "/static/shared.css", "", "")), timeout=30).close()
        except urllib.error.HTTPError as exc:
            if exc.code in (502, 503, 504):
                return "the website is restarting"
        except (OSError, ValueError):
            return "the website cannot be reached from the shop PC"
        return None

    def backup(self, number):
        folder = os.path.join(self.home, "backups", "release-%d-%s" % (number, datetime.now().strftime("%Y%m%d_%H%M%S")))
        os.makedirs(os.path.join(folder, "data"), exist_ok=True)
        shutil.copy2(os.path.join(self.folder, ".env"), os.path.join(folder, ".env"))
        for pattern in ("*.json", "*.db", "*.flag"):                    # top-level files only, never the image folders
            for path in glob.glob(os.path.join(glob.escape(self.folder), "data", pattern)):
                if os.path.isfile(path):
                    shutil.copy2(path, os.path.join(folder, "data"))
        everything = sorted(glob.glob(os.path.join(glob.escape(self.home), "backups", "release-*")), key=os.path.getmtime)
        for old in everything[:-KEEP_BACKUPS]:
            shutil.rmtree(old, ignore_errors=True)
        return folder

    def python(self):
        return os.path.join(self.folder, ".venv", "Scripts", "python.exe")

    def pip_install(self):
        code, out, err = run([self.python(), "-m", "pip", "install", "--disable-pip-version-check", "-r",
                              "requirements-feeder.txt"], cwd=self.folder, timeout=900)
        if code != 0:
            self.log("pip failed: %s" % (out + err).strip()[-600:])
        return code == 0

    def check_program(self):
        if not os.path.exists(os.path.join(self.folder, "machine_role.py")):
            raise UpdateError("the new code has no machine_role.py")
        code, _, err = run([self.python(), "-c", "import feeder"], cwd=self.folder, timeout=180,
                           env=dict(os.environ, LOG_FILE="logs/import_check.log"))
        if code != 0:
            self.log("import feeder failed: %s" % err.strip()[-600:])
            raise UpdateError("the new feeder program does not load")
        code = run([self.python(), "serve.py"], cwd=self.folder, timeout=30)[0]
        if code != 3:
            raise UpdateError("the safety guard did not stop the web app (exit %s)" % code)

    def apply(self, number, commit, wanted):
        old = self.must_git("rev-parse", "HEAD", why="cannot read the current commit")
        branch = self.must_git("rev-parse", "--abbrev-ref", "HEAD", why="cannot read the current branch")
        journal = {"release": number, "old_commit": old, "old_branch": branch, "backup": self.backup(number),
                   "env_changed": False, "stash": None, "flag_created": False, "requirements_changed": False}
        self.state["in_progress"] = journal                 # written BEFORE each change, so a power cut can be undone
        self.save_state()
        self.log("release %d: updating %s -> %s" % (number, old[:7], commit[:7]))
        try:
            self.stop_feeder("release_%d" % number)
            self.git("update-index", "-q", "--refresh")      # or an unchanged file with a new timestamp looks edited
            if self.git("diff-index", "--quiet", "HEAD", "--")[0] != 0:
                journal["stash"] = "remote-update release %d" % number
                self.save_state()
                self.must_git("stash", "push", "--quiet", "-m", journal["stash"], why="local edits could not be set aside",
                              extra=("user.name=shopupdate", "user.email=shopupdate@example.invalid"))
            if commit != old:
                journal["requirements_changed"] = self.git("diff", "--quiet", old, commit, "--", "requirements-feeder.txt")[0] != 0
                self.save_state()
                self.must_git("checkout", "--quiet", "-B", "main", commit, why="could not switch to the released code")
                if journal["requirements_changed"] and not self.pip_install():
                    raise UpdateError("pip could not install the packages")
            self.check_program()
            env_path = os.path.join(self.folder, ".env")
            changes = dict(wanted["set"])
            if changes:
                journal["env_changed"] = True
                self.save_state()
                write_env_settings(env_path, changes)
            if wanted["backfill_now"]:
                flag = os.path.join(self.folder, "data", "sales_sync_backfill_now.flag")
                journal["flag_created"] = not os.path.exists(flag)
                self.save_state()
                os.makedirs(os.path.dirname(flag), exist_ok=True)
                with open(flag, "w") as handle:
                    handle.write("start\n")
            if not self.start_feeder():
                raise UpdateError("could not start the feeder task")
            if not self.wait_for_push():
                raise UpdateError("the new feeder did not push to the website in time")
        except Exception as exc:
            reason = str(exc) if isinstance(exc, UpdateError) else "unexpected error (%s)" % type(exc).__name__
            if not isinstance(exc, UpdateError):
                self.log("unexpected: %r" % exc)
            self.finish(number, "failed", reason + "; " + self.roll_back(journal))
            return False
        self.finish(number, "ok", "now at %s" % commit[:7])
        self.update_myself()
        return True

    def roll_back(self, journal):
        problems = []
        try:                                  # left by a power cut in the middle of git; only this agent runs git here
            os.remove(os.path.join(self.folder, ".git", "index.lock"))
        except OSError:
            pass
        try:
            self.stop_feeder("rollback_%d" % journal["release"])
        except UpdateError as exc:
            problems.append(str(exc))
        branch = journal["old_branch"]
        target = [journal["old_commit"]] if branch == "HEAD" else ["-B", branch, journal["old_commit"]]
        if self.git("checkout", "--quiet", "--force", *target)[0] != 0:
            problems.append("the previous code could not be put back")
        if journal["stash"]:
            listing = self.git("stash", "list", "--format=%gd %gs")[1]
            for line in listing.splitlines():
                if line.endswith(journal["stash"]):
                    if self.git("stash", "pop", "--quiet", line.split(" ")[0],
                                extra=("user.name=shopupdate", "user.email=shopupdate@example.invalid"))[0] != 0:
                        problems.append("local edits are still in git stash")
                    break
        if journal["env_changed"]:
            try:
                shutil.copy2(os.path.join(journal["backup"], ".env"), os.path.join(self.folder, ".env"))
            except OSError:
                problems.append(".env could not be restored")
        if journal["flag_created"]:
            try:
                os.remove(os.path.join(self.folder, "data", "sales_sync_backfill_now.flag"))
            except OSError:
                pass
        if journal["requirements_changed"] and not self.pip_install():
            problems.append("the old packages could not be reinstalled")
        if not self.start_feeder():
            problems.append("the feeder task could not be restarted")
        if problems:
            return "ROLLBACK PROBLEM: " + ", ".join(problems)
        return "the previous version was restored"

    def finish(self, number, result, note):
        self.state["last_release"] = max(self.state["last_release"], number)
        self.state["in_progress"] = None
        self.event(result, number, note)

    def update_myself(self):
        """After a good release: take its agent, but only if that copy can start and verify a release on this PC."""
        new = os.path.join(self.folder, "tools", "shop", "remote_agent.py")
        mine = os.path.join(self.home, "agent.py")
        try:
            with open(new, "rb") as handle:
                data = handle.read()
            with open(mine, "rb") as handle:
                if handle.read() == data:
                    return
            code, out, err = run([self.python(), new, "--selftest", "--home", self.home], cwd=self.folder, timeout=120)
            if code != 0:
                self.log("kept the old agent: the new one failed its self-test: %s" % (out + err).strip()[-400:])
                return
            with open(mine + ".tmp", "wb") as handle:
                handle.write(data)
            os.replace(mine + ".tmp", mine)
            self.log("the agent updated itself")
        except OSError as exc:
            self.log("kept the old agent (%s)" % type(exc).__name__)

    # ------------------------------------------------------------------ one check
    def check(self):
        journal = self.state["in_progress"]
        if journal:
            self.log("an update was interrupted; putting the previous version back")
            self.finish(journal["release"], "failed", "the update was interrupted; " + self.roll_back(journal))
            self.heartbeat("An interrupted update was undone.")
            return
        if not self.fetch():
            self.heartbeat("Could not reach GitHub on the last check.")
            return
        releases = self.releases()
        for number in sorted(releases):
            object_id = releases[number]
            if number <= self.state["last_release"] or object_id in self.state["rejected"]:
                continue
            try:
                commit, message = self.verify(number, object_id)
            except Rejected as exc:                          # does not move last_release: a forged number locks nothing out
                self.state["rejected"] = (self.state["rejected"] + [object_id])[-50:]
                self.event("rejected", number, str(exc))
                continue
            try:
                wanted = parse_instructions(message)
            except ValueError as exc:
                self.finish(number, "failed", "%s; nothing was changed" % exc)
                break
            reason = self.not_ready()
            if reason:
                self.event("waiting", number, reason)
                break
            try:
                self.apply(number, commit, wanted)
            except Exception as exc:                          # only possible before anything was changed
                if self.state["in_progress"]:
                    raise
                self.log("could not start: %r" % exc)
                self.finish(number, "failed", "the update could not start (%s); nothing was changed" % type(exc).__name__)
            break                                            # one release per check, oldest first
        newest = self.newest_verified(releases)
        self.heartbeat("Signing key OK (release %d verified)." % newest if newest else "No signed release seen yet.")


class OneAtATime:
    def __init__(self, home):
        self.path = os.path.join(home, "lock")

    def __enter__(self):
        import msvcrt
        self.handle = open(self.path, "a+")
        try:
            self.handle.seek(0)
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            self.handle.close()
            return False
        return True

    def __exit__(self, *exc):
        if not self.handle.closed:
            self.handle.close()                               # closing releases the lock


# ---------------------------------------------------------------------- installing (at the shop, once)
POWERSHELL = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe")

FIND_TASK_PS = r"""
$here = $env:TU_FOLDER.TrimEnd('\')
Get-ScheduledTask | Where-Object {
    $hit = $false
    foreach ($a in $_.Actions) {
        $text = "$($a.Execute) $($a.Arguments) $($a.WorkingDirectory)"
        if ($text -like '*feeder*' -and $text.ToLower().Contains($here.ToLower())) { $hit = $true }
    }
    $hit
} | ForEach-Object { $_.TaskName }
"""

# The update task runs as the SAME account as the feeder task, so it can stop and start it and the files it writes stay
# writable by the feeder.
REGISTER_TASK_PS = r"""
$ErrorActionPreference = 'Stop'
$feeder = Get-ScheduledTask -TaskName $env:TU_FEEDER_TASK | Select-Object -First 1
$user = $feeder.Principal.UserId
if (@('SYSTEM', 'S-1-5-18', 'NT AUTHORITY\SYSTEM') -contains $user) {
    $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    $extra = @(New-ScheduledTaskTrigger -AtStartup)
} else {
    if (-not $user) { $user = "$env:USERDOMAIN\$env:USERNAME" }
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel $feeder.Principal.RunLevel
    $extra = @(New-ScheduledTaskTrigger -AtLogOn -User $user)
}
$repeat = New-ScheduledTaskTrigger -Daily -At '00:00'
$repeat.Repetition = (New-ScheduledTaskTrigger -Once -At '00:00' -RepetitionInterval (New-TimeSpan -Minutes 10) -RepetitionDuration (New-TimeSpan -Days 1)).Repetition
$action = New-ScheduledTaskAction -Execute $env:TU_PYTHONW -Argument 'remote_update\agent.py' -WorkingDirectory $env:TU_FOLDER
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 45) -MultipleInstances IgnoreNew -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $env:TU_TASK -Action $action -Trigger (@($repeat) + $extra) -Principal $principal -Settings $settings -Force | Out-Null
Write-Output "$($principal.UserId) ($($principal.LogonType))"
"""


def powershell(script, **env):
    return run([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script], timeout=120,
               env=dict(os.environ, **env))


def find_ssh_keygen(git):
    """Git's own ssh-keygen (Windows' built-in one can be too old to check signatures), whichever git.exe was found."""
    folder = os.path.dirname(git)
    for _ in range(2):                                   # Git\cmd\git.exe, or Git\mingw64\bin\git.exe
        folder = os.path.dirname(folder)
        bundled = os.path.join(folder, "usr", "bin", "ssh-keygen.exe")
        if os.path.isfile(bundled):
            return bundled
    return shutil.which("ssh-keygen")


def fingerprint_of(ssh_keygen, public_key_file):
    code, out, _ = run([ssh_keygen, "-lf", public_key_file])
    parts = out.split()
    return parts[1] if code == 0 and len(parts) > 1 else None


def write_home(folder, home, public_key_text, git, ssh_keygen, task, schtasks):
    """The installed files: the agent copy, the pinned key and the config. Returns the Agent."""
    parts = public_key_text.split()
    if len(parts) < 2 or not parts[0].startswith(("ssh-", "ecdsa-", "sk-")):
        raise UpdateError("shop_owner.pub is not an SSH public key")
    os.makedirs(home, exist_ok=True)
    shutil.copy2(os.path.abspath(__file__), os.path.join(home, "agent.py"))
    with open(os.path.join(home, "allowed_signers"), "w", encoding="ascii", newline="\n") as handle:
        handle.write('%s namespaces="git" %s %s\n' % (SIGNER, parts[0], parts[1]))
    write_json(os.path.join(home, "config.json"), {"folder": folder, "git": git, "ssh_keygen": ssh_keygen, "task": task,
                                                   "schtasks": schtasks})
    return Agent(home)


def install(folder, ask=input, say=print, schtasks=None, test_seconds=180):
    home = os.path.join(folder, "remote_update")
    say("Remote update installer. Feeder folder: %s" % folder)
    for needed, why in ((".git", "this folder is not a git checkout"), (".env", "there is no .env file"),
                        ("feeder.py", "feeder.py is missing"), (os.path.join(".venv", "Scripts", "pythonw.exe"), "the .venv is missing")):
        if not os.path.exists(os.path.join(folder, needed)):
            raise UpdateError(why)
    env = read_env(os.path.join(folder, ".env"))
    if env.get("MACHINE_ROLE", "").lower() != "feeder":
        raise UpdateError(".env does not say MACHINE_ROLE=feeder (run SHOP_UPDATE.bat first)")
    git = shutil.which("git")
    if not git:
        raise UpdateError("git is not installed")
    version = re.search(r"(\d+)\.(\d+)", run([git, "--version"])[1])
    if not version or (int(version.group(1)), int(version.group(2))) < (2, 38):
        raise UpdateError("this PC's git is too old; install the current Git for Windows from git-scm.com and run this again")
    ssh_keygen = find_ssh_keygen(git)
    if not ssh_keygen:
        raise UpdateError("ssh-keygen was not found; reinstall Git for Windows")
    key_file = os.path.join(folder, "tools", "shop", "shop_owner.pub")
    if not os.path.isfile(key_file):
        raise UpdateError("tools\\shop\\shop_owner.pub is missing: the signing key was never published")
    fingerprint = fingerprint_of(ssh_keygen, key_file)
    if not fingerprint:
        raise UpdateError("shop_owner.pub could not be read")
    schtasks = schtasks or os.path.join(os.environ["SystemRoot"], "System32", "schtasks.exe")
    task = env.get("FEEDER_TASK_NAME")
    if not task:
        found = [line.strip() for line in powershell(FIND_TASK_PS, TU_FOLDER=folder)[1].splitlines() if line.strip()]
        task = found[0] if len(found) == 1 else "TallyFeeder"
    if run([schtasks, "/Query", "/TN", task])[0] != 0:
        raise UpdateError("no scheduled task called %s; add a line FEEDER_TASK_NAME=<name> to .env" % task)
    say("\nFeeder task: %s" % task)
    say("This PC will obey releases signed by the key with this fingerprint:\n\n    %s\n" % fingerprint)
    if ask("Compare it with the one you wrote down on your own laptop. Type YES if they are the same: ").strip().upper() != "YES":
        raise UpdateError("the fingerprint was not confirmed; nothing was installed")
    agent = write_home(folder, home, open(key_file, encoding="utf-8").read(), git, ssh_keygen, task, schtasks)
    current = agent.use_current_address()
    if current:
        say("The GitHub address was updated to %s" % current)
    if not agent.fetch():
        raise UpdateError("could not fetch from GitHub")
    newest = agent.newest_verified(agent.releases())
    if newest is None:
        raise UpdateError("no release signed with this key was found on GitHub; make release 1 on your laptop first")
    agent.state.update(last_release=max(agent.state["last_release"], newest), in_progress=None)
    agent.save_state()                                       # releases up to here count as already handled
    say("Release %d is on GitHub and its signature checks out." % newest)
    started = utc_text()
    code, out, err = powershell(REGISTER_TASK_PS, TU_FEEDER_TASK=task, TU_TASK=AGENT_TASK, TU_FOLDER=folder,
                                TU_PYTHONW=os.path.join(folder, ".venv", "Scripts", "pythonw.exe"))
    if code != 0:
        raise UpdateError("could not create the scheduled task: %s" % err.strip()[-300:])
    say("Scheduled task %s created, runs as %s, every 10 minutes." % (AGENT_TASK, out.strip()))
    time.sleep(2)
    run([schtasks, "/Run", "/TN", AGENT_TASK])
    say("Testing it through Task Scheduler (up to 3 minutes)...")
    deadline = time.time() + test_seconds
    while time.time() < deadline:
        try:
            with open(agent.status_path, encoding="utf-8") as handle:
                status = json.load(handle)
        except (OSError, ValueError):
            status = {}
        if status.get("checked", "") >= started:
            if "Signing key OK" in status.get("key", ""):
                say("\nPASS: remote update is installed. The task itself reached GitHub and verified the signature.")
                return
            raise UpdateError("the task ran but reported: %s" % status.get("key", "nothing"))
        time.sleep(3)
    raise UpdateError("the task did not report back; see remote_update\\agent.log")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Shop PC remote update agent")
    mode = parser.add_mutually_exclusive_group()
    for name in ("--install", "--status", "--selftest"):
        mode.add_argument(name, action="store_true")
    parser.add_argument("--home", help="the remote_update folder (default: the folder this file is in)")
    args = parser.parse_args(argv)
    here = os.path.dirname(os.path.abspath(__file__))
    if args.install:
        try:
            install(os.path.dirname(os.path.dirname(here)))
            return 0
        except UpdateError as exc:
            print("\nFAIL: %s" % exc)
            return 1
    home = args.home or here
    if args.selftest:
        agent = Agent(home)
        releases = agent.releases()
        if agent.newest_verified(releases) is None:
            print("selftest: no release could be verified")
            return 1
        return 0
    if args.status:
        agent = Agent(home)
        print(json.dumps({"last_release": agent.state["last_release"], "last_event": agent.state["last_event"]}, indent=1))
        return 0
    with OneAtATime(home) as mine:
        if not mine:
            return 0
        agent = Agent(home)
        try:
            agent.check()
        except Exception as exc:
            agent.log("check failed: %r" % exc)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
