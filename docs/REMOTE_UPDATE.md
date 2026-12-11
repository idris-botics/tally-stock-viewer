# Remote updates: change the shop PC from your own laptop

After a one-time install at the shop, you can update the shop PC's feeder from anywhere with one command on your laptop.

## How it works

```
your laptop                    GitHub                        shop PC
-----------                    ------                        -------
shop_release.py new  ------->  tag shop-release-7  <-------  asks every 10 minutes
(signs with your key,          (public, harmless              checks the signature
 asks your passphrase)          without the signature)        updates, or rolls back
                                                                  |
Stock Management > Sales data  <-------- website <----------------+  report rides on the normal stock push
```

The shop PC only makes outgoing connections. Nothing on it listens for you, no port is opened, and the router needs no change.

**Who can send an update:** only someone with your private key file (`~/.ssh/tally_shop_release` on your laptop) **and** its passphrase. The shop PC trusts the one public key you confirmed by its fingerprint at install time. Someone who got into your GitHub account or the website could not make the shop PC run anything through this. (They could stop updates from arriving, for example by deleting tags.)

What this does **not** protect against: someone who controls your laptop and learns the passphrase, or someone with admin access to the shop PC itself. `SHOP_UPDATE.bat` and `update_feeder.bat`, which a person starts by hand at the shop, still install whatever is on GitHub's `main`.

## Set up (once)

### On your laptop, before the visit

In a normal PowerShell window in the project folder:

```powershell
.venv\Scripts\python.exe tools\shop_release.py init-key
```

It asks you for a **passphrase** (twice; nothing shows while you type) and prints a **fingerprint** that starts with `SHA256:`. Write the fingerprint down or photograph it. It then writes `tools/shop/shop_owner.pub`, which is safe to publish. Commit that file and get it onto GitHub's `main`, together with the remote update code.

Then send release 1. The shop installer uses it to prove that signing works end to end:

```powershell
.venv\Scripts\python.exe tools\shop_release.py new
```

Back up the file `tally_shop_release` (in the `.ssh` folder of your user folder) to a USB stick or your password manager.

### At the shop

Follow [SHOP_VISIT.md](SHOP_VISIT.md). In short: run `SHOP_UPDATE.bat`, then right-click `tools\shop\INSTALL_REMOTE_UPDATE.bat` and choose **Run as administrator**, compare the fingerprint, type `YES`, and wait for `PASS`.

## Everyday use

All commands run on your laptop, in the project folder. Start each one with `.venv\Scripts\python.exe`.

| You want to | Command |
|---|---|
| Send the newest code | `tools\shop_release.py new` |
| Restart the feeder | `tools\shop_release.py new --restart` |
| Stop the sales sync (Tally feels slow) | `tools\shop_release.py new --set SALES_SYNC=off` |
| Turn it on again | `tools\shop_release.py new --set SALES_SYNC=on` |
| Load history more gently (a past month at most every 30 minutes in shop hours) | `tools\shop_release.py new --set SALES_BACKFILL_EVERY_MINUTES=30` |
| Stop collecting purchases (sales and stock go on) | `tools\shop_release.py new --set PURCHASE_SYNC=off` |
| Turn automatic history on or off | `tools\shop_release.py new --set SALES_BACKFILL=on` (or `off`) |
| Go back to older code | `tools\shop_release.py new --commit <hash>` |
| See what you have sent | `tools\shop_release.py list` |

You can combine them: `new --restart --set SALES_SYNC=on`. Each `--set` takes one setting; repeat it for more. A setting that is new in some version of the code is only understood after the shop has applied a release with that code: send the code first (`new`), wait for **applied OK**, then send the `--set`.

The tool shows what is about to be sent, asks you to type `y`, then asks for your passphrase.

**Code must be on GitHub's `main` first.** The tool refuses anything else. Pushing to `main` also redeploys the website (about 90 seconds of downtime); sending a shop release does not. Pushing to `main` alone changes nothing at the shop.

**Settings you may change remotely:** `SALES_SYNC`, `SALES_BACKFILL`, `SALES_BACKFILL_DAYS`, `SALES_BACKFILL_EVERY_MINUTES` (1 to 1440), `PURCHASE_SYNC`, `SALES_OLDER_YEARS`, `SALES_READ_AT` (`HH:MM`, or empty for the interval mode), `SALES_INCREMENTAL_MINUTES`, `SALES_NIGHTLY_HOUR`, `SALES_SHOP_HOURS`, `TALLY_EXPORT_INTERVAL` (at least 60), `FEEDER_FULL_REFRESH_HOURS` (1 to 24). The token, the website address, Tally's address and `MACHINE_ROLE` cannot be changed remotely.

## Did it work?

On the website: **Stock Management > Sales data**. After the shop's next push (about every 3 minutes, plus up to 10 minutes for the shop to notice the release) you see lines like these:

