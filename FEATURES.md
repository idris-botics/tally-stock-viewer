# Tally Stock Viewer - What This Actually Is

A stock/catalog system that connects to Tally Prime, matches product
photos to stock items, shows a searchable live catalog to dealers and admins, and helps the admin
decide what to order - built and run by one person. Since late 2026 it runs as **two parts**: the
website on Render (all data, logins and photos) and a small *feeder* on the shop's Tally PC that
sends stock and sales to it (see `SOFTWARE_DEEP_DIVE.md` section 0). The original single-office-PC mode
is kept as a backup. To set it up for another company, see `docs/NEW_COMPANY.md`.

This list was brought up to date on 2026-12-27; the sections after "Cloud deployment" describe what
was added between October and December 2026.

## Features

**Tally integration**
- Pulls car master, hierarchy, and stock quantities directly from Tally Prime over HTTP/XML
- Stock export is a single TDL collection request per cycle (measured production runs put the old three-request cycle at ~20-27s of Tally engine work and the replacement at ~1.5-5s depending on load — the old detailed Stock Summary visibly stalled Tally Prime every refresh)
- Stock quantities auto-refresh every 3 minutes while the app runs (`TALLY_EXPORT_INTERVAL`, default 180s); a one-time full refresh (car master + hierarchy + stock) also runs ~45 seconds after every app start, plus manual `Update Stock` / `Full Refresh` buttons
- Falls back to the last cached export if Tally is offline, instead of breaking the page
- "Last updated" timestamp turns red live if data goes stale (no refresh in 180s); if it's been stale for a full 15 minutes with a real refresh failure behind it, a clear banner (plus a short matching hint) explains the likely reason in plain language (Tally closed, Tally slow, multiple Tally windows open) - both clear themselves automatically once a refresh succeeds again, and neither one shows falsely right after a restart or during a brief retry-able blip
- Detects multiple running Tally instances before each export and surfaces a clear on-screen message instead of a cryptic failure
- Cars deleted from Tally disappear from the dropdown instead of showing hundreds of wrong cross-car designs

**Stock catalog**
- Searchable stock browser with car/model filtering
- Role-aware views: admin sees everything, customers see a read-only view
- Tally shelf-location codes (`* M-20`, `****H-4****`, ...) are stripped from car names everywhere a human reads them, while the raw names keep driving search and matching

(An earlier pricing feature — global base prices plus per-customer overrides — was removed; leftover `base_prices`/`customer_prices` tables still exist in the database but nothing uses them.)

**Image matching / training workflow**
- Heuristic matcher suggests likely stock items for unmapped photos (stock-code extraction, folder-name similarity, history of past confirmations)
- Live "currently matched image" preview while picking a stock item, so admins can visually confirm before saving
- One image per stock item enforced automatically - confirming a new match silently retires the old one (but one image can serve many stock items)
- Bulk Match screen: confirm one photo against hundreds of stock items at once - find them by text search or by auto-derived product category (type + color, e.g. "7D MAT / BLACK-TAN"), tick, confirm. Built for floor mats and curtains where the same photo applies across car variants
- Direct photo upload from the training screen (validated for type/size, auto-creates the car folder, auto-confirms the match) - no manual file copying + rescanning required
- A Category picker sits right next to Confirm Match and Upload Image in Training Mode, so an admin can set/change/clear a stock item's material-tier category (see below) at the exact moment they confirm its photo, instead of a separate trip to Assign Category
- "Add Image" button on every design card jumps to Training Mode with the car and stock item pre-selected - confirming a match on that visit now sends the admin straight back to that car's design list on the main page instead of leaving them in Training Mode's own next-image flow
- Share Images mode on the main page sends selected images through share-ready endpoints backed by cached derivatives in `data/share_cache/`
- Auto rescans the image folder on every startup, plus a manual rescan button - rescanning is a true two-way sync: it also detects database rows whose file was deleted from disk and offers to remove them (with an expandable list of the exact files and any linked stock item, and a safety threshold that blocks removal if a suspiciously large share of the catalog looks missing at once - e.g. a disconnected image drive)
- The image scanner accepts `.jfif` files alongside the other supported image formats

