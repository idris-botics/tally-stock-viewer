# Sales sync (shop PC to the website)

The feeder on the shop PC already sends **stock** to the website every few minutes. After the next `SHOP_UPDATE.bat` it also sends **sales**: what sold and what came back (credit notes), item by item. The website uses it for Stock Management (Order first, Sold out, Last piece, Cars running thin, Slow stock).

## How it works, in 10 lines

1. The sync asks Tally for **one whole calendar month at a time** (for example "October 2026"). Tally cannot be trusted with other kinds of date questions, so it is never asked any.
2. It asks only for sales slips and credit notes. Tally itself decides which slips count, by their base type, so renamed voucher types (SALES-HO, Sales Gst, MEESHO SALES ...) are found correctly. Delivery notes, purchases and stock journals are left out.
3. **It only asks Tally again when the stock moved.** The feeder already notices when the stock it exports changes. The sync re-reads the current month when the stock has moved since its last read and at least 30 minutes have passed, and in any case at least every 2 hours. On a quiet day or at night Tally is hardly asked at all. If nothing changed in the month, **nothing is sent** to the website (it only sends again once a day, as a safety net).
4. **History loads newest first, quickly**: last month, then the month before, and so on, down to 365 days back, **one past month a cycle** (every 3 minutes), shop open or not, so a year of sales takes under an hour. The website always has one unbroken stretch of months that ends with the current month. Once it is complete everything slows down again (next point).
5. **Once a day** (after 03:00, or when the PC is next on) it re-reads the two months before the current one and sends the ones that changed. This catches slips that were edited or deleted in Tally. In shop hours these are **an hour apart**.
6. It reads **at most one month per feeder cycle**, after the stock push, and only when that stock push worked. Purchases use only cycles in which the sales had nothing to read. The first cycle after a start does nothing.
7. If Tally is closed or slow, or the website says no, it logs one quiet line and backs off. The stock feeder is never affected.
8. If reading a month takes longer than 15 seconds, it reads less often and warns in the log: the current month's 30 minutes stretch up to 4 hours, and the gap between past months becomes at least 10 minutes (20 after one slow read), doubling up to 4 hours, **at any time of day**. It goes back to normal when Tally is fast again. This spaces the pauses out; it cannot shorten a read that is already running.
9. Progress is kept in `data/sales_sync_state.json` (small, written safely). Switching the PC off or restarting the feeder does not lose finished months. Delete that file to load the history again from scratch. A missing or damaged file just starts fresh.
10. `SALES_SYNC=off` in `.env` switches it (and the purchases) off completely.

## What is sent, and what is never sent

Only this, per line: an anonymous voucher key (it cannot be turned back into the voucher), the day, `sale` or `return`, the item name, a whole number of pieces, and a one-way hash of the company name.

**NEVER sent or logged:** customer or party names, ledger names, amounts, rates, narration, voucher numbers, GUIDs in clear.

Tally hands over the whole slip when it answers (party names and amounts included). The sync reads only the date, the type flags, the cancelled and optional flags, the GUID, the voucher number and the item name and quantity lines. Everything else is dropped on the spot: it is never stored, logged or sent, and a test proves it. The log shows only counts and months, never item names.

## Settings (in the feeder's `.env`)

