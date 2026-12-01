"""Checks the whole feeder on a laptop before a release: the REAL feeder.py reads the REAL Tally (read-only exports) and sends to a
THROW-AWAY copy of the website, then what the website stored is compared with what Tally gives when asked directly.

What it does, in plain words:
  * copies the code twice into a temporary folder (never the owner's .env, data/ folder or mappings.db): one copy is started as a
    website on 127.0.0.1 with a temporary database and the test token "check-token"; the other runs as the feeder, with its own
    test .env that points only at that website;
  * waits until the sales history and the purchase history have both been sent (every feeder cycle is a few seconds here);
  * then reads every month from Tally itself and compares the units by month and kind with what the website holds, and checks the
    stock reached it;
  * deletes the temporary folder at the end, also after an error.

It never reads your .env, never writes into the repo or its data/ folder, and never contacts a real website: the feeder's
CLOUD_SYNC_URL is 127.0.0.1 only. Tally Prime must be open with the company loaded and its HTTP server on (port 9000).
No request names a company (that crashes TallyPrime): only the company selected in Tally is read.

Run it with tools\\dev\\FEEDER_LOCAL_CHECK.bat   (or: .venv\\Scripts\\python.exe tools\\dev\\feeder_local_check.py)
"""
import sys

sys.dont_write_bytecode = True

import argparse
import collections
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
import urllib.request
from urllib.parse import urlsplit

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import tally_sales  # noqa: E402

TOKEN = "check-token"
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
COPY_IGNORE = shutil.ignore_patterns(".git", ".venv", "venv", "data", "logs", "tests", "__pycache__", ".env", "*.db", "*.db-*", "*.zip",
                                     "IMPROVEMENT_PLAN", "brag-output", "ai_tryon_test", ".state_snapshot")
SITE_LAUNCHER = (
    "import os\n"
    "from waitress import serve\n"
    "from app import app, start_background_startup_tasks\n"
    "start_background_startup_tasks()\n"
    "serve(app, host='127.0.0.1', port=int(os.environ['PORT']), threads=4, asyncore_use_poll=True)\n")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def month_before(year, month):
    return (year - 1, 12) if month == 1 else (year, month - 1)


