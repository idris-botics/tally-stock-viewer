"""The stock page's learning log.

Why it exists: what the Stock Management page ADVISES changes every day, so a few weeks later nobody can say what it
told the owner, what the owner did with it, or whether the advice was right. This module keeps two small tables:

  stock_advice_log  one row per "episode": a design that appeared on one of the Needs-restocking lists (first / sold /
                    last) and stayed there. It records when it first and last appeared, when it left, and the stock,
                    sales and suggested quantity it had at the start and at the end.
  stock_action_log  one row per thing the admin did on the page: put a design on the order list (with the quantity
                    suggested and the quantity chosen), changed or removed it, placed / received / cancelled orders,
                    used undo, opened a tab, searched, exported, changed a setting.

What happened AFTER the advice (did it get ordered, did the design sell while waiting, did the delivery come short) is
not logged again: it is already in restock_orders, stock_events and sales_lines. build_report() joins the three and
says it in plain words; /admin/stock_mgmt/learning_report shows it and tools/stock_learning_report.py prints it from a
database file.

Rules: nothing here may ever break the page (every public write function swallows its own errors and logs only the
error class), nothing personal is stored (no names of people, no prices), and both tables are pruned after
RETENTION_DAYS.
"""
import json
import logging
import statistics
import threading
import time
from datetime import datetime, timedelta, timezone

import stock_policy

logger = logging.getLogger(__name__)

RETENTION_DAYS = 400
SNAPSHOT_EVERY_SECONDS = 20 * 60          # the advice is noted at most this often (when the admin opens the page)
SOLD_LIST_CAP = 3000                      # the "sold out" list can be long; the first / last lists are always kept whole
VIEW_COLLAPSE_SECONDS = 60                # the same tab view again within this time is one row
SEARCH_COLLAPSE_SECONDS = 10              # type-ahead keystrokes become one row
MAX_DETAIL = 300
ADD_ACTIONS = ("add", "add_many")
ADVICE_LISTS = ("first", "sold", "last")
FOLLOW_DAYS = 14                          # an advised design counts as handled if it was put on the list or ordered within this time
MIN_AGE_DAYS = 3                          # younger episodes are too new to judge

_state = {"snapshot_at": 0.0, "view": {}, "search": None}
_state_lock = threading.Lock()