**Material-tier categorization**
- Every design can be tagged with a material-tier category (Pearl, Pearl Designer, Pearl Deluxe, Saka, Ruby, Napa Deluxe, Napa Designer out of the box - the list itself is admin-editable, see below) through a continuous "Manage Categories" session on the main page - pick a category, tick items, apply; the batch saves immediately and the session stays open for the next batch until you click Done, or straight from Training Mode's Category picker while confirming a photo match
- Categorized designs show a compact, color-coded label along the bottom of their thumbnail (full name still available via tooltip and the full-screen view) and are grouped by category on both the admin and customer views, uncategorized items last
- The category list is admin-editable: add, rename, merge (when a rename collides with an existing name), delete, reorder, and override a category's auto-generated abbreviation - a lightweight "Category Settings" modal handles the everyday cases, with reorder and abbreviation override in the System panel
- Shared images can carry a burned-in category badge in the corner (full category name, sized to fit) alongside the plain share image - regenerated automatically whenever a category is renamed or its badge-drawing logic changes, with a manual "Clear Badge Cache" escape hatch in the System panel for a full sweep on demand

**Prioritized work queue**
- An admin-only work queue - "Needs Category" and "Needs Image Matching" tabs in one panel - ranks every car by how much of its catalog is actually missing, so cars close to fully done surface ahead of cars barely started, instead of an alphabetical or arbitrary list. Each car row also previews the actual item names still outstanding (capped, with a "+N more"), and a category-completion stat sits alongside the existing image-matching stat on the Train Matches dashboard
- Reachable from the main page's More menu (a single "Work Queue" entry); clicking a car jumps straight into the right workflow (the Manage Categories session, or Training Mode) with that car already selected - no manual re-searching
- Kept out of the way by default on the Train Matches page, with its own close control once opened

**Accounts**
- Session-based login, admin and customer roles, access-code auth
- Create / pause / resume / delete customer accounts, individually or in bulk
- Paused accounts are locked out at login with a clear message
- Last-login tracking and an audit log (`account_logs`) for every account action
- Deleting an account no longer 500s while writing its own audit-log entry (the log used to reference the just-deleted user's id, which the database's foreign key correctly rejected on a brand-new insert - the account was actually gone, but the page showed a crash and only caught up after a manual refresh)
- Manage Accounts sits behind its own second password on top of the admin login (session-based, re-entered every new login) - a compromised admin session alone can't reach customer account data
- That second password is stored in the database and changeable in-app (a "Change accounts password" panel on Manage Accounts), not just an `.env` edit + restart - the `.env` value (`ACCOUNTS_ACCESS_PASSWORD`) still always works too, as a permanent recovery key if the in-app one is ever lost or the two drift apart between machines
- Changing that password immediately re-locks every session that had already unlocked Manage Accounts, including the one making the change, not just future logins
- Self-service "Change password" for whoever is logged in, admin or dealer (`/change_password`, requires the current password) - the link itself lives in the System panel topbar, so in practice it's reached by an admin
- An admin can reset a dealer's forgotten access code directly from their row on Manage Accounts (`Reset` button) - the practical "forgot password" path for dealers, since the app has no email/SMS to send a real reset link to; the admin passes on the new code out of band
- Contact-us hints (WhatsApp + phone) shown right next to the error on a failed login, a failed Manage Accounts unlock, or a failed self-service password change