| Setting | Default | Meaning |
|---|---|---|
| `SALES_SYNC` | `on` | `on`, `off` (nothing happens, Tally is never asked) or `dryrun` (reads Tally and logs what it would send, sends nothing, saves nothing) |
| `SALES_BACKFILL` | `on` | `on` loads the past history, slowly; `off` skips it but still syncs the current month and the daily re-check of the two months before it. Switching it off and on again starts the history again from last month. The shop updater asks for this choice on first use. |
| `SALES_BACKFILL_DAYS` | `365` | how far back history goes (1 to 400) |
| `SALES_READ_AT` | `00:00` | the time (shop PC time) from which the sales history is brought up to date, **once a day**: the current month is read, then the earlier months are re-checked. `00:00` (the default) means the first cycle of each new day in which Tally answers, so when Tally is opened in the morning and yesterday's sales are complete; `18:50` would wait for the evening instead. Through the day the stock numbers (sent all day) are the live picture and the history lags by the day. Leave it empty (`SALES_READ_AT=`) to read the current month every `SALES_INCREMENTAL_MINUTES` instead. Setting `SALES_INCREMENTAL_MINUTES` without `SALES_READ_AT` also means "every N minutes" |
| `SALES_INCREMENTAL_MINUTES` | `30` | only when `SALES_READ_AT` is empty: how often the current month is re-read |
| `SALES_NIGHTLY_HOUR` | same hour as `SALES_READ_AT` (`3` when that is empty) | hour (0 to 23, shop PC time) after which the daily re-check is due |
| `SALES_SHOP_HOURS` | `10:00-19:30` | when the shop is open (Monday to Saturday, shop PC time; Sunday counts as closed). It slows only the daily re-check (and a history gap you set yourself). Leave it empty (`SALES_SHOP_HOURS=`) and the shop never counts as open. The current month is read once a day after `SALES_READ_AT` (in the interval mode: whenever the stock moved) |
| `SALES_BACKFILL_EVERY_MINUTES` | `2` | while the history is loading: the least minutes between two past months in shop hours (1 to 1440). With the default, one is read every feeder cycle. `30` or `60` is much gentler |
| `PURCHASE_SYNC` | `on` | `on`, `off` or `dryrun`: the same for purchases and debit notes (what came in). `SALES_SYNC=off` switches them off too |
| `SALES_OLDER_YEARS` | `on` | send an older year's history while its company is selected in Tally (below). `off` only pauses the stock while it is selected |

Once remote updates are installed ([REMOTE_UPDATE.md](REMOTE_UPDATE.md)), you can change `SALES_SYNC`, `SALES_BACKFILL` and the other `SALES_*` settings from your laptop, and it restarts the feeder for you. For example `tools\shop_release.py new --set SALES_SYNC=off`.

## Purchases (what came in)

The same steps, paced the same way, for **purchase vouchers and debit notes**, kept separately on the website. They show when a design arrived and how many came, so Slow stock does not call a new arrival slow, and rows can say when a design was last bought. Only the day, `purchase` or `purchase_return`, the item name, a whole quantity, an anonymous key and the company hash are sent: **no supplier, price or amount**.

Checked on the laptop's company for October 2026 against Tally's own Stock Summary: sales slips gave 796 units against 801 outwards (97% of designs exact); purchase vouchers gave 627 against 626 inwards (304 of 305 designs exact). Delivery notes are **not** read: adding them made the match worse, because the sales slip is what moves the stock.

## Older years (one Tally company per year)

The shop starts a new Tally company each year. To send an old year:

