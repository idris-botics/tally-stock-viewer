"""The judgement behind "Order first": how likely is a design to sell in the next 30 days if it is on the shelf, and what to say about it.

It is a small formula with three facts anyone can check, not a black box:
  recent   pieces sold in the last 90 days, each counted half as much for every 30 days since (at most DAY_CAP a day, so one
           bulk bill cannot pass for steady selling)
  days     on how many different days it sold in the last year
  buys     on how many different days the shop bought it in the last year

The weights were learned from the shop's own books (April 2025 to December 2026) with tools/stock_policy_train.py, which also
scores them on later weeks they were not learned from; docs/RUNBOOK.md section 16 has the results and how to learn them again.
This module only computes: it reads no database and never raises on odd numbers."""
import math

VERSION = "2026-12-30"
WEIGHTS = {"base": -2.072, "recent": 1.069, "days": 0.332, "buys": 0.488}
DAY_CAP = 5
HALF_LIFE_DAYS = 30
MIN_HISTORY_DAYS = 330              # "in the last year" needs about a year of records; with less the page uses its plain rule

ORDER_NOW = 0.70
WORTH_IT = 0.50
ADD_FROM = 0.60                     # a design below the "sold at least" setting is still listed from this chance on

VERDICTS = ("now", "worth", "wait")


def recent_weight(units, age_days):
    return min(DAY_CAP, max(0, units)) * 0.5 ** (max(0, age_days) / float(HALF_LIFE_DAYS))


def features(recent, days, buys):
    return (math.log1p(max(0.0, recent)), math.log1p(max(0, days)), math.log1p(max(0, buys)))


def chance(recent, days, buys, weights=None):
    """0..1 in whole percents: the chance that a design like this sells within 30 days when it is in stock."""
    w = weights or WEIGHTS
    a, b, c = features(recent, days, buys)
    score = w["base"] + w["recent"] * a + w["days"] * b + w["buys"] * c
    return round(1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, score)))), 2)


def verdict(value):
    return "now" if value >= ORDER_NOW else "worth" if value >= WORTH_IT else "wait"


def _times(n):
    return "once" if n == 1 else "twice" if n == 2 else "%d times" % n


def why(days, buys, asked=0, last_sold=None, days_since=None):
    """One short sentence of facts, never a promise. `last_sold` is a date already written for people."""
    if days <= 0:
        text = "No sale in a year"
    else:
        text = "Sold on %d different days in a year" % days if days > 1 else "Sold on one day in a year"
        if buys:
            text += ", bought %s" % _times(buys)
        if days_since is not None and days_since > 45 and last_sold:
            text += ", but none since %s" % last_sold
    if asked:
        text = "Customers asked %s lately. " % _times(asked) + text
    return text + "."


QTY_WHY = {
    "usual": "%d is what you usually buy.",
    "level": "%d brings it back to its usual level.",
    "month": "%d is about a month of sales.",
    "one": "%d is a careful start.",
}


def qty_why(kind, qty):
    return QTY_WHY[kind] % qty


def replace_why(need, qty, ordered=False):
    """One out, one in: `need` pieces went out and are neither back nor on order. `qty` is suggested: more than `need` when the design is
    one to order now and the shop usually buys more of it. Short, because the row already says how many were sold."""
    if need <= 0:
        return "Already replaced; " + ("1 extra, as it keeps selling." if qty == 1 else "you usually buy %d." % qty)
    text = "%d more sold since you ordered" % need if ordered else "%d to replace" % need
    if qty != need:
        text += "; you usually buy %d" % qty if qty > need else "; %d is a start, change it if you want more" % qty
    return text + "."