**Deployment / ops**
- One-shot Windows setup script (venv, dependencies, `.env`, desktop shortcuts, auto-start)
- Tray launcher that runs the server, monitors it, and can start a Cloudflare tunnel for public access
- Remote System panel (token-paired devices only): git status, pull-and-restart, restart-app-only, duplicate-image report, log tail, DB backup download, disk/uptime/env read-outs, autostart check, Tally status, a live Tally performance test, badge-cache inspection/clearing, and full cloud-backup control (below) - the office PC can be managed without remote desktop
- Restarts are self-sufficient: a detached relaunch helper brings the server back even if the tray launcher's watchdog is broken or absent; restart buttons refuse to run while a cloud backup sync is actively in progress, instead of killing it mid-file
- Git-based one-command update path that also verifies and repairs the Windows autostart entry on every update
- `/health` endpoint (public/unauthenticated, so an automated platform health check - e.g. Render's - can actually read it), file-based + console logging, self-migrating SQLite schema (no manual DB migration steps when columns are added - even a table-level constraint removal runs as an automatic, backed-up rebuild)
- `robots.txt` disallows all crawling and every response carries hardening headers (`Referrer-Policy`, `Permissions-Policy`, `X-Robots-Tag`, plus HSTS once the deployment is confirmed to be HTTPS-only) - this is a private admin/customer catalog, not a public site, so it's kept out of search indexes regardless of what domain fronts it
- Every JSON API response carries `Cache-Control: no-store` by default (previously only two endpoints did, the rest were left to browser/CDN defaults) - a POST that changes something is never followed by a stale cached copy of the old state on the very next GET
- Runs unmodified on a PaaS host (Render) as an alternative/addition to the office-PC-plus-tunnel setup: reads the platform's assigned port automatically, binds correctly, and (see "Cloud deployment" below) never has to reach Tally to serve a working site
- A token-authenticated remote rescan endpoint plus a companion push script (`push_new_images.py` / double-click `push_new_images.bat`) let a machine holding the real image folder push newly-added or changed photos straight onto a cloud deployment's disk over SCP and trigger the same rescan Training Mode's button runs - new stock photos reach the live site without opening Training Mode at all. A local manifest tracks what's already been pushed (by path/size/modified-time) so re-runs only send what's new, and the very first run seeds itself from the existing folder instead of re-pushing an already-migrated catalog

**Cloud backup (Google Drive)**
- Incremental, verified backup of the mappings database, every product photo, and the small JSON stock caches to a Google Drive folder - OAuth-authenticated as a real account (not a Service Account, which has no storage quota of its own), one-time browser consent then silent token refresh forever after
- Self-healing against drift between the local manifest and Drive's real state (a folder or file deleted by hand on Drive is detected and recreated automatically, not a hard failure)
- Live progress on the System panel while a sync runs, a Stop button with safe resume, and per-run verification that recounts Drive's actual contents rather than trusting the API calls succeeded
- Skipped scheduled runs (already syncing, not yet authorized) and the last run's full result - including how long each phase took - are tracked and now survive an app restart
- Google Drive's own folder listing during verification runs concurrently (bounded, rate-limit-safe) instead of one request at a time - a real ~2.5x speedup on a large photo library, measured, not estimated

**Cloud deployment (push-based, for a Tally-less public instance)**
- A second, cloud-hosted deployment (e.g. Render) can serve the public site without ever needing to reach Tally directly - the office PC pushes fresh stock/car/hierarchy data to it after every local refresh instead
- Fully optional and off by default; the office PC's own behavior is completely unaffected unless deliberately configured

**Two-part setup and feeder safeguards** (details: `SOFTWARE_DEEP_DIVE.md` sections 0, 31, 32; `FEEDER_SETUP.md`; `docs/RUNBOOK.md`)
- The feeder (`feeder.py`, a Windows scheduled task on the shop PC) reads Tally every 3 minutes and sends car list, hierarchy and stock to the website, which refuses anything invalid before writing it and keeps serving the last good data
- An **empty or collapsed answer from Tally is never believed**: a car list that is empty or under half of the last good one is not saved or sent (the 26 Dec 2026 incident, when Tally was still opening and the site refused every push for eight hours); the feeder waits up to 5 minutes for Tally at start-up, retries early after 5, 10, 20, 40, 60 minutes, and reloads the lists by itself when the website refuses a push because of them
- **The website says so when it matters**: a red line on the System page and the Stock Management page when the shop's pushes are being refused for over 15 minutes, or nothing has arrived for over 30 minutes during shop hours
- The System page's **"Ask the shop to reload from Tally"** button makes the feeder reload everything and shows in words what happened: requested, picked up, done (with the car and item counts), failed (with the reason), or "the shop PC has not answered"
- Shop-visit updater `SHOP_UPDATE.bat` asks Windows for administrator rights by itself and lists scheduled tasks if it cannot find the feeder
- The shop PC reports its own state (code version, last update result, latest warning) with every push; shown in the Sales data box
- **Remote updates**: the shop PC checks GitHub every 10 minutes for a release signed with the owner's private key, updates or rolls back by itself, and can change a short list of settings, so the owner can change the shop PC from a laptop without remote desktop

**Stock Management (admin only, phone-first)**
- Learns from what actually happens: changes between consecutive stock pushes, plus the shop's **sales and purchase vouchers** read from Tally one month at a time (no customer, amount or voucher number ever leaves the shop PC)
- Tabs: *Needs restocking* (Order first, To replace, Cars running thin), *Order list* (copy as text, print, Excel), *Ordered* (open orders with a correctable order date, a cross-check against purchases since that date, a keep-or-remove question for the order list, expected dates, overdue badges, received by itself when the stock rises), *Slow stock*
- Says what to **order now**, what is **worth ordering** and what **can wait**, each with a one-line reason from the shop's own books (`stock_policy.py`, weights learned with `tools/stock_policy_train.py` and tested on later weeks); one tap adds a whole "order now" group; *Not now* sets a design aside for a while; *A customer asked for this* notes the sales Tally cannot see
- **One out, one in**: every piece that went out is on *To replace* until it is back or ordered, and leaves by itself; the suggested quantity is never less than that, and a sure seller gets the shop's usual quantity when that is more
- Orders made on paper or in Excel can be imported (nothing saved until a check screen is confirmed); the shop's own order sheet is understood
- History: a year or more back, loaded slowly at quiet times, one Tally company per year handled
- A *Sales data* box shows what has arrived, what was refused, and what the shop PC reports
- A **learning log** (`stock_learning.py`) quietly notes what the page advised and what the admin did with it (order list changes with the quantity suggested next to the quantity chosen, orders, tab use). A plain-text *Learning report* (link under "How this page works", or `tools/stock_learning_report.py`) joins it with the orders, deliveries and sales that followed, so the lists and suggested quantities can be tuned from real weeks of use

**Usage Charts and the long-term archive**
- Dealer and admin activity is kept as 90 days of detail plus permanent daily/hourly summaries; whole old months are written, verified and then removed from the database into a separate Google Drive archive folder
- Charts: weekday-by-hour heatmap, Sunday versus the rest, new versus returning dealers, dormant dealers; the most-opened cars order Training Mode's list

**Safer sessions and tests**
- Pausing, deleting or resetting a dealer ends their open sessions; Training tools are admin-only
- Open pages notice a new deploy and refresh (build id)
- About 870 automated tests (`tests/check_all.py`) run against copies of the code with fake Tally, Drive and website, plus golden snapshots of every route for every role

**Installable customer app (PWA)**
- The customer-facing view installs like a native app (home screen icon, no browser chrome) - admin sessions are completely unaffected, no install prompt ever offered there
- A conservative service worker: always fetches live data first, only ever falls back to a clear "you're offline" message - it never silently shows stale stock/catalog data as if it were current
- Customers who leave "Remember me" ticked (the default) stay logged in for 90 days instead of the normal 8-hour session; unticking it, or logging in as admin, gives the normal short session
- Customers can long-press a design to select several and tap Share in a minimal top bar (always plain, no category badge; same 10-image batching as admin) - there is no separate select button, and the admin flow is unchanged
- Admins publish two separate things from More > Popup & Banner: a popup (text and/or image, closed only with its X, shown again only when a new one is published) and an important banner (scrolling text that customers cannot close and that slides away while scrolling and returns at the top); clearing or changing one never affects the other
- One home-screen shortcut (Contact Us)
- One button below a car's design list lets customers report, in a single tap, that some designs are missing an image or category; admins see them as a numbered bell icon beside Logout (one open report per car) and mark them resolved from its dropdown

## How good is it, honestly

**Solid for what it is:**
- Real integration with an external system (Tally) that degrades gracefully instead of falling over when Tally is closed or slow
- Schema changes migrate themselves (`_ensure_users_schema`) - upgrading doesn't require someone to hand-run SQL on the office PC
- Upload/account/mapping endpoints have real input validation: path-traversal guards on uploaded file names and folders, file type/size checks, typed-confirmation before deleting an account
- Reasonable separation of concerns (`database.py`, `matcher.py`, `image_scanner.py`, `api/search.py`, `utils/`) rather than one giant file doing everything
- Performance work done by measurement, not guesswork: the stock export was rebuilt around timings taken against the live production Tally (a diagnostic script first, then a browser-triggerable perf test, then the fix)
- UX details that only get added after actually using the tool day to day: the currently-matched-image preview, stale-data warning with plain-words failure reasons, sticky nav, bulk pause/resume, pre-selected training links from design cards

**Where it's still workshop-grade, not enterprise:**
- Automated tests are broad (about 870, with route-by-role snapshots) but cover no real browser, real Tally, real Google Drive or real Render; a handful of phone-layout browser tests and one speed test currently fail on the development laptop and are known, unrelated to recent work
- Matching is heuristic/rule-based, not ML - it won't get smarter on its own
- Single admin account model; no granular permissions
- Runs on one office PC with a tray launcher rather than a managed server - fine for the current scale, would need rework to scale past it

Overall: a genuinely useful, correctly-engineered internal tool - not a toy, not over-engineered either. It solves the actual business problem (matching photos to stock items and showing customers a live catalog) without dragging in a framework or infrastructure it doesn't need.

## How much effort this took

From the repo history: 232 commits spanning **2026-05-20 to 2026-12-26** (about 31 weeks), plus written guides: `MASTER_SETUP.md`, `GOING_PUBLIC.md`, `MIGRATION_DAY_INSTRUCTIONS.md`, `SOFTWARE_DEEP_DIVE.md`, this one, `FEEDER_SETUP.md`, and `docs/` (operations runbook, sales sync, remote updates, shop visit, usage archive, and the new-company guide). The numbers below were counted in September and the routes and tests were recounted in December (113 routes, about 870 tests); the paragraph after the list describes the September state, and the sections above describe what came after.

That includes:
- 113 Flask routes (96 in September) covering auth, stock, training, bulk matching, accounts, search, remote system management, material-tier categorization, the prioritized work queue, cloud backup control, a cloud-instance data intake endpoint, and a token-triggered remote rescan endpoint
- A custom XML request/response layer for talking to Tally directly (no official SDK), including TDL collection requests tuned against real production timing measurements
- A full account-management system with pause/resume/bulk actions and audit logging, now with its own secondary password gate independent of the admin login - that gate password is itself DB-backed and admin-changeable with an `.env`-based recovery key, self-service password change exists for any logged-in user, and a forgotten dealer code is reset by an admin from the accounts table
- A machine-to-machine image sync path (`push_new_images.py` + a token-checked `/admin/system/trigger_rescan` endpoint) so new photos taken on a Tally-side machine reach a cloud deployment's disk and get scanned in without anyone opening Training Mode
- An image-matching pipeline from filesystem scan through heuristic suggestion to confirmed mapping, now a true two-way sync (add and remove, with a mass-deletion safety threshold), plus a one-to-many bulk matching workflow with automatic product categorization
- A material-tier tagging system (continuous multi-batch session, an admin-editable category list, and a category picker built directly into the confirm-match/upload-image flow) and a prioritized work queue with tabs, item-name previews, and its own completion stat, tucked behind a consolidated More menu instead of cluttering the page
- A version-stamped badge cache (so a fix to how badges are drawn can never keep serving stale-looking badges indefinitely) with dedicated System panel tooling to inspect and clear it on demand
- End-to-end Windows packaging: setup script, tray app, production server, auto-start (self-repairing on every update), optional public tunnel, hardened response headers plus a disallow-all `robots.txt`, and a remote ops panel
- A standalone OAuth-authenticated Google Drive backup module (`cloud_backup.py`) with manifest-based incremental sync, self-healing against real Drive-side drift, live cancellable progress, concurrent (rate-limit-safe) verification, and a persisted status/skip history that survives a restart
- A second deployment mode (push-based cloud sync) letting the same codebase run as a Tally-less public instance on a PaaS host, fully inert unless deliberately configured
- An installable customer PWA (manifest, icons, a deliberately conservative network-first service worker, 90-day persistent customer login, a home screen shortcut) with zero footprint on the admin experience

The early history was committed in large batches, so the hands-on-keyboard time is more than the commit count alone implies; the later history shows the opposite pattern - small, heavily-verified fixes hardened against a real, live use case (an actual office running actual Tally data), several of them diagnosed with measurements taken on the production machine or a real, disposable Drive test structure, plus genuine regression-and-fix cycles (a badge briefly burning the wrong text and its cache invalidation hardened afterward; a naive concurrent Google API client corrupting its own SSL connection, caught and fixed before it shipped). This is not a weekend project; it's a small production system built and maintained iteratively.