1. At a quiet time (the website's stock does **not** update meanwhile), in Tally on the shop PC **select the old year's company** and leave it open.
2. The feeder notices within a minute. It stops sending stock, and sends that company's sales, then its purchases, one month a minute (a year takes about half an hour). `logs/feeder.log` shows `Older year: sales 2026-03 sent ...` and finally `its history has been sent`.
3. **Select the current company again.** Stock resumes by itself. Check the website's Sales data box.

How it stays safe:

* No request ever names a company; only the **selected** one is read. (Asking TallyPrime for a company that is not loaded crashes it.)
* A company counts as older only if its last entry is more than 45 days before the current company's, or its books begin earlier and it also ends earlier. Anything unclear counts as current, so stock keeps flowing as before.
* Only a company whose name matches the shop's (ignoring years) is sent. Any other older company only pauses the stock.
* The website takes an older year only for days **before** the current company's first slip, and the current company's empty months can no longer wipe it.
* If Tally is closed half way, select the old company again later: finished months are remembered.

**Tested:** the pretend-Tally tests and the real feeder with a pretend older company. **Not tested with a real second company** (the laptop has only one): watch the first real run.


## Why whole months, and not smaller pieces

Smaller requests do not make Tally much quicker, because most of the time goes before it returns anything. Measured on a copy of the company on a laptop (October 2026, 1 December 2026, middle of three runs): a request that matched nothing took 1.7 s, one day 1.9 s, one week 2.1 s, the whole month (372 slips) 2.3 s. Asking day by day would take about 25 times as long in total for the same month. So the load is spread out in **time** instead. The shop PC may be slower than the laptop: the log shows how long each read took.

## Tally's period (Alt+F2)

An older Tally only gives vouchers inside the period it is showing, whatever the company holds. That period goes back to the current financial year (1 April) every time Tally is restarted.

Each month the feeder asks for names that month's first and last day. The upgraded TallyPrime answers for those days even when its own period starts later: checked on 10 December 2026 on the laptop, with the period at 1 April 2026, every 2025 month came back exactly as when the period covered it. So the feeder loads the history back to the day the company's books begin (never more than 60 months), newest first, one month per cycle, sales and purchases. Nothing has to be changed in Tally.

In every cycle the feeder also asks Tally, in one very small request, which period it is showing, and writes a line in `logseeder.log` when that changes ("Tally is showing the period 2026-04-01 to 2027-03-31").

It is safe on an older Tally that ignores the dates: a month before its period comes back empty, and an empty answer for a month outside Tally's period is never sent. The earlier months then arrive only after someone presses Alt+F2 and chooses an earlier start. Months already loaded always stay on the website.

## Check the whole feeder on your laptop before a release

Double-click `tools\dev\FEEDER_LOCAL_CHECK.bat` with Tally open (company loaded, HTTP server on port 9000). It runs the **real feeder** against your Tally and a throw-away copy of the website, waits (about 8 minutes) until the sales and purchase histories are sent, then reads every month from Tally itself and compares units by month. The last line says `OVERALL: PASS` or `OVERALL: FAIL`, and `Nothing was sent to any real website.` Checked on 2 December 2026: every month identical, 2,858 stock designs, no warnings.

## Check it on your laptop (no settings to edit)

Open the company in Tally Prime. A copy of the real company is fine: Tally Prime Educational only limits **entering** vouchers to the 1st, 2nd and last day of a month; reading old vouchers works. Switch on its HTTP server on port 9000.

1. Double-click `tools\dev\SALES_LOCAL_CHECK.bat`, wait about a minute, and send the screenshot or the text.
2. It starts a throw-away copy of the website in a temporary folder (own database, test token), runs the real sales sync against your real Tally, and reads back what the throw-away website stored. It prints one line per step, a table per month with PASS or FAIL, and the totals. The last line says `OVERALL: PASS` or `OVERALL: FAIL`.
3. It never reads your `.env`, never touches your real data folder, never contacts the real website, and deletes its temporary files when it finishes. The last line always says `Nothing was sent to any real website.`
4. It also writes the per-item list of the last full month to a text file and prints where (a path in the Windows temp folder). Open it to compare item by item with Tally.

To compare with Tally by hand: run `tools\shop\SALES_PROBE.bat`. It reads the last 3 calendar months and prints one row per month (sale vouchers, credit notes, sold, returned, net, items, seconds, bytes) and the first 15 lines of the newest month. In Tally open Stock Summary, press F12 and set Show Goods Inwards and Show Goods Outwards to Yes, pick one full past month, and look at the Outwards quantities. Credit notes show as negative outwards, so Tally's Outwards equals the probe's **net**. Tally's Stock Summary also counts delivery notes, which the sync leaves out on purpose, so a difference of that size is expected.

## Go live on the shop PC

The sync reads its `SALES_*` settings **once, when the feeder starts**. After you change a line in the shop's `.env` you must restart the feeder, or nothing changes. To restart it: double-click `SHOP_UPDATE.bat` again (it stops and starts the feeder and checks it pushed), or open Task Scheduler, right-click the feeder task and choose End, then right-click it again and choose Run.

1. Update the shop PC with `SHOP_UPDATE.bat`. On first use, choose whether the past history should be loaded. With no `SALES_SYNC` line in `.env` the sync is **on**, so do step 2 before this update if you want to watch it first.
2. Open the shop's `.env` (in the feeder folder, the one with `feeder.py`), add the line `SALES_SYNC=dryrun`, save it, and restart the feeder as described above. Look at `logs/feeder.log` for one day. You should see lines like `Sales sync (dry run): incremental 2026-11 read 146 lines ... would push them`. Nothing is sent in this mode. **A dry run changes nothing:** it saves no progress, so you can leave it on for as long as you like, and switching to `on` afterwards starts from the very beginning.
3. When the log looks right, change that line to `SALES_SYNC=on` (or delete the line), save, and restart the feeder. After a few minutes the Sales data box on the Stock Management page starts to fill, newest month first.
4. If Tally ever feels slow while the history loads, change the line to `SALES_SYNC=off`, save, and restart the feeder. The stock feeder is not affected either way.

## What the log lines mean (logs/feeder.log)

- `Sales sync: incremental 2026-11 pushed 146 lines (read 3.1 s, 0.5 MB)` (also `backfill` and `nightly`): a month was read and sent. The numbers are how long Tally took to answer and how much it sent.
- `Sales sync: incremental 2026-11 unchanged, no push (146 lines, read 3.1 s, 0.5 MB)`: the month is the same as the last time, so nothing was sent. This is the normal quiet state.
- `Sales sync: backfill complete (365 days)`: the history is fully loaded.
- `Sales sync: off`: the setting is off.
- `Sales sync: Tally is not reachable; will try again`: Tally is closed or its HTTP server is off. Nothing to do; it tries again by itself.
- `Sales sync: Tally was too slow to read 2026-10; will try again`: Tally did not answer within 2 minutes. It is not asked again at once.
- `Sales sync: Tally needed 18 s to read a month; the incremental interval is now 60 minutes`: Tally is slow (more than 15 seconds), so the sync reads less often. Logged at most once an hour.
- `Sales sync: could not read the company name from Tally; nothing is sent until it can`: Tally has no company open.
- **404** `Sales sync: waiting for the website to be updated`: the website does not have the sales route yet. The sync waits an hour and tries again. Nothing to do on the shop PC.
- **409** `Sales sync refused: company differs from the one the website already knows`: the website remembers the first Tally company it received. The sync stops for 24 hours. If the shop really moved to another Tally company (for example a new financial-year company), an admin resets the company pin in the Sales data box on the Stock Management page, and the sync then continues.
- **422** `Sales sync refused by the website (422): ...`: the website refused a push and says why (for example it would remove most of the stored lines). It is logged at most once an hour and the sync backs off. Tell the developer the reason shown.
- `Sales sync error: <name>`: an unexpected problem inside the sales step. The stock feeder keeps running. Logged at most once every 10 minutes.

## What to watch at the shop after the update

Reading sales is much lighter than the stock export (about a third of its time), and it is spread out, but the shop PC may be slower than a laptop. For the first days look for these two signs:

1. **Staff noticing Tally pause** for a few seconds about every half hour while stock is moving, or for several minutes in the evening while the history loads.
2. **The log**: a line `Sales sync: Tally needed N s to read a month` in `logs/feeder.log`, or the existing `Item stock export completed in X s` lines getting slower than before the update.

If Tally ever lags, put `SALES_SYNC=off` in the shop's `.env`, save, and restart the feeder (see above). The stock feeder is not affected either way, and you can switch the sales sync on again later.

## If something looks wrong

- Nothing in the log: check `SALES_SYNC` is not `off`, and that stock pushes are succeeding (sales only run after a good stock cycle).
- The company name changed (for example a new financial-year company): the sync stops with the 409 line above until an admin resets the company pin in the Sales data box.
- Quantities with decimals (metres, kilos) are rounded down to whole units; the probe shows how many.