def read_state(folder, name):
    try:
        with open(os.path.join(folder, "data", name), encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Check the feeder end to end on this laptop.")
    parser.add_argument("--tally-url", default="http://localhost:9000", help="Tally's address (this laptop only)")
    parser.add_argument("--interval", type=int, default=12, help="seconds between feeder cycles in this check (6 to 60, default 12)")
    parser.add_argument("--timeout", type=int, default=1200, help="give up after this many seconds (default 1200)")
    parser.add_argument("--months", type=int, default=13, help="how many months back to compare (default 13)")
    args = parser.parse_args(argv)
    args.interval = max(6, min(60, args.interval))
    return args


def start_site(tmp, out):
    site = os.path.join(tmp, "site")
    shutil.copytree(ROOT, site, ignore=COPY_IGNORE)
    os.makedirs(os.path.join(site, "data"))
    os.makedirs(os.path.join(site, "logs"))
    assert not os.path.exists(os.path.join(site, ".env")), "the scratch copy must not contain a .env"
    port = free_port()
    env = {k: v for k, v in os.environ.items() if k.upper() != "MACHINE_ROLE" and not k.startswith(("GDRIVE", "CLOUD_SYNC", "TEST_", "SALES_", "PURCHASE_"))}
    env.update(PYTHONUNBUFFERED="1", PORT=str(port), DISABLE_TALLY_SCHEDULING="1", INTAKE_SYNC_TOKEN=TOKEN, DB_PATH="data/check.db",
               FLASK_SECRET_KEY="local-check", INITIAL_IMAGE_SCAN="0", LOG_FILE="logs/app.log", SYSTEM_ACCESS_TOKEN="local-check",
               ACCOUNTS_ACCESS_PASSWORD="local-check", RESCAN_TRIGGER_TOKEN="local-check")
    server_out = open(os.path.join(tmp, "server.out"), "ab")
    process = subprocess.Popen([sys.executable, "-c", SITE_LAUNCHER], cwd=site, env=env, stdout=server_out, stderr=server_out)
    base = f"http://127.0.0.1:{port}"
    for _ in range(150):
        if process.poll() is not None:
            break
        try:
            with urllib.request.urlopen(base + "/health", timeout=3):
                out("throw-away website is running on 127.0.0.1 (temporary folder, test token)")
                return process, base, os.path.join(site, "data", "check.db")
        except Exception:
            time.sleep(0.3)
    process.kill()
    raise RuntimeError("the throw-away website did not start")


def start_feeder(tmp, base, args, out):
    shop = os.path.join(tmp, "shop")
    shutil.copytree(ROOT, shop, ignore=COPY_IGNORE)
    with open(os.path.join(shop, ".env"), "w", newline="") as handle:
        handle.write(f"MACHINE_ROLE=feeder\r\nTALLY_URL={args.tally_url}\r\nCLOUD_SYNC_URL={base}/admin/intake/sync_data\r\n"
                     f"CLOUD_SYNC_TOKEN={TOKEN}\r\nTALLY_EXPORT_INTERVAL={args.interval}\r\nSALES_SHOP_HOURS=\r\n")
    env = {k: v for k, v in os.environ.items() if k.upper() != "MACHINE_ROLE" and not k.startswith(("GDRIVE", "CLOUD_SYNC", "SALES_", "PURCHASE_", "TALLY_"))}
    out(f"feeder started (a cycle every {args.interval} s)")
    return shop, subprocess.Popen([sys.executable, "-B", "feeder.py"], cwd=shop, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def months_back(count, today):
    found, year, month = [], today.year, today.month
    for _ in range(count):
        found.append((year, month))
        year, month = month_before(year, month)
    return found


def main(argv=None, out=print):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if urlsplit(args.tally_url).hostname not in LOCAL_HOSTS:
        out("This check only talks to the Tally on this laptop (localhost). Nothing was sent anywhere.")
        return 2
    sales_reader = tally_sales.TallyReader(tally_url=args.tally_url, stream="sales")
    purchase_reader = tally_sales.TallyReader(tally_url=args.tally_url, stream="purchases")
    try:
        name = sales_reader.company_name()
    except tally_sales.TallyReadError as exc:
        out("Tally is not reachable: " + str(exc) + ". Open Tally Prime with the company loaded and its HTTP server on (port 9000).")
        return 2
    if not name:
        out("Tally answered, but no company is open. Load the company and run this again.")
        return 2
    out("Tally company (first 8 characters of its hash): " + tally_sales.company_hash(name)[:8])
    tmp = tempfile.mkdtemp(prefix="feeder_local_check_")
    site = feeder = None
    started = time.time()
    try:
        site, base, db_path = start_site(tmp, out)
        shop, feeder = start_feeder(tmp, base, args, out)
        done = {}
        while time.time() - started < args.timeout and feeder.poll() is None:
            for stream, file in (("sales", "sales_sync_state.json"), ("purchases", "purchase_sync_state.json")):
                if stream not in done and read_state(shop, file).get("backfill_done"):
                    done[stream] = time.time() - started
                    out(f"{stream} history complete after {done[stream]:.0f} s")
            if len(done) == 2:
                break
            time.sleep(3)
        time.sleep(args.interval + 2)
        if feeder.poll() is None:
            feeder.terminate()
        passed = len(done) == 2
        if not passed:
            out("The histories did NOT finish in time.")
        db = sqlite3.connect(db_path)
        try:
            out("")
            out("month     stream      Tally units  website units  same")
            import datetime
            today = datetime.date.today()
            for table, reader, kinds in (("sales_lines", sales_reader, ("sale", "return")), ("purchase_lines", purchase_reader, ("purchase", "purchase_return"))):
                for year, month in sorted(months_back(args.months, today)):
                    lines, _stats = reader.fetch_month(year, month)
                    want = collections.Counter()
                    for line in lines:
                        want[line["kind"]] += line["qty"]
                    first, last = f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-31"
                    got = collections.Counter()
                    for kind, qty in db.execute(f"SELECT kind, SUM(qty) FROM {table} WHERE day BETWEEN ? AND ? GROUP BY kind", (first, last)):
                        got[kind] = qty
                    same = all(want[k] == got[k] for k in kinds)
                    passed = passed and same
                    if want or got:
                        out(f"{year}-{month:02d}  {table[:-6]:<10} {sum(want.values()):>10} {sum(got.values()):>13}   {'yes' if same else 'NO'}")
            stock = db.execute("SELECT COUNT(*) FROM stock_state").fetchone()[0]
            out(f"\nstock designs on the website: {stock}")
            passed = passed and stock > 0
        finally:
            db.close()
        log = os.path.join(shop, "logs", "feeder.log")
        text = open(log, encoding="utf-8", errors="replace").read() if os.path.exists(log) else ""
        problems = [line[24:160] for line in text.splitlines() if " WARNING " in line or " ERROR " in line]
        out("feeder warnings or errors: " + (str(len(problems)) + " (first: " + problems[0] + ")" if problems else "none"))
        out("stock pushes that succeeded: %d" % text.count("Cloud sync push succeeded"))
        passed = passed and not problems
        out("")
        out("OVERALL: " + ("PASS" if passed else "FAIL"))
        out("Nothing was sent to any real website.")
        return 0 if passed else 1
    finally:
        for process in (feeder, site):
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(10)
                except Exception:
                    process.kill()
        for _ in range(10):
            shutil.rmtree(tmp, ignore_errors=True)
            if not os.path.exists(tmp):
                break
            time.sleep(0.5)


if __name__ == "__main__":
    sys.exit(main())
