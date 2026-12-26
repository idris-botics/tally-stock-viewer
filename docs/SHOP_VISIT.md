# Shop visit: update the shop PC and set up remote updates (about 30 minutes)

At the end of this visit you should be able to update the shop from home. You do not type any commands on the shop PC.

## Before you leave home (tick every box)

- [ ] You made your signing key and **wrote down the fingerprint** ([REMOTE_UPDATE.md](REMOTE_UPDATE.md), "On your laptop").
- [ ] The new code and `tools/shop/shop_owner.pub` are on GitHub's `main`, and the website deploy shows **Live**.
- [ ] You sent **release 1** (`tools\shop_release.py new`).
- [ ] This link shows `version 2026-12-26` in its first line (GitHub can take a few minutes to show a change):
      `https://raw.githubusercontent.com/idris-botics/tally-stock-viewer/main/tools/shop/SHOP_UPDATE.bat`
- [ ] **Take your laptop**, so you can test a remote update while you are still at the shop.
- [ ] You know the Windows administrator password of the shop PC (needed for part B).

## Part A: update the feeder

1. **Copy the updater text.** On the shop PC open the link above in the browser. Click on the page, press **Ctrl+A** (select all), then **Ctrl+C** (copy). Do not "download" or "save page as".
2. **Paste it into Notepad.** Open **Notepad**, press **Ctrl+V**. The first line should start with `rem SHOP_UPDATE.bat  version 2026-12-26`. Press **Ctrl+End**: the very last line must be `rem END-OF-SHOP-UPDATE`.
3. **Save it in the feeder folder.** File, **Save As**. Open the folder that contains `feeder.py` and `.env` (probably `C:\tally_stock`). Set **Save as type** to **All files**, **File name** to `SHOP_UPDATE.bat` (exactly), and click Save. If Notepad shows an **Encoding** box, choose **UTF-8** or **ANSI**.
4. **Open Tally with the company loaded**, then double-click `SHOP_UPDATE.bat`. **Windows asks "Do you want to allow this app to make changes?": click Yes** (the updater needs administrator rights to find and restart the feeder; a second window opens and does the work). If you click No it stops and changes nothing; then right-click `SHOP_UPDATE.bat` and choose **Run as administrator**. If Tally is closed the window says so and waits; open Tally and then press a key. **Do not close the window and do not click inside it.** It takes 2 to 6 minutes and shows 6 steps.
   If it says **"The file looks cut off. Copy it again and paste the whole thing."**, go back to step 1 (nothing was changed).
5. **Answer the question**, if it is asked (press `Y` or `N`):

   | Question | When | What to answer |
   |---|---|---|
   | **Enable automatic historical sales backfill?** | only if never answered before | `Y`: loads up to 365 days of past sales slowly, one past month an hour while the shop is open (faster outside shop hours). |

6. **Read the result and press a key.** Green **PASS**: go on to part B. Red **FAIL**: see "If it says FAIL" below, and stop.

## Part B: set up remote updates

1. In the feeder folder open `tools`, then `shop`.
2. **Right-click `INSTALL_REMOTE_UPDATE.bat`** and choose **Run as administrator**.
3. It shows a **fingerprint**. Compare it with the one you wrote down. Only if every character matches, type `YES` and press Enter. If it differs, type anything else and stop.
4. Wait for **`PASS: remote update is installed.`** (up to 3 minutes). Note the line that says what the task **runs as** (`SYSTEM` or a user name).

If it says `FAIL:`, photograph the window. The feeder keeps running as before; only remote updates are not working. Common reasons:

| Message | Fix |
|---|---|
| `git is too old` | Install the current Git for Windows from `git-scm.com` (keep the default choices), then run the installer again. |
| `no release signed with this key was found` | Send release 1 from your laptop, then run the installer again. |
| `shop_owner.pub is missing` | The key was not published. Publish it, run `SHOP_UPDATE.bat` again, then the installer. |
| `no scheduled task called ...` | Add a line `FEEDER_TASK_NAME=<the task's real name>` to `.env`, then run it again. |
| `the task did not report back` | Look in `remote_update\agent.log`, and photograph its last lines. |

## Part C: prove it works before you leave

1. On **your laptop** (a phone hotspot is fine):
   ```
   .venv\Scripts\python.exe tools\shop_release.py new --restart
   ```
2. Wait up to 10 minutes. (To skip the wait: on the shop PC, in Task Scheduler, right-click `TallyRemoteUpdate` and choose **Run**.)
3. On the website open **Stock Management > Sales data**, then reload after a few minutes. You want:
   `Remote update: release 2 applied OK`
   (the number is that of the release you just sent).

**Do not rely on remote updates until you have seen this.** It is the first time the shop PC really restarts its feeder by remote update. If it fails, read the reason on the same page and on the shop PC in `remote_update\agent.log`.

## Part D: before you walk out

- [ ] Install and test **Chrome Remote Desktop** as a fallback ([REMOTE_UPDATE.md](REMOTE_UPDATE.md), "What it cannot do").
- [ ] Windows power setting: **sleep = Never** when plugged in.
- [ ] If the tasks run as a user and not `SYSTEM`: tell the shop that after a restart someone must **sign in**.
- [ ] **Restart the shop PC once**, sign in if needed, open Tally, wait 10 minutes. On the website, check that the `Shop PC:` line has a new time and the "last looked for updates" time is recent.
- [ ] Tell the shop: keep this PC on, with Tally open.
- [ ] Watch Tally while the sales sync runs. If it feels slow, from your laptop: `tools\shop_release.py new --set SALES_SYNC=off`.

## What you will see from SHOP_UPDATE.bat

**PASS** (green window, big letters `PASS`): the feeder was updated and is sending stock to the site.

**FAIL** (red window, big letters `FAIL`): the update did not work. The program puts the previous version back and restarts the old feeder, and your `.env` and data are safe (backups are in the `SHOP_UPDATE_BACKUP_...` folder next to the file). If it also prints a line starting **BUT:**, something could not be put back; photograph it.

## If it says FAIL

1. **Take a photo of the whole window** (all the text). If the text is cut off, scroll up and take a second photo.
2. **Touch nothing else.** Do not delete files and do not run it again before someone has read the photo.
3. Send the photo(s). The full details are in `SHOP_UPDATE_log.txt` in the same folder; it holds no passwords or tokens.

## Notes

* The updater never prints `.env` (it contains the secret token). It adds the line `MACHINE_ROLE=feeder` to `.env` if it is missing; that line keeps the web app from ever running on this PC.
* The history choice is saved as `SALES_BACKFILL=on` or `SALES_BACKFILL=off` in `.env`. You can change it later from home (`--set SALES_BACKFILL=on`), and the pace with `--set SALES_BACKFILL_EVERY_MINUTES=...`.
* The website stays up while the shop PC updates. Only stock pushes pause for a few minutes.
* After the update, **`refresh_feeder_now.bat`** is in the feeder folder: double-click it any time to make the feeder re-read the car list and items from Tally right away (new items also appear by themselves within about 3 to 10 minutes).
* The feeder log lines look like `Full refresh starting: reason=startup` and `Full refresh from Tally completed: reason=..., Tally export 30.0s ...` in `logs\feeder.log`.
