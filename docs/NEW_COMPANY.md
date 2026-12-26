# Reusing this software for another company

Written 2026-12-27. This is the checklist for setting up **a second, separate copy** of the stock viewer for a different business: its own code copy, website, shop PC, Google Drive and logins. Nothing here changes the first company's system.

If something here disagrees with what you see, trust what you see and fix this file.

---

## 0. What you can expect

| The new company is... | What it takes |
|---|---|
| **The same kind of business**: sells car accessories (seat covers, mats, curtains) out of **Tally Prime**, wants a photo catalogue per car for dealers | Branding, settings, accounts and the shop PC. A few hours of work plus waiting for photos and the Tally visit. **No programming** beyond find-and-replace (section 3). |
| **A car business with different habits** (other hours, another country, different product families) | The above, plus the small code edits listed in section 4. |
| **Not cars** (shoes, furniture ...) | Possible, but this is a real project. The words "car", "design" and the product-name rules are built into the catalogue, the Bulk Match buckets and the Stock Management lists. Read section 4 first and decide. |

What the software needs from the new company:

- **Tally Prime** (not Tally ERP 9) on a Windows PC, with its HTTP port switched on (default `9000`). The feeder only reads (export requests); it never writes to Tally.
- Stock items in Tally organised as **stock groups per car** (the "car master") with the designs as stock items below them. Shelf codes inside car names (`* M-20`, `****H-4****`) are stripped from what people read.
- Sales and purchase vouchers in Tally (for Stock Management). Renamed voucher types are fine: they are recognised by their base type.
- A GitHub account, a Render account (paid plan, because the site needs a disk), a Google account for the Drive backup, and optionally a domain name.

How the parts fit (see [RUNBOOK.md](RUNBOOK.md) section 1): **Tally -> feeder (shop PC) -> website (Render) -> dealers' phones.** The website never talks to Tally.

---

## 1. Order of work

Do these in order. Each step says where the details are.

1. Make a **separate copy of the code** (section 2).
2. **Rename everything that says the old company's name** (section 3).
3. Check the **business rules** (section 4) and edit what differs.
4. Run the **tests** once and refresh the snapshot files (section 5).
5. Create the **website on Render** (section 6).
6. **Change the default logins** (section 7).
7. Set up **Google Drive backup** (section 8).
8. Install the **feeder on the shop PC** (section 9) and, if you want to update it from your laptop, **remote updates** (section 10).
9. Load the **photos** (section 11).
10. Go through the **go-live checklist** (section 12).

---

## 2. Make a separate copy of the code

Use a **new private GitHub repository**. Do not point the second company at the first company's repository: Render auto-deploys every push to `main`, and the shop PC updates from the repository it was cloned from.

```powershell
git clone https://github.com/<old owner>/<old repo>.git newcompany
cd newcompany
git remote rename origin upstream
git remote add origin https://github.com/<you>/<new repo>.git
git push -u origin main
```

Keeping `upstream` lets you bring over later improvements with `git fetch upstream` and `git merge upstream/main`. Do all the renaming of section 3 in **one commit** with a clear message, so those merges only conflict in the branding spots.

**Never copy these into the new copy:** `.env`, `data/` (the database `mappings.db`, photos, caches), `logs/`, `*.json` token files, Google OAuth files, anything in `history_*` folders, spreadsheets, `brag-output/`, `IMPROVEMENT_PLAN*`. They are not in git (they are in `.gitignore`) so a fresh clone does not have them. Every secret in the new system must be **newly generated** (section 6).

Then set up a Python environment as in [FEEDER_SETUP.md](../FEEDER_SETUP.md) steps 1-4 (for the shop PC) or [MASTER_SETUP.md](../MASTER_SETUP.md) (only if you also want a full-site PC; usually you do not).

---

## 3. Rename everything that carries the old company's identity

This is what is hard-wired in the first company's copy. Run this from the project folder to see every spot (replace the words with the old company's name, domain and number):

```powershell
git grep -n -i -E "super ?seating|SuperSeatings|carxone|woods road|<old WhatsApp number>|idris-botics" -- . ":!tests" ":!IMPROVEMENT_PLAN" ":!brag-output" ":!*.md"
```