```
Shop PC: version 1a2b3c4, as of the push at 2026-12-01 18:06.
Remote update: release 2 applied OK (2026-12-01 18:03): now at 1a2b3c4.
The shop last looked for updates at 2026-12-01 18:03. Signing key OK (release 2 verified).
```

Times are India time. A line `Latest feeder warning:` shows the newest warning in the shop's log, which may be old; its own time stamp is at the start. Reload the page if you do not see the new report.

| It says | Meaning | What to do |
|---|---|---|
| `applied OK` | The new feeder started and pushed to the website. | Nothing. |
| `is waiting: Tally is not open on the shop PC` | The release is kept and tried again every 10 minutes. | Ask someone to open Tally. |
| `is waiting: the website is restarting` / `cannot be reached` | Same: it will try again. | Wait. |
| `is waiting: the feeder task is switched off` | Someone disabled the feeder task. The agent will not switch it on by itself. | Find out why before enabling it. |
| `FAILED: ...; the previous version was restored` | The update did not work. The old feeder is running again. This release is not retried. | Fix the cause, then send a new release. |
| `FAILED: ...; ROLLBACK PROBLEM: ...` | The old version could not be fully put back. | Use remote desktop or visit. Check that stock is still arriving. |
| `was REJECTED` | A tag was not signed by your key. Nothing was run. | If you did not just change your key, find out who created that tag and secure your GitHub account. |
| `WARNING: the shop has not looked for updates for N hours` | The feeder works, but the update task does not run. | Check the `TallyRemoteUpdate` task on the shop PC. |
| No `Shop PC:` line, or an old time | The feeder is not pushing. | Check that the shop PC is on and online, and that Tally is open. |

## What one release does on the shop PC

1. Checks the signature, the release number and every instruction. One unknown instruction means nothing is done.
2. Waits unless Tally is open, the website answers and the feeder task is enabled.
3. Backs up `.env` and the top-level files in `data` into `remote_update\backups` (the last 5 are kept).
4. Switches the feeder task off, stops it, switches to the signed code, installs packages only if the package list changed, checks that the program loads and that the web app is still blocked.
5. Applies the settings, switches the task on, starts it and waits up to 5 minutes for a successful push.
6. On any failure: puts back the old code, `.env` and local edits, and restarts the old feeder. After a power cut it does this on its next run.
7. After a success, the agent takes the new version of itself, but only if that version passes its own self-test.

If you send two releases while the shop PC is off, they run in order, one every 10 minutes. A release number is never applied twice.

## What it cannot do (keep remote desktop for this)

It cannot open or fix Tally, change Windows settings, run arbitrary commands, show the full log, or wake a PC that is off. If the agent itself ever stops working, a person has to fix it. Install **Chrome Remote Desktop** on the shop PC as your fallback:

1. On the shop PC, open `remotedesktop.google.com/access` in Chrome and choose **Set up remote access**.
2. Sign in with **your own** Google account, with 2-step verification turned on, and choose a long PIN.
3. Try it from your phone before you leave.

It needs the shop PC to be on. Get the shop's agreement first, since it gives you the whole screen.

## Shop PC settings that keep this working

- Windows **Settings > System > Power**: sleep **Never** when plugged in.
- If the installer said the tasks run as a user (`Interactive`) and not as `SYSTEM`, they run only while that user is signed in. After a restart, someone must sign in.
- Tally must be open with the company loaded for updates and for stock.

## Files on the shop PC

`remote_update\` inside the feeder folder (never committed to Git):

| File | What it is |
|---|---|
| `agent.py` | the installed agent the task runs |
| `allowed_signers` | your public key; whoever can edit this file controls updates |
| `config.json` | folder, Git and task names |
| `state.json` | last release handled; do not edit or delete (without it the agent cannot tell old releases from new) |
| `agent.log` | what the agent did |
| `backups\` | `.env` and data from before each release. They contain the sync token. |

Check it by hand: `.venv\Scripts\python.exe remote_update\agent.py --status`.

## Switching it off, or changing the key

- **Pause:** in Task Scheduler, right-click `TallyRemoteUpdate` and choose **Disable**.
- **Remove:** in an administrator Command Prompt, `schtasks /Delete /TN TallyRemoteUpdate /F`, then delete the `remote_update` folder.
- **Lost the key or forgot the passphrase:** nobody can send releases any more, and the shop keeps running as it is. On your laptop delete the old key files, run `init-key` again, publish the new `shop_owner.pub`, send a release, then on the shop PC (visit or remote desktop) run `SHOP_UPDATE.bat` and the installer again.
- **You think someone has your key and passphrase:** disable the task on the shop PC first, then do the steps above.

## Needs on the shop PC

Git for Windows **2.38 or newer** (the installer checks and says so), the feeder already set up with `MACHINE_ROLE=feeder`, and administrator rights for the one-time install.
