"""Minimal Tally-to-cloud feeder.

Runs on the office machine that can reach Tally. It does NOT start the
website (no Flask server, no waitress) and needs no mappings.db, no image
folder, and no login/admin routes. It only:

  1. pulls the car master, hierarchy and item stock from Tally, and
  2. pushes that data to the cloud site (CLOUD_SYNC_URL / CLOUD_SYNC_TOKEN).

The Tally fetching and the cloud push are the site's own, already-hardened
functions in app.py (self-healing retries, XML sanitizing, multiple-instance
detection); this file only decides WHEN to call them. Importing app.py starts
no threads and, with FEEDER_MODE=1 (set below), never touches the database.

Schedule (same as the full site): a full refresh (car master + hierarchy +
stock) on startup, then a stock export every TALLY_EXPORT_INTERVAL seconds
(180 by default). The site only runs a full refresh at startup or when an
admin clicks Full Refresh; nobody can click that here, so this also repeats it
every FEEDER_FULL_REFRESH_HOURS (default 6) so new cars/items reach the cloud.

Empty answers: Tally that is still opening the company answers the car list and the item master with EMPTY lists. Before the
startup refresh the feeder waits (FEEDER_TALLY_WAIT_SECONDS, default 300) until Tally has a company and stock items; an empty
or collapsed list (under half of the last good one) never replaces the saved car list or hierarchy, the next full refresh is
tried again after 5, 10, 20, 40, then every 60 minutes until the lists are sane; an empty car list is never pushed; and a push
the website refused because of the lists makes the feeder reload them (feeder_schedule.py holds those rules).

New items: the stock export silently drops in-stock items that are not in the
hierarchy yet. When one shows up (a name that was not already unmatched after the
last refresh) the feeder runs a full refresh right away, at most once per
FEEDER_NEW_ITEM_MIN_MINUTES (default 10), doubling that gap (max 1 hour) after a
failed or slow refresh (FEEDER_SLOW_REFRESH_SECONDS, default 300; a normal one takes ~30 s). The shop can
also force one: a file called refresh_now.flag in this folder (double-click
refresh_feeder_now.bat) is noticed within a couple of seconds and removed after a
successful refresh. Every full refresh logs its reason (startup, timer, new item,
manual) and how long Tally took.

Older years: the shop keeps one Tally company per year. While an OLDER one is selected in Tally no stock is sent (it
would replace today's on the website); its sales and purchases are sent as history instead (older_years.py).

Every cycle is wrapped in try/except, so an unreachable Tally or a failed push
just logs and retries next cycle. Run it forever under Windows Task Scheduler
(see FEEDER_SETUP.md), which restarts it if the process ever dies.
"""
import os
import sys
import time

import feeder_schedule

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# The site's cache files use paths relative to the project folder.
os.chdir(BASE_DIR)
os.makedirs(os.path.join(BASE_DIR, "data"), exist_ok=True)

# Must be set before app.py is imported.
os.environ["FEEDER_MODE"] = "1"
os.environ.setdefault("LOG_FILE", "logs/feeder.log")

import app as site  # noqa: E402  (module import only; nothing is served or scheduled)
from config import Config  # noqa: E402

import logging  # noqa: E402

logger = logging.getLogger("feeder")

FULL_REFRESH_INTERVAL_SECONDS = int(float(os.environ.get("FEEDER_FULL_REFRESH_HOURS", "6")) * 3600)
NEW_ITEM_MIN_SECONDS = int(float(os.environ.get("FEEDER_NEW_ITEM_MIN_MINUTES", "10")) * 60)
NEW_ITEM_MAX_GAP_SECONDS = 3600
SLOW_REFRESH_SECONDS = float(os.environ.get("FEEDER_SLOW_REFRESH_SECONDS", "300"))
REFRESH_FLAG = os.path.join(BASE_DIR, "refresh_now.flag")
FLAG_POLL_SECONDS = 2
TALLY_WAIT_SECONDS = float(os.environ.get("FEEDER_TALLY_WAIT_SECONDS", str(feeder_schedule.READY_WAIT_SECONDS)))
TALLY_WAIT_STEP_SECONDS = float(os.environ.get("FEEDER_TALLY_WAIT_STEP_SECONDS", str(feeder_schedule.READY_STEP_SECONDS)))
EARLY_RETRY_STEPS = feeder_schedule.parse_minutes(os.environ.get("FEEDER_EARLY_RETRY_MINUTES", ""))

