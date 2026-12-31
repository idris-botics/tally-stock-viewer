# Tally Stock Viewer

A live, photo-based stock catalogue for a car-accessories dealer that keeps its books in **Tally Prime**. Dealers browse designs by car on their phones; the admin matches photos to stock items, manages accounts, and uses **Stock Management** to decide what to order.

Index of all the documents, last updated 2026-12-27. If a document disagrees with what you see, trust what you see and fix the document.

## How it fits together

```
Tally Prime  ->  feeder (shop PC)  ->  website (Render)  ->  dealers' phones
 (stock,          feeder.py            serve.py + disk        and the admin's
  sales)          reads, never          (all data, photos,      phone / laptop
                  writes                logins, backups)
                                          |
                                          +-> nightly backup to Google Drive
```

- The **website** never talks to Tally. It receives stock (every 3 minutes) and sales (once a day, month by month) from the feeder, checks them, and keeps serving the last good data if anything looks wrong.
- The **feeder** is a small program on the shop's Tally PC (a Windows scheduled task). It never changes anything in Tally.
- A **legacy** mode runs the whole site on one office PC (kept as a backup; see the Master Setup guide).

## Which document do I read?

| I want to... | Read |
|---|---|
| Understand what the software does and how big it is | [FEATURES.md](FEATURES.md) |
| Run the system day to day: health check, deploy rules, settings, rolling back, restoring a backup, Stock Management rules | [docs/RUNBOOK.md](docs/RUNBOOK.md) |
| Set up or replace the **Tally PC** (the feeder) | [FEEDER_SETUP.md](FEEDER_SETUP.md) |
| Update the shop PC during a visit | [docs/SHOP_VISIT.md](docs/SHOP_VISIT.md) |
| Update the shop PC from my own laptop | [docs/REMOTE_UPDATE.md](docs/REMOTE_UPDATE.md) |
| Know how sales and purchases get from Tally to the website | [docs/SALES_SYNC.md](docs/SALES_SYNC.md) |
| Know how usage history is summarised and archived | [docs/ACTIVITY_ARCHIVE.md](docs/ACTIVITY_ARCHIVE.md) |
| Put new photos on the site | [tools/push_images/SETUP_GUIDE.md](tools/push_images/SETUP_GUIDE.md) |
| Change the code: architecture, routes, database, gotchas | [SOFTWARE_DEEP_DIVE.md](SOFTWARE_DEEP_DIVE.md) |
| **Make a copy of this software for a different company** | [docs/NEW_COMPANY.md](docs/NEW_COMPANY.md) |
| Run the old single-PC version (backup only) | [MASTER_SETUP.md](MASTER_SETUP.md), then [GOING_PUBLIC.md](GOING_PUBLIC.md) (its Render and Google Drive sections are still current) |
| See how the first move to Render was done | [MIGRATION_DAY_INSTRUCTIONS.md](MIGRATION_DAY_INSTRUCTIONS.md) (done; kept as a record) |

## Checking that nothing broke

```powershell
.venv\Scripts\python.exe tests\check_all.py            # everything (about 35 minutes)
.venv\Scripts\python.exe tests\check_all.py -k feeder  # only test files with "feeder" in the name
```

It runs on a scratch copy of the code and uses only pretend Tally, Drive and website, so your real data, `.env` and tokens are never touched. See [SOFTWARE_DEEP_DIVE.md](SOFTWARE_DEEP_DIVE.md) section 38 for what is and is not covered.

## Where things are

| Folder / file | What |
|---|---|
| `app.py`, `database.py`, `config.py` | The website: routes, database, settings |
| `templates/`, `static/` | The pages, the logo, the installable-app files |
| `feeder.py`, `feeder_schedule.py`, `sales_sync.py`, `tally_sales.py`, `older_years.py` | The shop-PC program and its rules |
| `tools/shop/`, `tools/shop_release.py` | Updating the shop PC (by hand and remotely) |
| `cloud_backup.py`, `activity_*.py` | Google Drive backup and the usage archive |
| `stock_learning.py`, `tools/stock_learning_report.py` | The stock page's learning log and its report |
| `stock_policy.py`, `tools/stock_policy_train.py` | "Order now / worth ordering / can wait", and learning it again from a database copy |
| `tests/` | The automated tests and their snapshots (`tests/golden/`) |
| `data/`, `logs/`, `.env` | **Never in git.** The database, photos, caches, logs and secrets of one particular installation |

Licence: see [LICENSE.md](LICENSE.md).