# ---- time helpers (all stored times are UTC "YYYY-MM-DDTHH:MM:SS", the way restock_orders keeps them)
def _stamp(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _parse(text):
    try:
        return datetime.strptime(text[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _now(now=None):
    return now or datetime.now(timezone.utc)


def _median(values):
    return statistics.median(values) if values else None


# ---- writing
def snapshot_due(now_monotonic=None):
    """True at most once per SNAPSHOT_EVERY_SECONDS; claims the slot, so two requests never both snapshot."""
    moment = time.monotonic() if now_monotonic is None else now_monotonic
    with _state_lock:
        if _state["snapshot_at"] and moment - _state["snapshot_at"] < SNAPSHOT_EVERY_SECONDS:
            return False
        _state["snapshot_at"] = moment
        return True


def advice_rows(data):
    """The flat rows of one snapshot, from the dict the Needs computation returns (lists of entries plus make_row)."""
    make_row = data["make_row"]
    rows = []
    for name in ADVICE_LISTS:
        entries = data[name][:SOLD_LIST_CAP] if name == "sold" else data[name]
        for entry in entries:
            row = make_row(*entry)
            rows.append({"item_key": row["item_key"], "item_name": row["item_name"], "list": name, "in_stock": row["in_stock"],
                         "sold": row["sold"], "suggested": row["suggested_qty"], "repeat": 1 if row.get("repeat_90") else 0,
                         "chance": row.get("chance")})
    return rows


def note_advice(conn, rows, now=None):
    """Brings the episodes up to date with what the lists say now. A design still listed keeps its episode (last seen moves
    on); a new one starts an episode; one that left has its episode ended. An empty snapshot ends nothing: it is more
    likely missing data than a shop with nothing to order."""
    at = _stamp(_now(now))
    open_rows = {(key, lst): rid for rid, key, lst in conn.execute(
        "SELECT id, item_key, list FROM stock_advice_log WHERE ended_utc IS NULL")}
    seen = set()
    for row in rows:
        ident = (row["item_key"], row["list"])
        seen.add(ident)
        if ident in open_rows:
            conn.execute("UPDATE stock_advice_log SET last_seen_utc = ?, in_stock_last = ?, sold_last = ?, suggested_last = ? WHERE id = ?",
                         (at, row["in_stock"], row["sold"], row["suggested"], open_rows[ident]))
        else:
            conn.execute(
                "INSERT INTO stock_advice_log (item_key, item_name, list, first_seen_utc, last_seen_utc, in_stock_first, in_stock_last, "
                "sold_first, sold_last, suggested_first, suggested_last, repeat_90, chance_first, policy) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (row["item_key"], row["item_name"], row["list"], at, at, row["in_stock"], row["in_stock"], row["sold"], row["sold"],
                 row["suggested"], row["suggested"], row["repeat"], row.get("chance"),
                 stock_policy.VERSION if row.get("chance") is not None else None))
    ended = 0
    if rows:
        for ident, rid in open_rows.items():
            if ident not in seen:
                conn.execute("UPDATE stock_advice_log SET ended_utc = ? WHERE id = ?", (at, rid))
                ended += 1
    cutoff = _stamp(_now(now) - timedelta(days=RETENTION_DAYS))
    conn.execute("DELETE FROM stock_advice_log WHERE first_seen_utc < ?", (cutoff,))
    conn.execute("DELETE FROM stock_action_log WHERE at_utc < ?", (cutoff,))
    return {"listed": len(rows), "ended": ended}


def advice_context(conn, item_key):
    """What the page was advising about this design when the admin touched it: its open episode, or None."""
    row = conn.execute(
        "SELECT list, first_seen_utc, in_stock_last, sold_last, suggested_last FROM stock_advice_log "
        "WHERE item_key = ? AND ended_utc IS NULL ORDER BY (list = 'first') DESC, (list = 'last') DESC, id LIMIT 1", (item_key,)).fetchone()
    if row is None:
        return None
    return {"list": row[0], "since": row[1], "in_stock": row[2], "sold": row[3], "suggested": row[4]}


def _detail_text(detail):
    if not detail:
        return None
    text = json.dumps(detail, separators=(",", ":"), ensure_ascii=False, default=str)
    return text if len(text) <= MAX_DETAIL else text[:MAX_DETAIL]


def log_action(conn, action, item_key=None, qty=None, detail=None, now=None):
    """One row in the action log. `detail` is a small dict. Returns the row id."""
    return conn.execute("INSERT INTO stock_action_log (at_utc, action, item_key, qty, detail) VALUES (?, ?, ?, ?, ?)",
                        (_stamp(_now(now)), action, item_key, qty, _detail_text(detail))).lastrowid


def log_view(conn, tab, detail=None, now=None):
    """A tab or filter opened. The same view again within VIEW_COLLAPSE_SECONDS is not logged twice."""
    detail = dict(detail or {}, tab=tab)
    key = json.dumps(detail, sort_keys=True, default=str)
    moment = time.monotonic()
    with _state_lock:
        last = _state["view"].get(key)
        if last is not None and moment - last < VIEW_COLLAPSE_SECONDS:
            return None
        if len(_state["view"]) > 200:
            _state["view"].clear()
        _state["view"][key] = moment
    return log_action(conn, "view", detail=detail, now=now)


def log_search(conn, term, tab, now=None):
    """A search typed. Keystrokes of one search within SEARCH_COLLAPSE_SECONDS replace each other."""
    term = (term or "").strip()[:80]
    if not term:
        return None
    moment = time.monotonic()
    with _state_lock:
        last = _state["search"]
        replace = last if last and moment - last[0] < SEARCH_COLLAPSE_SECONDS and (term.startswith(last[2]) or last[2].startswith(term)) else None
    detail = _detail_text({"tab": tab, "q": term})
    if replace is not None and conn.execute("UPDATE stock_action_log SET detail = ? WHERE id = ? AND action = 'search'", (detail, replace[1])).rowcount:
        row_id = replace[1]
    else:
        row_id = log_action(conn, "search", detail={"tab": tab, "q": term}, now=now)
    with _state_lock:
        _state["search"] = (moment, row_id, term)
    return row_id


def reset_for_tests():
    with _state_lock:
        _state.update(snapshot_at=0.0, view={}, search=None)


# ---- reading: the report
def _count_by(conn, sql, args=()):
    return {key: n for key, n in conn.execute(sql, args)}


def _sales_after(conn, key, start_day, end_day):
    row = conn.execute("SELECT COALESCE(SUM(CASE WHEN kind = 'sale' THEN qty ELSE -qty END), 0) FROM sales_lines "
                       "WHERE item_key = ? AND day >= ? AND day <= ?", (key, start_day, end_day)).fetchone()
    return max(0, row[0])


def _advice_follow_through(conn, now):
    """For each list: of the designs advised at least MIN_AGE_DAYS ago, how many were put on the order list or ordered within
    FOLLOW_DAYS, how fast, and how much sold meanwhile in the ones nothing was done about."""
    result = {}
    adds = {}
    for key, at in conn.execute("SELECT item_key, at_utc FROM stock_action_log WHERE action IN ('add', 'add_many') AND item_key IS NOT NULL"):
        adds.setdefault(key, []).append(at)
    orders = {}
    for key, at in conn.execute("SELECT item_key, ordered_at_utc FROM restock_orders"):
        orders.setdefault(key, []).append(at)
    young = _stamp(now - timedelta(days=MIN_AGE_DAYS))
    for name in ADVICE_LISTS:
        handled_days, handled_sold, ignored_sold, ignored_units, total = [], [], [], [], 0
        for key, first_seen, in_stock, sold in conn.execute(
                "SELECT item_key, first_seen_utc, in_stock_first, sold_first FROM stock_advice_log WHERE list = ? AND first_seen_utc <= ?",
                (name, young)):
            total += 1
            start = _parse(first_seen)
            end = _stamp(start + timedelta(days=FOLLOW_DAYS))
            times = [t for t in adds.get(key, []) + orders.get(key, []) if first_seen <= t <= end]
            if times:
                handled_days.append((_parse(min(times)) - start).total_seconds() / 86400.0)
                handled_sold.append(sold)
            else:
                ignored_sold.append(sold)
                if start + timedelta(days=FOLLOW_DAYS) <= now:
                    ignored_units.append(_sales_after(conn, key, first_seen[:10], end[:10]))
        result[name] = {"judged": total, "handled": len(handled_days), "ignored": len(ignored_sold),
                        "median_days_to_handle": _median(handled_days), "median_sold_handled": _median(handled_sold),
                        "median_sold_ignored": _median(ignored_sold), "units_sold_while_ignored": sum(ignored_units),
                        "ignored_with_sales": sum(1 for n in ignored_units if n > 0), "ignored_judged": len(ignored_units)}
    return result


def _ordered_without_advice(conn, now):
    """Designs the owner ordered although the page had not listed them (only orders after the log began are judged)."""
    first = conn.execute("SELECT MIN(first_seen_utc) FROM stock_advice_log").fetchone()[0]
    if first is None:
        return {"orders": 0, "unadvised": 0, "top": []}
    total, missed = 0, []
    for key, name, qty, at in conn.execute(
            "SELECT item_key, item_name, qty_ordered, ordered_at_utc FROM restock_orders WHERE ordered_at_utc >= ? ORDER BY ordered_at_utc", (first,)):
        total += 1
        before = _stamp(_parse(at) - timedelta(days=FOLLOW_DAYS))
        if conn.execute("SELECT 1 FROM stock_advice_log WHERE item_key = ? AND first_seen_utc <= ? AND last_seen_utc >= ? LIMIT 1",
                        (key, at, before)).fetchone() is None:
            missed.append((name or key, qty))
    return {"orders": total, "unadvised": len(missed), "top": missed[:10]}


def _quantity_choices(conn):
    equal = higher = lower = 0
    ratios = []
    for detail, qty in conn.execute("SELECT detail, qty FROM stock_action_log WHERE action IN ('add', 'add_many') AND qty IS NOT NULL AND detail IS NOT NULL"):
        try:
            suggested = json.loads(detail).get("suggested")
        except ValueError:
            continue
        if not isinstance(suggested, int) or suggested <= 0:
            continue
        equal, higher, lower = equal + (qty == suggested), higher + (qty > suggested), lower + (qty < suggested)
        ratios.append(qty / float(suggested))
    changes = conn.execute("SELECT COUNT(*) FROM stock_action_log WHERE action = 'update_qty'").fetchone()[0]
    return {"judged": equal + higher + lower, "same": equal, "more": higher, "fewer": lower, "median_ratio": _median(ratios), "later_changes": changes}


def _deliveries(conn):
    same = short = more = 0
    lead, late = [], []
    for ordered, received, expected, qty_o, qty_r in conn.execute(
            "SELECT ordered_at_utc, received_at_utc, expected_date, qty_ordered, qty_received FROM restock_orders WHERE status = 'received'"):
        if qty_r is not None:
            same, short, more = same + (qty_r == qty_o), short + (qty_r < qty_o), more + (qty_r > qty_o)
        a, b = _parse(ordered), _parse(received)
        if a and b:
            lead.append((b - a).total_seconds() / 86400.0)
            if expected:
                late.append((b.date() - datetime.strptime(expected[:10], "%Y-%m-%d").date()).days)
    return {"received": same + short + more, "same": same, "short": short, "more": more, "median_lead_days": _median(lead),
            "with_expected": len(late), "median_days_after_expected": _median(late), "on_time": sum(1 for d in late if d <= 0)}


def _chances(conn, now):
    """Were the chances right? For designs that came on Order first at least 30 days ago: of each verdict, how many sold in those 30
    days and how many the shop bought. A design that was never restocked cannot sell, so those are counted apart."""
    result = {name: {"judged": 0, "said": 0, "bought": 0, "on_shelf": 0, "sold": 0} for name in stock_policy.VERDICTS}
    for key, first_seen, in_stock, percent in conn.execute(
            "SELECT item_key, first_seen_utc, in_stock_first, chance_first FROM stock_advice_log WHERE list = 'first' AND chance_first IS NOT NULL "
            "AND first_seen_utc <= ?", (_stamp(now - timedelta(days=30)),)):
        row = result[stock_policy.verdict(percent / 100.0)]
        start, end = first_seen[:10], _stamp(_parse(first_seen) + timedelta(days=30))[:10]
        bought = conn.execute("SELECT 1 FROM purchase_lines WHERE item_key = ? AND kind = 'purchase' AND day >= ? AND day <= ? LIMIT 1", (key, start, end)).fetchone()
        row["judged"] += 1
        row["said"] += percent
        row["bought"] += bool(bought)
        if bought or in_stock:
            row["on_shelf"] += 1
            row["sold"] += _sales_after(conn, key, start, end) > 0
    return result


def _asked(conn):
    """What customers asked for and did not find, most asked first."""
    found = {}
    for key, detail in conn.execute("SELECT item_key, detail FROM stock_action_log WHERE action = 'asked' ORDER BY id"):
        try:
            data = json.loads(detail or "{}")
        except ValueError:
            data = {}
        row = found.setdefault(key, {"name": data.get("name") or key, "times": 0, "known": bool(data.get("known"))})
        row["times"] += 1
    return sorted(found.values(), key=lambda row: (-row["times"], row["name"]))


def _set_aside(conn):
    """{reason: {"count", "sold_after"}}: designs answered "Not now", and how many of them sold anyway in the 30 days after."""
    found = {}
    for key, at, detail in conn.execute("SELECT item_key, at_utc, detail FROM stock_action_log WHERE action = 'aside'"):
        try:
            reason = json.loads(detail or "{}").get("reason") or "?"
        except ValueError:
            reason = "?"
        row = found.setdefault(reason, {"count": 0, "sold_after": 0})
        row["count"] += 1
        after = (_parse(at) + timedelta(days=1)).strftime("%Y-%m-%d")
        row["sold_after"] += _sales_after(conn, key, after, (_parse(at) + timedelta(days=30)).strftime("%Y-%m-%d")) > 0
    return found


def _late_bills(conn):
    """How long after their date purchase bills reach the site."""
    middle, most, bills = [], 0, 0
    for detail, in conn.execute("SELECT detail FROM stock_action_log WHERE action = 'bills'"):
        try:
            data = json.loads(detail or "{}")
        except ValueError:
            continue
        bills += data.get("bills", 0)
        middle += [data.get("days_late", 0)] * data.get("bills", 0)
        most = max(most, data.get("most", 0))
    return {"bills": bills, "median_days": _median(middle), "most": most}


def build_report(conn, now=None):
    now = _now(now)
    since = _stamp(now - timedelta(days=28))
    report = {"as_of": _stamp(now)}
    first, last, episodes = conn.execute("SELECT MIN(first_seen_utc), MAX(last_seen_utc), COUNT(*) FROM stock_advice_log").fetchone()
    report["advice"] = {"first": first, "last": last, "episodes": episodes,
                        "by_list": _count_by(conn, "SELECT list, COUNT(*) FROM stock_advice_log GROUP BY list")}
    report["actions"] = {"total": _count_by(conn, "SELECT action, COUNT(*) FROM stock_action_log GROUP BY action"),
                         "last_28_days": _count_by(conn, "SELECT action, COUNT(*) FROM stock_action_log WHERE at_utc >= ? GROUP BY action", (since,)),
                         "days_with_actions": conn.execute("SELECT COUNT(DISTINCT substr(at_utc, 1, 10)) FROM stock_action_log").fetchone()[0]}
    tabs = {}
    for detail, in conn.execute("SELECT detail FROM stock_action_log WHERE action = 'view' AND at_utc >= ?", (since,)):
        try:
            tab = json.loads(detail or "{}").get("tab", "?")
        except ValueError:
            tab = "?"
        tabs[tab] = tabs.get(tab, 0) + 1
    report["views_last_28_days"] = tabs
    report["follow_through"] = _advice_follow_through(conn, now)
    report["ordered_without_advice"] = _ordered_without_advice(conn, now)
    report["quantities"] = _quantity_choices(conn)
    report["deliveries"] = _deliveries(conn)
    report["chances"] = _chances(conn, now)
    report["asked"] = _asked(conn)
    report["set_aside"] = _set_aside(conn)
    report["late_bills"] = _late_bills(conn)
    return report


def _pct(part, whole):
    return "%d%%" % round(100.0 * part / whole) if whole else "n/a"


def _num(value, digits=1):
    return "n/a" if value is None else ("%." + str(digits) + "f") % value


VERDICT_NAMES = {"now": "Order now", "worth": "Worth ordering", "wait": "Can wait"}
ASIDE_NAMES = {"enough": "Have enough", "later": "Not now", "stop": "Stop ordering"}
LIST_NAMES = {"first": "Order first", "sold": "To replace / Sold out", "last": "Last piece"}


def format_report(report):
    out = ["STOCK PAGE LEARNING REPORT  (as of %s UTC)" % report["as_of"], ""]
    advice = report["advice"]
    if not advice["episodes"]:
        out.append("The page has not noted any advice yet. Open Needs restocking once and run this again.")
        return "\n".join(out)
    out += ["COVERAGE",
            "  advice noted from %s to %s UTC (it is noted when the page is opened, at most every 20 minutes)" % (advice["first"], advice["last"]),
            "  designs advised: " + ", ".join("%s %d" % (LIST_NAMES[n], advice["by_list"].get(n, 0)) for n in ADVICE_LISTS),
            "  admin actions logged: %d on %d different days" % (sum(report["actions"]["total"].values()), report["actions"]["days_with_actions"]), ""]
    out.append("WAS THE ADVICE USED?  (designs advised at least %d days ago; 'handled' = put on the order list or ordered within %d days)" % (MIN_AGE_DAYS, FOLLOW_DAYS))
    for name in ADVICE_LISTS:
        f = report["follow_through"][name]
        out.append("  %-12s %d judged, %d handled (%s), median %s days to handle" % (
            LIST_NAMES[name], f["judged"], f["handled"], _pct(f["handled"], f["judged"]), _num(f["median_days_to_handle"])))
        if f["ignored"]:
            out.append("               %d not handled; median sold in 90 days: handled %s, not handled %s" % (
                f["ignored"], _num(f["median_sold_handled"], 0), _num(f["median_sold_ignored"], 0)))
        if f["ignored_judged"]:
            out.append("               of the not handled ones, %d of %d sold something in the next %d days (%d pieces in all)" % (
                f["ignored_with_sales"], f["ignored_judged"], FOLLOW_DAYS, f["units_sold_while_ignored"]))
    o = report["ordered_without_advice"]
    out += ["", "ORDERED WITHOUT THE PAGE ADVISING IT  (orders since the log began)",
            "  %d of %d orders were for designs the page had not listed (%s)" % (o["unadvised"], o["orders"], _pct(o["unadvised"], o["orders"]))]
    for name, qty in o["top"]:
        out.append("    %s x%s" % (name, qty))
    q = report["quantities"]
    out += ["", "QUANTITY  (suggested against chosen, when a design was put on the order list)"]
    if q["judged"]:
        out.append("  %d judged: same %s, more %s, fewer %s; median chosen/suggested %s; %d quantities changed afterwards" % (
            q["judged"], _pct(q["same"], q["judged"]), _pct(q["more"], q["judged"]), _pct(q["fewer"], q["judged"]), _num(q["median_ratio"], 2), q["later_changes"]))
    else:
        out.append("  nothing judged yet")
    d = report["deliveries"]
    out += ["", "DELIVERIES"]
    if d["received"]:
        out.append("  %d received: same quantity %s, short %s, more %s; median %s days from order to delivery" % (
            d["received"], _pct(d["same"], d["received"]), _pct(d["short"], d["received"]), _pct(d["more"], d["received"]), _num(d["median_lead_days"])))
    if d["with_expected"]:
        out.append("  %d had an expected date: %s arrived on time or early, median %s days after the expected date" % (
            d["with_expected"], _pct(d["on_time"], d["with_expected"]), _num(d["median_days_after_expected"])))
    if not d["received"] and not d["with_expected"]:
        out.append("  nothing received yet")
    out += ["", "WERE THE CHANCES RIGHT?  (Order first, designs listed at least 30 days ago)"]
    judged = [name for name in stock_policy.VERDICTS if report["chances"][name]["judged"]]
    for name in judged:
        c = report["chances"][name]
        out.append("  %-17s %d designs, chance given %d%% on average; the shop bought %s; of the %d on the shelf %s sold within 30 days" % (
            VERDICT_NAMES[name], c["judged"], round(c["said"] / float(c["judged"])), _pct(c["bought"], c["judged"]), c["on_shelf"], _pct(c["sold"], c["on_shelf"])))
    if not judged:
        out.append("  too early to say: this needs designs listed 30 days ago or more")
    out += ["", "CUSTOMERS ASKED FOR  (not in the shop at the time)"]
    out += ["  %dx %s%s" % (row["times"], row["name"], "" if row["known"] else "   (not a design the site knows)") for row in report["asked"][:15]] or ["  nothing noted yet"]
    out += ["", "SET ASIDE WITH 'NOT NOW'"]
    out += ["  %-14s %d designs, %d of them sold in the 30 days after" % (ASIDE_NAMES.get(reason, reason), row["count"], row["sold_after"])
            for reason, row in sorted(report["set_aside"].items())] or ["  none"]
    late = report["late_bills"]
    out += ["", "PURCHASE BILLS", "  %d new bills seen; they reached the site %s days after their date (middle one), the latest %d days after" % (
        late["bills"], _num(late["median_days"], 0), late["most"]) if late["bills"] else "  no new bills seen since this was added"]
    acts = report["actions"]["last_28_days"]
    out += ["", "USE IN THE LAST 28 DAYS",
            "  " + (", ".join("%s %d" % (k, v) for k, v in sorted(acts.items())) or "no actions"),
            "  tab views: " + (", ".join("%s %d" % (k, v) for k, v in sorted(report["views_last_28_days"].items())) or "none")]
    return "\n".join(out)