_plan = feeder_schedule.RefreshPlan(FULL_REFRESH_INTERVAL_SECONDS, steps=EARLY_RETRY_STEPS)
_website = feeder_schedule.WebsiteRequest()                  # a reload asked for on the website's System page
site.feeder_refresh_header = _website.header                 # the site's push attaches this (X-Feeder-Refresh) until the website has it
_last_refresh = {"sane": True, "notes": []}      # what the latest full refresh found: did a guard keep an old list?


def push_to_cloud():
    """The site's own push (never raises; logs its own success/failure). If the website refused it because of the car or
    hierarchy lists, the next cycle reloads them from Tally (never in a tight loop: see feeder_schedule.RefusedPushWatch)."""
    carried_report = bool(_website.header())
    result = site._push_data_to_cloud()
    try:
        if isinstance(result, dict) and result.get("sent"):
            status, body = result.get("status"), result.get("body")
            if carried_report and status in (200, 422):
                _website.delivered()                          # the website has read the result of the reload it asked for
            asked = body.get("refresh_requested") if isinstance(body, dict) else None
            if _website.offered(asked):
                logger.info("Website asked for a refresh (request %s)", asked)
                _plan.website_asked()
            reason = _plan.push_result(status, body)
            if reason:
                logger.warning("Website refused the push (%s); reloading the lists from Tally", reason)
    except Exception:
        logger.exception("Could not look at the website's answer to the push")
    return result


def _ready_request():
    """The lightest stock-item question that proves Tally has loaded its stock: item names only (no balances)."""
    return '''<ENVELOPE>
    <HEADER>
        <VERSION>1</VERSION>
        <TALLYREQUEST>Export Data</TALLYREQUEST>
        <TYPE>Collection</TYPE>
        <ID>Feeder Ready Probe</ID>
    </HEADER>
    <BODY>
        <DESC>
            <STATICVARIABLES>
                <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
            </STATICVARIABLES>
            <TDL>
                <TDLMESSAGE>
                    <COLLECTION NAME="Feeder Ready Probe" ISMODIFY="No">
                        <TYPE>StockItem</TYPE>
                        <FETCH>NAME</FETCH>
                    </COLLECTION>
                </TDLMESSAGE>
            </TDL>
        </DESC>
    </BODY>
</ENVELOPE>'''.strip()


def tally_ready():
    """True when Tally has a company open (its name answers, non-empty) AND a stock-item request returns at least one item.
    Export requests only. Raises if Tally cannot be reached (the caller counts that as not ready)."""
    import tally_sales
    if not tally_sales.default_reader().company_name():
        return False
    text = site._post_tally_with_retry(_ready_request())
    if "<LINEERROR>" in text or "Unknown Request" in text:
        return False
    root = site.ET.fromstring(site._sanitize_tally_xml(text))
    return root.find(".//COLLECTION/STOCKITEM") is not None


def wait_for_tally_at_startup():
    """Before the startup full refresh: wait (every 15 s, up to 5 minutes) until Tally is ready. If it is not ready by then the
    refresh runs anyway (the guards protect the saved lists, and the early retries follow). Logs one line. Never raises."""
    if TALLY_WAIT_SECONDS <= 0:
        return
    try:
        ready, waited = feeder_schedule.wait_until_ready(tally_ready, TALLY_WAIT_SECONDS, TALLY_WAIT_STEP_SECONDS)
    except Exception as exc:
        logger.warning("Could not check whether Tally is ready (%s); going on", type(exc).__name__)
        return
    if ready:
        logger.info("Tally ready after %.0f s", waited)
    else:
        logger.warning("Tally was not ready after %.0f s; running the startup refresh anyway", waited)