| What | Where | What to do |
|---|---|---|
| **Company name** shown to people | `templates/index.html` (page title, `apple-mobile-web-app-title`, logo `alt`, the `<h1>`), `templates/login.html` (title, logo `alt`, welcome sentence), `templates/accounts.html`, `templates/change_password.html`, `templates/stock_management.html`, `templates/system.html` (the `<title>` of each) | Replace the name. |
| **Installable app name** | `static/manifest.json` (`name`, `short_name`, `description`), `static/sw.js` (the offline page's `<title>`) | Replace the name. The service worker caches `manifest.json`, so after deploying, a phone that already installed the old app may need to remove and add it again. |
| **Logo** | `static/logo.jpg` and the three PNGs in `static/icons/` (`icon-192.png`, `icon-512.png`, `apple-touch-icon.png`) | Replace the files, same names and sizes: a square logo resized to 192x192, 512x512 and 180x180 (the apple icon) with any image tool. (`generate_icon.py` only makes the old Windows tray icon.) `static/shared.css` has a comment about the old logo's colours; the brand colours themselves are the CSS variables at the top of each template and in `static/shared.css`. |
| **Contact number** | `templates/index.html`, `templates/login.html` (the call link and the WhatsApp button), `templates/accounts_unlock.html`, `templates/change_password.html` (the "message us on WhatsApp" links) | Replace the number in both the `tel:` and `https://wa.me/<number>` links (country code, no `+` or spaces in the `wa.me` form). |
| **Website address** | `scripts/push_new_images.py` and `tools/push_images/push_images.py` (the default rescan address; both can also be set by a setting instead), `update_app.bat` and `first_time_setup.bat` (legacy full-site PC only) | Replace, or set `RESCAN_TRIGGER_URL` in the environment and ignore the default. |
| **GitHub owner / repository** | `tools/shop/remote_agent.py` (`REPO_OWNER`, and the `FORMER_ADDRESS` pattern for the old repository name), `FEEDER_SETUP.md` (the `git clone` address) | Put the new owner and repository name. |
| **Remote update signing key** | `tools/shop/shop_owner.pub` | Replace it with the **new** company's own public key (section 10). Never reuse the first company's key. |
| **Google Drive folder names** | `activity_archive.py` (`FOLDER_NAME` = "SuperSeatings Activity Archive"), the same text in `templates/accounts.html` and `tools/activity_archive_read.py` | Optional: rename it to the new company so the two Drive accounts are not confusing. Change all three together. |
| **Photo folder `S.S IMAGE`** | `app.py`, `database.py`, `image_scanner.py`, `cloud_backup.py`, `scripts/*`, `tools/push_images/*`, `first_time_setup.bat`, `templates/train.html`, `templates/system.html` | **Leave this name alone.** It is only an internal folder name (`data/S.S IMAGE/<car>/<photo>`). Renaming it means changing about ten files and the backup layout, and nobody sees it. |
| **Local data-folder name on the shop PC** `SuperSeatings` | `tools/push_images/push_images.py` (`APP_NAME`) and its `.bat` | Optional, harmless to leave. |
| **Developer tool settings** | `.claude/settings.json` (pre-approved commands that curl the old site's address) | Edit or delete the two address lines; harmless otherwise. |
| **Tests and comments** | `tests/` (example company names in `test_older_years.py`), docstrings such as in `older_years.py` | Harmless; they are examples, not behaviour. Leave them. |
| **Documents** | `docs/*.md`, `*.md` in the project root | The first company's name appears in titles and examples. Replace in your copy, or keep them as a reference. `docs/RUNBOOK.md` has the Render service name (`tally-stock-viewer`) and region; update it for the new service. |

After the renaming, run the `git grep` above again. It should only show things you decided to leave (the photo folder name).

### Sample data you must not ship

`database.py` seeds a **fresh database** with three example accounts: an `admin`, and two dealers (`star`, `jeewajee`) with well-known passwords. See section 7: change them before anything else, and consider deleting the two dealers.

---

## 4. Business rules that may differ for the new company

These work for the first company's shop. Check each one against the new company.

| Rule | Where it lives | Notes |
|---|---|---|
| **Shop hours: Monday-Saturday 10:00-19:30, Sunday closed** | Sales reading: `SALES_SHOP_HOURS` in the feeder's `.env` (default `10:00-19:30`), changeable remotely. **Website warning** "no stock update arrived": constants `STOCK_SHOP_OPENS_MINUTE` and `STOCK_SHOP_CLOSES_MINUTE` in `app.py` (minutes after midnight), and the Sunday-closed rule in `_stock_push_warning_lines()` | The website warning is **not** configurable by a setting; edit those two numbers. |
| **Time zone: India (UTC+5:30)** | `IST_OFFSET` in `app.py`, the backup time `CLOUD_BACKUP_DAILY_TIME` (set in IST), `_format_ist`, the "(IST)" wording in the pages and docs | A fixed offset with no daylight saving. For another country, change `IST_OFFSET` and read every place that says IST or India time; tests use fixed instants so they will tell you what moved. |
| **Material-tier categories** (Pearl, Pearl Designer, Pearl Deluxe, Saka, Ruby, Napa Deluxe, Napa Designer) | The seed list and abbreviations at the top of `database.py`; after the first run they live in the database and are edited in the app (Manage Categories / System panel) | **Easiest:** leave the seed alone and rename or delete the categories in the app after the first start. Edit the seed only if you want a new database to start with different ones. |
| **Product type and colour parsing** (e.g. "7D MAT / BLACK-TAN") | `utils/product_normalize.py` | Drives the Bulk Match buckets. If the new company names items differently, adjust this one file; the rest of the site only uses its output. |
| **Shelf codes in car names** | `strip_shelf_code_for_display` in `utils/normalize.py` | Display only. Add the new company's patterns if they have any. |
| **One Tally company per financial year** | `older_years.py` | The feeder recognises "the same shop" by the company name without its years (for example "NAME 25-26"). If the new company's company names follow another pattern, test `older_years.py`'s name comparison first. If they keep one company for all years, older-year loading simply never triggers. |
| **Sales vouchers** | `tally_sales.py`, `sales_sync.py` | Tally decides what counts as a sale by base voucher type, so renamed types work. Delivery notes are deliberately not read. Run the sales check first (`tools/dev/SALES_LOCAL_CHECK.bat` against the new company's Tally) and compare with Tally's own Stock Summary before trusting the numbers. |
| **Rules of thumb in Stock Management** (what is "slow", "Order first" weights, minimum days, 90-day window) | `app.py` (named constants, see [RUNBOOK.md](RUNBOOK.md) sections 13-14) and the values shown on the page | Tuned on the first company's selling pace. Fine to start with; adjust the named constants after a few weeks of the new company's own data. |
| **Sessions and logins** | `SESSION_TIMEOUT_HOURS` (admin, default 8), dealers stay logged in 90 days (`CUSTOMER_SESSION_LIFETIME`) | Settings or one constant. |
| **Feeder timing** | `TALLY_EXPORT_INTERVAL` (180 s), `FEEDER_FULL_REFRESH_HOURS` (6 h), `FEEDER_TALLY_WAIT_SECONDS`, `FEEDER_EARLY_RETRY_MINUTES` | Settings in the feeder's `.env`. The defaults suit a mid-size company on a normal PC. |

If the new company is **not about cars**: the words and logic that assume cars are: the car master and hierarchy fetch (`fetch_car_master_from_tally`, `fetch_main_hierarchy_from_tally` in `app.py`), the car list and design list screens (`templates/index.html`), the matcher (`matcher.py`), the product parsing above, and the car-based Stock Management groups. Plan this as a modification project, not a copy.

### Making the next copy even easier (not done yet)

The name, number and address are written directly into templates and static files, because there has only been one company. If you will make more than two copies, the clean fix is a small `brand` block in `config.py` (name, WhatsApp number, site address, drive folder name) injected into every template by the existing context processor (`inject_session_context`), with the static files generated from it. That is a few hours of work and the snapshot tests will show every page it touches. Until then, section 3 is the list.

---

## 5. Run the tests once, and refresh the snapshots

Renaming the company changes the text of almost every page, and the repository's snapshot tests compare page contents against stored fingerprints. After section 3, run:

```powershell
.venv\Scripts\python.exe tests\check_all.py
```

Expected: the snapshot tests (`test_snapshots`) fail **only** because pages now say the new name. Look at what changed, then accept it:

```powershell
.venv\Scripts\python.exe tests\check_all.py --update -k snapshots
git diff tests/golden
```

Only `tests/golden/routes.json` should differ, and only in page fingerprints and lengths. If a golden file shows changes in the list of routes (`url_map.json`) you did not expect, stop and find out why. Commit the refreshed files together with the renaming.

Tests never touch `data/`, `.env` or a real Tally; they work on a scratch copy. A few browser-based layout tests (`test_stock_management_phone`) and one speed test (`test_stock_needs_v2`) can fail on some machines for reasons unrelated to the copy: compare with a run on the untouched upstream copy before worrying. See [RUNBOOK.md](RUNBOOK.md) section 11.

---

## 6. The website on Render

Follow [GOING_PUBLIC.md](../GOING_PUBLIC.md) section 12 for the steps, and [RUNBOOK.md](RUNBOOK.md) section 2 for every setting. In short:

1. New **Web Service** from the new repository. Start command `python serve.py`. Health check path `/health`. Same plan size as the first company's (512 MB was enough). Attach a **disk** (4 GB was plenty) mounted at the project's `data/` folder, because the database, photos and caches live there.
2. Generate **new secrets** (never reuse the first company's). Any long random text works; for example:
   ```powershell
   .venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(48))"
   ```
   Run it once for each of: `FLASK_SECRET_KEY`, `INTAKE_SYNC_TOKEN`, `SYSTEM_ACCESS_TOKEN`, `ACCOUNTS_ACCESS_PASSWORD`, `RESCAN_TRIGGER_TOKEN`. Keep them in a password manager. **Do not paste them into chats or documents.**
3. Environment on Render (all in the Environment tab):

   ```text
   DISABLE_TALLY_SCHEDULING=1
   SESSION_COOKIE_SECURE=1
   FLASK_SECRET_KEY=<new>
   INTAKE_SYNC_TOKEN=<new>
   SYSTEM_ACCESS_TOKEN=<new>
   ACCOUNTS_ACCESS_PASSWORD=<new>
   RESCAN_TRIGGER_TOKEN=<new>
   ```
   (The Google Drive settings come in section 8.)
4. Optional **custom domain** in Render, then the DNS record at the domain's provider. Then the website address in section 3 is the new domain.
5. Open `https://<the new site>/health`: it answers `200` with `{"status": "ok", ...}`.
6. Pair your browser with the System panel once: open `/admin/system/authorize-device?token=<SYSTEM_ACCESS_TOKEN>` (see [GOING_PUBLIC.md](../GOING_PUBLIC.md) section 10).

Render auto-deploys every push to `main` of the **new** repository. Read [RUNBOOK.md](RUNBOOK.md) section 4 (deploy rules) before the first real push.

---

## 7. Change the default logins first

A brand-new database seeds an `admin` account and two example dealers with well-known access codes (listed in [MASTER_SETUP.md](../MASTER_SETUP.md) section 6). **On the very first start:**

1. Log in as `admin`, open the change-password page (System panel top bar, or `/change_password`), and set a strong password.
2. Open Manage Accounts (it asks for the `ACCOUNTS_ACCESS_PASSWORD` you set) and **delete the two example dealers**, then create the real dealers.
3. Check that the old defaults no longer work.

Do this before telling anybody the address, and before putting any real stock on the site.

---

## 8. Google Drive backup

One Google account for the new company's backup; its own folder. Follow [GOING_PUBLIC.md](../GOING_PUBLIC.md) section 11 to create the OAuth "Desktop app" client and authorise once. The consent step needs a browser, so do it on a PC and then copy the client-secrets file and the token file onto the Render disk with `scp`, exactly as [MIGRATION_DAY_INSTRUCTIONS.md](../MIGRATION_DAY_INSTRUCTIONS.md) step 2 does. Then set on Render:

```text
GDRIVE_OAUTH_CLIENT_SECRETS_PATH=<path to the client secrets file on the disk>
GDRIVE_OAUTH_TOKEN_PATH=<path where the token will be saved, on the disk>
GDRIVE_BACKUP_FOLDER_ID=<the id of the new company's backup folder>
CLOUD_BACKUP_DAILY_TIME=02:00
```

Keep the backup files on the persistent disk (not in the code folder). Never reuse the first company's folder id or token. The nightly backup is also what makes the long-term usage archive work ([ACTIVITY_ARCHIVE.md](ACTIVITY_ARCHIVE.md)). A restore is described in [RUNBOOK.md](RUNBOOK.md) section 9; **test it once** on the new setup, not only the backup.

---

## 9. The shop PC (the feeder)

Follow [FEEDER_SETUP.md](../FEEDER_SETUP.md). It needs: Python 3.11, Git, the new repository cloned to `C:\tally_feeder`, `.env` with

```text
MACHINE_ROLE=feeder
TALLY_URL=http://localhost:9000
CLOUD_SYNC_URL=https://<the new site>/admin/intake/sync_data
CLOUD_SYNC_TOKEN=<the same value as INTAKE_SYNC_TOKEN on Render>
```

and the scheduled task from `scripts/register_feeder_task.ps1`. For the visit itself use [SHOP_VISIT.md](SHOP_VISIT.md): `SHOP_UPDATE.bat` does the safe update and asks Windows for administrator rights by itself.

Before leaving the shop:

- Tally is open with the right company and its port enabled.
- `logs/feeder.log` shows `Tally ready after ...`, a `Full refresh from Tally completed` line, and `Cloud sync push succeeded`.
- The site's stock page shows the same cars as Tally, and the System page's Feeder panel says OK.
- **Never run two feeders for one site** (the warning in [FEEDER_SETUP.md](../FEEDER_SETUP.md)).

Sales history (Stock Management) starts loading by itself after the first update: [SALES_SYNC.md](SALES_SYNC.md). Check the loaded months against Tally's own Stock Summary before relying on "Order first".

---

## 10. Remote updates (optional, but very useful)

[REMOTE_UPDATE.md](REMOTE_UPDATE.md) lets you change the shop PC from your own laptop with a signed release. For a new company this means a **new key pair**, which only you hold:

1. On your laptop, in the new copy: `.venv\Scripts\python.exe tools\shop_release.py init-key` (it asks for a passphrase and prints a fingerprint; write the fingerprint down).
2. Commit the new `tools/shop/shop_owner.pub`. Check `REPO_OWNER` in `tools/shop/remote_agent.py` is the **new** GitHub owner.
3. Send release 1 (`tools\shop_release.py new`), then at the shop install the agent as in [SHOP_VISIT.md](SHOP_VISIT.md) and compare the fingerprint.

Back up the private key file and remember the passphrase. Without them nobody can send a release.

---

## 11. Photos

Photos live in `data/S.S IMAGE/<car folder>/<photo>` on the website's disk. Bring them over with the push tool ([tools/push_images/SETUP_GUIDE.md](../tools/push_images/SETUP_GUIDE.md); double-click `push_images.bat`), or for a first big batch copy the folder to the Render disk over SCP and use Training Mode's **Rescan Images** (see [MIGRATION_DAY_INSTRUCTIONS.md](../MIGRATION_DAY_INSTRUCTIONS.md) for how the first company did it). Then match photos to stock items in Training Mode and set categories. The Work Queue shows which cars still need work.

---

## 12. Go-live checklist

Tick every line before telling the company's dealers.

- [ ] Section 3 `git grep` shows no old company name, number or domain (except the photo folder name).
- [ ] `tests\check_all.py` passes apart from failures you also see on the untouched upstream copy; snapshots refreshed and committed.
- [ ] Render shows **Live**; `/health` answers 200 with the new domain.
- [ ] Default logins changed or deleted (section 7). A wrong password is refused.
- [ ] `SESSION_COOKIE_SECURE=1`, new `FLASK_SECRET_KEY`, and none of the first company's tokens are in use anywhere.
- [ ] Feeder log on the shop PC shows a successful push; the website's "Last updated" is recent and not red.
- [ ] The System page's Feeder panel is OK; the button **Ask the shop to reload from Tally** ends in "Done at ...".
- [ ] Cars on the site match Tally's stock groups; ten spot-checked quantities match Tally.
- [ ] The nightly backup ran once (`success`) and a restore was tried.
- [ ] Sales data box on Stock Management shows months arriving, and totals look right against Tally.
- [ ] Phone check: the page opens, the logo and name are the new company's, "Add to home screen" shows the new name and icon, the call and WhatsApp links dial the new number.
- [ ] The red warning lines appear when they should: stop the feeder for 40 minutes during shop hours and see "No stock update has arrived ...", then start it again.
- [ ] Someone other than you knows where the passwords, the signing key and its passphrase are kept.

---

## 13. Keeping two copies healthy

- Improve the first company's copy as usual; bring changes into the new copy with `git fetch upstream` and `git merge upstream/main` (fast-forward is not possible after your renaming commit; resolve conflicts in the branding files, then run the tests and `--update -k snapshots`).
- Never merge the other direction (the new company's branding must not reach the first company's `main`).
- The two sites share nothing at run time: different Render service, disk, database, Drive, tokens, shop PC.
- Memory aid for incidents: the daily health check, deploy rules and restore steps in [RUNBOOK.md](RUNBOOK.md) apply unchanged to every copy.
