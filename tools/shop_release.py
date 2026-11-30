"""Run on YOUR laptop: send a signed update to the shop PC (docs/REMOTE_UPDATE.md).

    python tools/shop_release.py init-key                 once: makes your signing key (asks for a passphrase)
    python tools/shop_release.py new                      shop moves to GitHub's main
    python tools/shop_release.py new --restart            ... and restarts even if the code did not change
    python tools/shop_release.py new --set SALES_SYNC=off change a setting
    python tools/shop_release.py new --backfill-now       start the sales history now
    python tools/shop_release.py new --commit <hash>      move to an older commit (to undo a bad update)
    python tools/shop_release.py list                     releases already sent

The private key is ~/.ssh/tally_shop_release. It never goes to GitHub, Render or the shop. Without its passphrase nobody
can make the shop PC run anything.
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools", "shop"))
import remote_agent  # noqa: E402

PUBLIC_KEY = os.path.join(ROOT, "tools", "shop", "shop_owner.pub")
NEEDED_FILES = ("tools/shop/remote_agent.py", "shop_status.py", "machine_role.py")


class Stop(Exception):
    pass


def private_key():
    return os.environ.get("SHOP_RELEASE_KEY") or os.path.join(os.path.expanduser("~"), ".ssh", "tally_shop_release")


def git(*args, check=True):
    result = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and result.returncode:
        raise Stop("git %s failed:\n%s" % (args[0], result.stderr.strip()))
    return result


def keygen():
    found = remote_agent.find_ssh_keygen(shutil.which("git") or "git")
    if not found:
        raise Stop("ssh-keygen was not found. Install Git for Windows.")
    return found


def init_key():
    key = private_key()
    if not os.path.exists(key):
        os.makedirs(os.path.dirname(key), exist_ok=True)
        print("Making your signing key. Choose a passphrase you will remember (nothing shows while you type).")
        if subprocess.run([keygen(), "-t", "ed25519", "-f", key, "-C", "tally-shop-release"]).returncode:
            raise Stop("No key was made.")
        if subprocess.run([keygen(), "-y", "-P", "", "-f", key], capture_output=True).returncode == 0:
            os.remove(key)
            os.remove(key + ".pub")
            raise Stop("The passphrase was empty, so the key was deleted. Run init-key again and type a passphrase.")
    else:
        print("The key already exists; it is kept.")
    shutil.copyfile(key + ".pub", PUBLIC_KEY)
    print("\nPublic half copied to tools/shop/shop_owner.pub (this one is safe to publish; commit it).")
    print("WRITE THIS FINGERPRINT DOWN; the shop installer asks you to compare it:\n\n    %s\n"
          % remote_agent.fingerprint_of(keygen(), PUBLIC_KEY))
    print("Back up %s somewhere safe (it is useless without the passphrase)." % key)


def remote_releases():
    """{number: commit} of the releases on GitHub."""
    out = git("ls-remote", "--tags", "origin", remote_agent.TAG_PREFIX + "*").stdout
    plain, peeled = {}, {}
    for line in out.splitlines():
        object_id, _, ref = line.partition("\t")
        match = re.fullmatch(r"refs/tags/%s(\d+)(\^\{\})?" % remote_agent.TAG_PREFIX, ref.strip())
        if match:
            (peeled if match.group(2) else plain)[int(match.group(1))] = object_id
    return {number: peeled.get(number, object_id) for number, object_id in plain.items()}


def verify_before_sending(number, name):
    """The same check the shop will make, with the published public key."""
    with tempfile.TemporaryDirectory(prefix="shop_release_") as home:
        with open(PUBLIC_KEY, encoding="utf-8") as handle:
            remote_agent.write_home(ROOT, home, handle.read(), shutil.which("git"), keygen(), "unused", "unused").verify(
                number, git("rev-parse", "refs/tags/" + name).stdout.strip())


def new(args):
    if not os.path.isfile(private_key()):
        raise Stop("No signing key yet. Run:  python tools/shop_release.py init-key")
    if not os.path.isfile(PUBLIC_KEY):
        raise Stop("tools/shop/shop_owner.pub is missing. Run init-key again.")
    git("fetch", "--quiet", "origin")
    commit = git("rev-parse", "--verify", (args.commit or "origin/main") + "^{commit}").stdout.strip()
    if git("merge-base", "--is-ancestor", commit, "origin/main", check=False).returncode:
        raise Stop("That commit is not on GitHub's main. Push it to main first, so only published code reaches the shop.")
    for needed in NEEDED_FILES:
        if git("cat-file", "-e", "%s:%s" % (commit, needed), check=False).returncode:
            raise Stop("That commit is older than remote updates (%s is missing); the shop would stop reporting." % needed)
    releases = remote_releases()
    number = max(releases, default=0) + 1
    lines = ["note: shop release %d" % number]
    lines += ["restart"] if args.restart else []
    lines += ["backfill-now"] if args.backfill_now else []
    lines += ["set " + item for item in args.set]
    message = "\n".join(lines) + "\n"
    try:
        remote_agent.parse_instructions(message)
    except ValueError as exc:
        raise Stop("%s\nSettings you may change: %s" % (exc, ", ".join(sorted(remote_agent.SETTINGS))))
    print("\nShop release %d" % number)
    print("  code: %s" % git("log", "-1", "--format=%h %s", commit).stdout.strip())
    previous = releases.get(max(releases)) if releases else None
    if previous and git("cat-file", "-e", previous + "^{commit}", check=False).returncode == 0:
        added = git("log", "--format=    + %h %s", "%s..%s" % (previous, commit)).stdout.rstrip()
        removed = git("log", "--format=    - %h %s", "%s..%s" % (commit, previous)).stdout.rstrip()
        print("  compared with release %d:" % max(releases))
        print("\n".join(part for part in (added, removed) if part) or "    same code")
    print("  instructions: %s" % (", ".join(lines[1:]) or "none (only move to this code)"))
    if not args.yes and input("\nSend this to the shop? Type y: ").strip().lower() != "y":
        raise Stop("Nothing was sent.")
    name = "%s%d" % (remote_agent.TAG_PREFIX, number)
    with tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8", newline="\n", suffix=".txt") as handle:
        handle.write(message)
    try:
        # Not captured: ssh-keygen asks for the passphrase here.
        signed = subprocess.run(["git", "-c", "gpg.format=ssh", "-c", "gpg.ssh.program=" + keygen(), "-c",
                                 "user.signingkey=" + private_key().replace("\\", "/"), "tag", "-s", "-F", handle.name,
                                 name, commit], cwd=ROOT).returncode
    finally:
        os.remove(handle.name)
    if signed:
        raise Stop("Signing failed (wrong passphrase?). Nothing was sent.")
    try:
        verify_before_sending(number, name)
        git("push", "--quiet", "origin", "refs/tags/" + name)
    except (Stop, remote_agent.Rejected) as exc:
        git("tag", "-d", name, check=False)
        raise Stop("Nothing was sent: %s" % exc)
    print("\nSent. The shop PC picks it up within about 10 minutes, if it is on, online and Tally is open.")
    print("The result appears on Stock Management > Sales data, after the shop's next push.")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Send a signed update to the shop PC")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init-key")
    commands.add_parser("list")
    send = commands.add_parser("new")
    send.add_argument("--commit")
    send.add_argument("--restart", action="store_true")
    send.add_argument("--backfill-now", action="store_true")
    send.add_argument("--set", action="append", default=[], metavar="KEY=VALUE")
    send.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    args = parser.parse_args(argv)
    try:
        if args.command == "init-key":
            init_key()
        elif args.command == "list":
            for number, commit in sorted(remote_releases().items()):
                print("release %d -> %s" % (number, commit[:7]))
        else:
            new(args)
    except Stop as exc:
        print(exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