def run_full_refresh(reason="timer"):
    """Car master + hierarchy + stock from Tally, saved locally, then pushed.
    Same steps and order as the site's run_full_refresh_job(), minus the
    in-memory reload the website itself needs. Logs why it ran and how long
    each Tally export took; returns the total Tally seconds."""
    logger.info("Full refresh starting: reason=%s", reason)
    started = time.perf_counter()
    del site.master_guard_events[:]
    try:
        t0 = time.perf_counter()
        car_names = site.fetch_car_master_from_tally()
        keep_cars = site.guard_car_master(car_names)          # None = Tally's list is empty or collapsed: the saved one stays
        if keep_cars is not None:
            site.save_car_master_to_file(keep_cars)
        t_cars = time.perf_counter() - t0
        t0 = time.perf_counter()
        flat_rows = site.fetch_main_hierarchy_from_tally()
        site.save_main_hierarchy_to_file(flat_rows)
        t_hier = time.perf_counter() - t0
        t0 = time.perf_counter()
        site.fetch_item_stock_flat()
        t_stock = time.perf_counter() - t0
    except Exception:
        logger.warning("Full refresh FAILED: reason=%s, after %.1fs of Tally work", reason, time.perf_counter() - started)
        raise
    tally_seconds = time.perf_counter() - started
    _last_refresh["notes"] = list(site.master_guard_events)
    _last_refresh["sane"] = not _last_refresh["notes"]
    if reason == feeder_schedule.WEBSITE_REASON:
        # The result goes to the website with the push just below. "Done" only when no old list had to be kept.
        if _last_refresh["sane"]:
            cars, items = site.saved_master_counts()
            _website.finished("done", cars=cars, items=items)
        else:
            _website.finished("failed", reason="; ".join(_last_refresh["notes"]))
    logger.info(
        "Full refresh from Tally completed: reason=%s, Tally export %.1fs (car master %.1fs, hierarchy %.1fs, stock %.1fs)%s",
        reason, tally_seconds, t_cars, t_hier, t_stock, "" if _last_refresh["sane"] else "; an old list was kept (not sane)",
    )
    push_to_cloud()
    return tally_seconds


def _flag_mtime():
    try:
        return os.stat(REFRESH_FLAG).st_mtime_ns
    except OSError:
        return None


def _clear_flag(seen_mtime):
    """Remove the manual flag, unless the shop asked again while we were refreshing."""
    if seen_mtime is not None and _flag_mtime() == seen_mtime:
        try:
            os.remove(REFRESH_FLAG)
            logger.info("Manual refresh flag cleared")
        except OSError as exc:
            logger.warning("Could not remove %s: %s", REFRESH_FLAG, exc)


def _wait(seconds, handled_flag_mtime):
    """Sleep up to `seconds`, but wake early for a NEW manual flag (a flag we already
    tried and failed on does not cut the wait short, so a broken Tally is not hammered)."""
    deadline = time.monotonic() + seconds
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(FLAG_POLL_SECONDS, remaining))
        mtime = _flag_mtime()
        if mtime is not None and mtime != handled_flag_mtime:
            return


_sales = {"sync": None, "purchases": None, "last_error": None}
_company = {"watch": None, "older": None, "warned": None}
OLDER_YEAR_WAIT_SECONDS = 60
_stock_seen = {"fingerprint": None}
SALES_ERROR_LOG_SECONDS = 600


