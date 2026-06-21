# RainFix

Correct rainfall data in a remote [WeeWX](https://weewx.com/) SQLite database, with a
full audit log and undo.

RainFix runs on a workstation (m87) and edits the WeeWX archive database on a headless
Raspberry Pi (RPi) over SSH. It is meant for fixing bad rain data that creeps in around
weather-station battery changes — either real rainfall that was missed, or phantom
rainfall that was wrongly recorded.

Every change is recorded in a local audit database on the workstation, so any change can
be listed and undone.

## Requirements

- **Workstation (m87):** Python 3, `ssh`, and passwordless SSH access to the RPi.
- **RPi:** WeeWX with a SQLite database, the `sqlite3` binary, and `sudo` rights for the
  SSH user to stop/start the `weewx` service and run the daily-summary rebuild
  (`weectl database rebuild-daily`, or `wee_database --rebuild-daily` on WeeWX 4).
  Passwordless `sudo` lets RainFix run unattended; otherwise it prompts for a password.

Defaults (editable at the top of `RainFix.py`, or override per-run with `--host`/`--db`):

```
HOST = "rtm@192.168.1.102"
DB   = "/var/lib/weewx/weewx.sdb"
```

## Usage

```
RainFix.py START END AMOUNT      apply a constant-rate rain correction
RainFix.py -u [N]                undo a modification
RainFix.py -l                    list every modification ever made
```

- `START` / `END` — quoted `"DD/MM/YYYY HH:MM"` strings, **in UTC**.
- `AMOUNT` — total rainfall in **inches** over the interval. `0` deletes any rain
  recorded in that interval.

Rain is spread evenly across the interval at a constant rate, so

```
RainFix.py "27/02/2025 01:00" "27/02/2025 05:00" 5.1
```

records 5.1 inches of rain between 01:00 and 05:00 UTC on 27 Feb 2025 — a constant
1.275 in/hr. Any rainfall previously recorded in that window is overwritten.

### Undo

`-u` undoes a modification, counting back from the most recent:

```
RainFix.py -u           # undo the most recent change
RainFix.py -u -1        # undo the change before the most recent
RainFix.py -u -2        # ...and so on
```

Indexing is by position in the full history (stable). A modification that is already
undone will not be undone again.

### List

```
RainFix.py -l
```

shows every change with its applied time, the UTC interval, the original vs. written
rainfall total, and whether it is still active or has been undone.

### Optional flags

| Flag           | Effect                                                            |
|----------------|------------------------------------------------------------------|
| `--dry-run`    | Show what would change; make no edits.                           |
| `--host U@H`   | Override the SSH target for this run.                            |
| `--db PATH`    | Override the WeeWX database path on the RPi.                     |
| `--no-backup`  | Skip the pre-edit database backup on the RPi.                   |

## How it works

For an apply or undo, RainFix:

1. Makes a single rolling backup of the database on the RPi
   (`weewx.sdb.rainfix.bak`), unless `--no-backup`.
2. Stops the `weewx` service.
3. Edits the `archive` table inside one SQLite transaction:
   - **Existing records** in the interval have their `rain` and `rainRate` overwritten.
   - **Gaps** (slots with no record) are filled with synthetic records at the normal
     archive cadence; every non-rain field (temperatures, humidity, wind, …) is copied
     from the most recent real record at or before `START`, and only `rain`/`rainRate`
     are set.
4. Rebuilds WeeWX daily summaries over the affected dates so reports and graphs stay
   consistent.
5. Restarts the `weewx` service (always, even if a step fails).
6. Logs the change to the audit database.

Undo restores the original `rain`/`rainRate` of edited records and deletes any records
that RainFix inserted.

## Audit database

The audit log lives on the workstation at `~/.rainfix/changes.db` (SQLite, created
automatically). It stores, for each modification, the time range, the original and
written rainfall totals, the constant rate, the per-record before/after values used for
undo, and the undo status.

## Suggested first run

Preview first, then make a small change you can immediately undo:

```
RainFix.py --dry-run "27/02/2025 01:00" "27/02/2025 05:00" 5.1
RainFix.py "27/02/2025 01:00" "27/02/2025 05:00" 5.1
RainFix.py -l
RainFix.py -u
```