def stock_changed_since_last_cycle():
    """True when the stock the feeder just saved differs from the one it saved the cycle before. It uses the site's own content hash
    of the three cache files, so Tally's row order or an identical rewrite is not a change. Any doubt (an error, a first look) counts
    as a change. The sales sync only reads Tally again when this is True (or after two quiet hours)."""
    try:
        fingerprint = site._compute_feeder_fingerprint()
    except Exception:
        return True
    changed = fingerprint != _stock_seen["fingerprint"]
    _stock_seen["fingerprint"] = fingerprint
    return changed


def selected_company():
    """("home" or "older", info, home record) for the company selected in Tally. Never raises: any problem means "home",
    so the stock keeps being sent exactly as before."""
    try:
        if _company["watch"] is None:
            import older_years
            _company["watch"] = older_years.CompanyWatch()
        return _company["watch"].check()
    except Exception as exc:
        logger.warning("Company watch error: %s", type(exc).__name__)
        return "home", None, None


def run_older_year_step(info, home):
    """While an older year is selected: warn that stock is paused (every 10 minutes) and send one month of its history,
    if it is the same shop's company and SALES_OLDER_YEARS is not off. Never raises."""
    now = time.monotonic()
    if _company["warned"] is None or now - _company["warned"] >= SALES_ERROR_LOG_SECONDS:
        _company["warned"] = now
        logger.warning("Tally has an OLDER year's company selected: stock is NOT being sent. Select the current company "
                       "again when you have finished with the old one.")
    try:
        import older_years
        import sales_sync
        if os.environ.get("SALES_OLDER_YEARS", "on").strip().lower() == "off" or sales_sync.SalesSettings.from_environment().mode != "on":
            return
        if older_years.base_name(info["name"]) != (home or {}).get("base"):
            logger.info("Older year: this company's name is not the shop's, so nothing of it is sent")
            return
        sync = _company["older"]
        if sync is None or sync.info["name"] != info["name"]:
            current = sales_sync.SalesSync.from_environment().state.get("first_line_day")
            sync = _company["older"] = older_years.OlderYearSync(info, first_current_day=current)
        sync.step()
    except Exception as exc:
        logger.warning("Older year error: %s", type(exc).__name__)


def run_sales_step(stock_ok, stock_changed=True):
    """One cycle's worth of the shop-side sales and purchase sync (sales_sync.py). Imported lazily, so a broken or missing
    module can never stop the stock feeder. Never raises. Returns the seconds the work took (0.0 when it did nothing)."""
    started = time.monotonic()
    try:
        if _sales["sync"] is None:
            import sales_sync
            _sales["sync"] = sales_sync.SalesSync.from_environment()
        label = _sales["sync"].step(stock_ok, stock_changed)
        if label is None:                       # the sales had nothing to read: the purchases may use this cycle
            if _sales["purchases"] is None:
                import sales_sync
                _sales["purchases"] = sales_sync.PurchaseSync.from_environment()
            label = _sales["purchases"].step(stock_ok, stock_changed)
    except Exception as exc:
        now = time.monotonic()
        if _sales["last_error"] is None or now - _sales["last_error"] >= SALES_ERROR_LOG_SECONDS:
            _sales["last_error"] = now
            logger.warning("Sales sync error: %s", type(exc).__name__)
        return 0.0
    return (time.monotonic() - started) if label else 0.0


class NewItemWatch:
    """Decides when an in-stock item missing from the hierarchy justifies a full refresh.
    Names still unmatched after a refresh are 'known' (e.g. stock outside any car
    group) and never trigger again, so only genuinely new names cause a refresh."""

    def __init__(self):
        self.known = frozenset()
        self.last_attempt = None
        self.gap = NEW_ITEM_MIN_SECONDS
        self._logged = None

    def after_full_refresh(self):
        self.known = frozenset(site.last_item_export_unmatched)

    def wanted(self):
        """True if the stock export just fetched has new unmatched names and the throttle allows a refresh."""
        new = frozenset(site.last_item_export_unmatched) - self.known
        if not new:
            return False
        wait = 0 if self.last_attempt is None else self.last_attempt + self.gap - time.monotonic()
        if wait > 0:
            if self._logged != new:
                logger.info("%d new item name(s) not in the hierarchy (e.g. %s); refresh throttled, allowed in %.0fs",
                            len(new), sorted(new)[0], wait)
                self._logged = new
            return False
        logger.info("%d new item name(s) not in the hierarchy (e.g. %s)", len(new), sorted(new)[0])
        return True

    def attempt_started(self):
        self.last_attempt = time.monotonic()

    def attempt_finished(self, ok, tally_seconds):
        if ok and tally_seconds <= SLOW_REFRESH_SECONDS:
            self.gap = NEW_ITEM_MIN_SECONDS
            return
        self.gap = min(self.gap * 2, NEW_ITEM_MAX_GAP_SECONDS)
        logger.warning("New-item refresh %s; next one allowed in %ss",
                       ("was slow (%.1fs)" % tally_seconds) if ok else "failed", self.gap)


def main():
    if not Config.CLOUD_SYNC_URL or not Config.CLOUD_SYNC_TOKEN:
        logger.error(
            "CLOUD_SYNC_URL and CLOUD_SYNC_TOKEN must both be set in .env -- "
            "there is nothing for the feeder to do without them. Exiting."
        )
        return 2

    import machine_role
    logger.info("Feeder starting: machine role=%s", machine_role.get_role())
    logger.info(
        "Feeder started: Tally=%s, cloud=%s, stock every %ss, full refresh every %ss",
        Config.TALLY_URL, Config.CLOUD_SYNC_URL, site.ITEM_EXPORT_INTERVAL, FULL_REFRESH_INTERVAL_SECONDS,
    )

    watch = NewItemWatch()
    wait_for_tally_at_startup()
    while True:
        kind, info, home = selected_company()
        if kind == "older":                      # never send an old year's stock: only its history
            run_older_year_step(info, home)
            _wait(min(site.ITEM_EXPORT_INTERVAL, OLDER_YEAR_WAIT_SECONDS), _flag_mtime())
            continue
        _company["warned"] = _company["older"] = None
        flag = _flag_mtime()
        reason = _plan.reason(flag is not None)
        cycle_ok = False
        try:
            if reason:
                run_full_refresh(reason)
                _plan.refreshed(_last_refresh["sane"], reason=reason)
                watch.after_full_refresh()
                _clear_flag(flag)
            else:
                site.fetch_item_stock_flat()
                if watch.wanted():
                    watch.attempt_started()
                    try:
                        seconds = run_full_refresh("new item")
                    except Exception as exc:
                        logger.exception("New-item refresh failed: %s", exc)
                        watch.attempt_finished(False, 0)
                        push_to_cloud()   # still send this cycle's normal stock
                    else:
                        _plan.refreshed(_last_refresh["sane"], resets_timer=False)   # the 6-hour timer is left as it was
                        watch.after_full_refresh()
                        watch.attempt_finished(True, seconds)
                else:
                    push_to_cloud()
            cycle_ok = True
        except Exception as exc:  # one bad cycle must never end the process
            if reason == feeder_schedule.WEBSITE_REASON:
                _plan.website_failed()                      # not retried in a loop; the website is told it failed
                _website.finished("failed", reason="the refresh from Tally failed: %s" % (str(exc) or type(exc).__name__))
            logger.exception(
                "%s failed (will retry in %ss): %s",
                ("Full refresh (%s)" % reason) if reason else "Stock export", site.ITEM_EXPORT_INTERVAL, exc,
            )
        sales_seconds = run_sales_step(cycle_ok, stock_changed_since_last_cycle())     # at most one small sales step per cycle; never raises
        _wait(max(1.0, site.ITEM_EXPORT_INTERVAL - sales_seconds) if sales_seconds > 0 else site.ITEM_EXPORT_INTERVAL, flag)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        logger.info("Feeder stopped")
