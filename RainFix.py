#!/usr/bin/env python3
"""RainFix.py — correct rainfall in a remote WeeWX SQLite database, with undo.

Runs on the workstation (m87) and edits the WeeWX archive database on a headless
Raspberry Pi over SSH. Every change is logged to a local audit database so it can
be listed and undone.

Usage:
    RainFix.py START END AMOUNT      apply a constant-rate rain correction
    RainFix.py -u [N]                undo (absent/0 = most recent, -1 = the one before, ...)
    RainFix.py -l                    list every modification ever made

START / END are quoted "DD/MM/YYYY HH:MM" strings in UTC. AMOUNT is total inches
(0 deletes any rain recorded in the interval).

Optional flags: --dry-run, --host USER@HOST, --db PATH, --no-backup.
"""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

# ---- Defaults (overridable on the command line) ---------------------------
HOST = "rtm@192.168.1.102"
DB = "/var/lib/weewx/weewx.sdb"
BACKUP_SUFFIX = ".rainfix.bak"
WEEWX_SERVICE = "weewx"
TIME_FMT = "%d/%m/%Y %H:%M"

# Local audit database on m87.
AUDIT_DIR = os.path.expanduser("~/.rainfix")
AUDIT_DB = os.path.join(AUDIT_DIR, "changes.db")

# Columns we set explicitly when synthesizing a record; everything else is
# copied verbatim from the template (most recent real) record.
RAIN_COLS = {"rain", "rainRate"}

# Marker emitted by sqlite3 `.nullvalue` so SQL NULLs survive line-mode parsing.
NULL_SENTINEL = "__RAINFIX_NULL__"


# ---- Small helpers --------------------------------------------------------

def fail(msg):
    """Print an error and exit non-zero."""
    sys.stderr.write(f"RainFix: {msg}\n")
    sys.exit(1)


def parseTime(s):
    """Parse a 'DD/MM/YYYY HH:MM' UTC string into integer epoch seconds."""
    try:
        dt = datetime.strptime(s, TIME_FMT).replace(tzinfo=timezone.utc)
    except ValueError:
        fail(f'bad time "{s}"; expected "DD/MM/YYYY HH:MM" in UTC')
    return int(dt.timestamp())


def fmtTime(epoch):
    """Format an epoch as a readable UTC string."""
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def coerceValue(s):
    """Coerce a sqlite3 line-mode text value back to None/int/float/str."""
    if s == NULL_SENTINEL:
        return None
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s)
    except ValueError:
        return s


def parseLineMode(text):
    """Parse sqlite3 `.mode line` output into a list of dict rows.

    Line mode prints one 'colName = value' per line, records separated by a
    blank line. Values are coerced to match the old JSON output's typing.
    """
    rows = []
    cur = {}
    for line in text.splitlines():
        if not line.strip():
            if cur:
                rows.append(cur)
                cur = {}
            continue
        key, sep, val = line.partition(" = ")
        if not sep:
            continue  # not a 'name = value' line; ignore
        cur[key.strip()] = coerceValue(val)
    if cur:
        rows.append(cur)
    return rows


def sqlLiteral(v):
    """Render a Python value as a SQLite literal for inclusion in a SQL script."""
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, (int, float)):
        return repr(v)
    # Strings: single-quote and escape embedded quotes.
    return "'" + str(v).replace("'", "''") + "'"


# ---- SSH / remote sqlite plumbing -----------------------------------------

class Remote:
    """Thin wrapper over ssh for talking to the RPi and its sqlite3 binary."""

    def __init__(self, host, db):
        self.host = host
        self.db = db

    def _run(self, argv, **kw):
        # Normalize Python 3.7+ kwargs for compatibility with 3.6.
        if kw.pop("capture_output", False):
            kw.setdefault("stdout", subprocess.PIPE)
            kw.setdefault("stderr", subprocess.PIPE)
        if "text" in kw:
            kw["universal_newlines"] = kw.pop("text")
        return subprocess.run(argv, **kw)

    def query(self, sql):
        """Run a SELECT remotely and return a list of dict rows.

        Uses sqlite3's `.mode line` output (supported by very old sqlite3
        builds, unlike `-json`) with a NULL sentinel so NULLs survive, then
        coerces each value back to int/float/str/None.
        """
        script = ".mode line\n.nullvalue %s\n%s;\n" % (NULL_SENTINEL, sql)
        cp = self._run(["ssh", self.host, f"sqlite3 {self.db}"],
                       input=script, capture_output=True, text=True)
        if cp.returncode != 0:
            fail(f"remote query failed: {cp.stderr.strip()}")
        return parseLineMode(cp.stdout)

    def execScript(self, script):
        """Pipe a multi-statement SQL script to the remote sqlite3 over stdin."""
        cp = self._run(["ssh", self.host, f"sqlite3 {self.db}"],
                       input=script, capture_output=True, text=True)
        if cp.returncode != 0:
            fail(f"remote write failed: {cp.stderr.strip()}")

    def fileExists(self, path):
        cp = self._run(["ssh", self.host, f"test -f {shlexQuote(path)}"])
        return cp.returncode == 0

    def backup(self):
        """Make a single rolling backup copy of the DB on the RPi."""
        dst = self.db + BACKUP_SUFFIX
        cp = self._run(["ssh", self.host, f"cp {shlexQuote(self.db)} {shlexQuote(dst)}"])
        if cp.returncode != 0:
            fail("could not create remote backup; aborting")
        print(f"  backup: {dst} (on RPi)")

    def sudo(self, args, label, check=True, stdinData=None):
        """Run `sudo <args>` remotely; passwordless first, then interactive TTY.

        Returns True on success. When check is False, a failure returns False
        instead of aborting the program. stdinData, if given, is fed to the
        command on the passwordless attempt (e.g. "y\\n" to auto-answer a
        confirmation prompt); on the interactive TTY fallback the user types it.
        """
        joined = " ".join(shlexQuote(a) for a in args)
        # Try non-interactive sudo (auto-answering any prompt via stdinData).
        cp = self._run(["ssh", self.host, f"sudo -n {joined}"],
                       input=stdinData, capture_output=True, text=True)
        if cp.returncode == 0:
            return True
        # Fall back to an interactive TTY so the user can type a password.
        print(f"  (passwordless sudo unavailable for: {label}; prompting for password)")
        if stdinData:
            print("    (if asked 'Proceed (y/n)?', type: y)")
        cp = self._run(["ssh", "-t", self.host, f"sudo {joined}"])
        if cp.returncode == 0:
            return True
        if check:
            fail(f"sudo command failed: {label}")
        return False

    def detectRebuildCmd(self):
        """Return the WeeWX daily-summary rebuild command prefix for this RPi."""
        cp = self._run(["ssh", self.host, "command -v weectl"],
                       capture_output=True, text=True)
        if cp.returncode == 0 and cp.stdout.strip():
            return ["weectl", "database", "rebuild-daily"]
        cp = self._run(["ssh", self.host, "command -v wee_database"],
                       capture_output=True, text=True)
        if cp.returncode == 0 and cp.stdout.strip():
            return ["wee_database", "--rebuild-daily"]
        return None


def shlexQuote(s):
    """Quote a string for a remote POSIX shell (local shlex.quote is fine here)."""
    import shlex
    return shlex.quote(s)


# ---- Audit database (local, on m87) ---------------------------------------

def auditConn():
    os.makedirs(AUDIT_DIR, exist_ok=True)
    conn = sqlite3.connect(AUDIT_DB)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS modifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            applied_at INTEGER,
            start_epoch INTEGER,
            end_epoch INTEGER,
            written_amount REAL,
            original_amount REAL,
            rate REAL,
            records_json TEXT,
            undone INTEGER DEFAULT 0,
            undone_at INTEGER
        )
    """)
    conn.commit()
    return conn


def recordModification(start, end, written, original, rate, records):
    conn = auditConn()
    conn.execute(
        """INSERT INTO modifications
           (applied_at, start_epoch, end_epoch, written_amount,
            original_amount, rate, records_json, undone, undone_at)
           VALUES (?,?,?,?,?,?,?,0,NULL)""",
        (int(datetime.now(tz=timezone.utc).timestamp()), start, end,
         written, original, rate, json.dumps(records)),
    )
    conn.commit()
    modId = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.close()
    return modId


# ---- Rain-correction logic ------------------------------------------------

def computeChanges(remote, start, end, amount):
    """Work out the UPDATEs and INSERTs needed to set `amount` inches over (start, end].

    Returns (records, originalAmount, rate) where `records` is the per-slot audit
    list. Each entry: dateTime, orig_rain, orig_rainRate, new_rain, new_rainRate,
    inserted, and (for inserts) `row` = full column->value map.
    """
    durationHours = (end - start) / 3600.0
    rate = amount / durationHours  # inches/hour

    # Existing records inside the interval.
    existing = remote.query(
        f"SELECT dateTime, interval, rain, rainRate FROM archive "
        f"WHERE dateTime > {start} AND dateTime <= {end} ORDER BY dateTime"
    )
    existingByTime = {int(r["dateTime"]): r for r in existing}

    # Template = most recent real record at/before start (fallback: earliest after).
    template = remote.query(
        f"SELECT * FROM archive WHERE dateTime <= {start} "
        f"ORDER BY dateTime DESC LIMIT 1"
    )
    if not template:
        template = remote.query(
            f"SELECT * FROM archive WHERE dateTime > {start} "
            f"ORDER BY dateTime ASC LIMIT 1"
        )
    if not template:
        fail("the archive table appears to be empty; nothing to base records on")
    template = template[0]

    # Cadence in minutes: prefer an existing in-range record, else the template.
    intervalMin = None
    if existing:
        intervalMin = int(existing[0]["interval"])
    elif template.get("interval") is not None:
        intervalMin = int(template["interval"])
    if not intervalMin or intervalMin <= 0:
        fail("could not determine the archive interval (minutes)")
    step = intervalMin * 60

    # Build the grid of expected slots across (start, end], aligned to the
    # template's on-grid dateTime so synthetic records land where WeeWX would.
    base = int(template["dateTime"])
    firstSlot = base
    while firstSlot <= start:
        firstSlot += step
    slots = []
    t = firstSlot
    while t <= end:
        slots.append(t)
        t += step
    if not slots:
        fail("the interval is shorter than one archive period; nothing to do")

    perSlotRain = rate * (intervalMin / 60.0)
    newRainRate = rate  # constant; 0 when amount == 0

    records = []
    originalAmount = 0.0
    syntheticCount = 0
    for slotTime in slots:
        if slotTime in existingByTime:
            r = existingByTime[slotTime]
            origRain = r["rain"] if r["rain"] is not None else 0.0
            originalAmount += origRain
            records.append({
                "dateTime": slotTime,
                "orig_rain": r["rain"],
                "orig_rainRate": r["rainRate"],
                "new_rain": perSlotRain,
                "new_rainRate": newRainRate,
                "inserted": False,
            })
        else:
            # Synthesize: copy all template columns, override the few we control.
            row = dict(template)
            row["dateTime"] = slotTime
            row["interval"] = intervalMin
            row["rain"] = perSlotRain
            row["rainRate"] = newRainRate
            records.append({
                "dateTime": slotTime,
                "orig_rain": None,
                "orig_rainRate": None,
                "new_rain": perSlotRain,
                "new_rainRate": newRainRate,
                "inserted": True,
                "row": row,
            })
            syntheticCount += 1

    if syntheticCount:
        print(f"  note: {syntheticCount} of {len(slots)} slots had no record; "
              f"synthesizing them from the record at {fmtTime(base)}")

    return records, originalAmount, rate


def buildApplyScript(records):
    """Build a transactional SQL script for the computed changes."""
    lines = ["BEGIN;"]
    for rec in records:
        if rec["inserted"]:
            row = rec["row"]
            cols = list(row.keys())
            vals = ", ".join(sqlLiteral(row[c]) for c in cols)
            colList = ", ".join(f'"{c}"' for c in cols)
            lines.append(f"INSERT INTO archive ({colList}) VALUES ({vals});")
        else:
            lines.append(
                f"UPDATE archive SET rain={sqlLiteral(rec['new_rain'])}, "
                f"rainRate={sqlLiteral(rec['new_rainRate'])} "
                f"WHERE dateTime={rec['dateTime']};"
            )
    lines.append("COMMIT;")
    return "\n".join(lines) + "\n"


def buildUndoScript(records):
    """Build a transactional SQL script that reverses a recorded modification."""
    lines = ["BEGIN;"]
    for rec in records:
        if rec["inserted"]:
            lines.append(f"DELETE FROM archive WHERE dateTime={rec['dateTime']};")
        else:
            lines.append(
                f"UPDATE archive SET rain={sqlLiteral(rec['orig_rain'])}, "
                f"rainRate={sqlLiteral(rec['orig_rainRate'])} "
                f"WHERE dateTime={rec['dateTime']};"
            )
    lines.append("COMMIT;")
    return "\n".join(lines) + "\n"


# ---- WeeWX service / rebuild orchestration --------------------------------

def rebuildDaily(remote, start, end):
    """Rebuild WeeWX daily summaries over the affected date range.

    Non-fatal: the archive edit is already committed and logged by the time we
    get here, so a rebuild failure only warns (reports may be stale) and prints
    the command to run by hand. Runs the rebuild under `env LC_ALL=C LANG=C` so
    a locale forwarded over SSH can't break WeeWX's setlocale() at startup.
    """
    cmd = remote.detectRebuildCmd()
    if cmd is None:
        print("  WARNING: neither weectl nor wee_database found; "
              "daily summaries NOT rebuilt. Reports may show stale totals.")
        return
    fromDate = datetime.fromtimestamp(start, tz=timezone.utc).strftime("%Y-%m-%d")
    toDate = datetime.fromtimestamp(end, tz=timezone.utc).strftime("%Y-%m-%d")
    base = ["env", "LC_ALL=C", "LANG=C"] + cmd + [f"--from={fromDate}", f"--to={toDate}"]
    if cmd[0] == "weectl":
        # WeeWX 5: weectl supports a non-interactive yes flag.
        args, stdinData = base + ["-y"], None
    else:
        # WeeWX 4: wee_database has no -y; it prompts "Proceed (y/n)?".
        args, stdinData = base, "y\n"
    print(f"  rebuilding daily summaries {fromDate}..{toDate}")
    if not remote.sudo(args, "rebuild daily summaries", check=False, stdinData=stdinData):
        manual = "ssh -t %s 'sudo %s'" % (remote.host, " ".join(args))
        print("  WARNING: daily-summary rebuild failed. The archive change IS saved")
        print("           and logged, but reports/graphs may show stale totals until")
        print("           you rebuild manually:")
        print("           " + manual)


def withWeewxStopped(remote, body):
    """Stop weewx, run body() (which performs the edit, logging, and rebuild),
    then always restart weewx."""
    print("  stopping weewx")
    remote.sudo(["systemctl", "stop", WEEWX_SERVICE], "stop weewx")
    try:
        body()
    finally:
        print("  starting weewx")
        remote.sudo(["systemctl", "start", WEEWX_SERVICE], "start weewx")


# ---- Top-level operations -------------------------------------------------

def doApply(remote, startStr, endStr, amount, dryRun, doBackup):
    start = parseTime(startStr)
    end = parseTime(endStr)
    if end <= start:
        fail("END must be after START")
    if amount < 0:
        fail("AMOUNT must be >= 0")

    rate = amount / ((end - start) / 3600.0)
    print(f"Setting {amount} in over {fmtTime(start)} .. {fmtTime(end)} "
          f"(rate {rate:.4f} in/hr)")

    records, original, rate = computeChanges(remote, start, end, amount)
    nUpdate = sum(1 for r in records if not r["inserted"])
    nInsert = sum(1 for r in records if r["inserted"])
    print(f"  {len(records)} records affected "
          f"({nUpdate} updated, {nInsert} inserted); "
          f"original rain in range = {original:.4f} in")

    if dryRun:
        print("  --dry-run: no changes made.")
        for r in records:
            kind = "INSERT" if r["inserted"] else "UPDATE"
            print(f"    {kind} {fmtTime(r['dateTime'])}  "
                  f"rain {r['orig_rain']} -> {r['new_rain']:.5f}")
        return

    if not remote.fileExists(remote.db):
        fail(f"database not found on RPi: {remote.db}")
    if doBackup:
        remote.backup()

    script = buildApplyScript(records)
    result = {}

    def body():
        remote.execScript(script)               # atomic transaction; DB now changed
        # Log immediately so the change is undoable even if the rebuild fails.
        result["id"] = recordModification(start, end, amount, original, rate, records)
        print(f"  logged as modification #{result['id']}")
        rebuildDaily(remote, start, end)        # non-fatal

    withWeewxStopped(remote, body)
    print(f"Done. Modification #{result.get('id', '?')} applied.")


def doUndo(remote, offset, dryRun):
    """Undo the modification `offset` steps back from the most recent (0 = latest)."""
    conn = auditConn()
    cur = conn.execute("SELECT * FROM modifications ORDER BY id DESC")
    rows = cur.fetchall()
    cols = [c[0] for c in cur.description]
    if not rows:
        conn.close()
        fail("no modifications recorded; nothing to undo")

    steps = abs(offset)
    if steps >= len(rows):
        conn.close()
        fail(f"only {len(rows)} modification(s) recorded; cannot go back {steps}")
    mod = dict(zip(cols, rows[steps]))

    if mod["undone"]:
        conn.close()
        fail(f"modification #{mod['id']} is already undone")

    records = json.loads(mod["records_json"])
    start, end = mod["start_epoch"], mod["end_epoch"]
    print(f"Undoing modification #{mod['id']}: {mod['written_amount']} in over "
          f"{fmtTime(start)} .. {fmtTime(end)}")

    if dryRun:
        print("  --dry-run: no changes made.")
        conn.close()
        return

    script = buildUndoScript(records)

    def body():
        remote.execScript(script)               # atomic transaction; DB now reverted
        # Mark undone immediately so state is consistent even if rebuild fails.
        conn.execute(
            "UPDATE modifications SET undone=1, undone_at=? WHERE id=?",
            (int(datetime.now(tz=timezone.utc).timestamp()), mod["id"]),
        )
        conn.commit()
        print(f"  marked modification #{mod['id']} undone")
        rebuildDaily(remote, start, end)        # non-fatal

    withWeewxStopped(remote, body)
    conn.close()
    print(f"Done. Modification #{mod['id']} undone.")


def doList():
    conn = auditConn()
    rows = conn.execute(
        "SELECT id, applied_at, start_epoch, end_epoch, written_amount, "
        "original_amount, undone, undone_at FROM modifications ORDER BY id"
    ).fetchall()
    conn.close()
    if not rows:
        print("No modifications recorded yet.")
        return
    print(f"{'ID':>3}  {'Applied (UTC)':<20}  {'Interval (UTC)':<43}  "
          f"{'orig->written':<18}  Status")
    for (mid, applied, start, end, written, original, undone, undoneAt) in rows:
        interval = f"{fmtTime(start)} .. {fmtTime(end)}"
        change = f"{original:.3f} -> {written:.3f} in"
        status = "ACTIVE"
        if undone:
            status = f"UNDONE ({fmtTime(undoneAt)})" if undoneAt else "UNDONE"
        appliedStr = fmtTime(applied) if applied else "-"
        print(f"{mid:>3}  {appliedStr:<20}  {interval:<43}  {change:<18}  {status}")


# ---- Argument parsing -----------------------------------------------------

def parseArgs(argv):
    """Hand-rolled parsing so `-u -1` (negative index) works cleanly."""
    opts = {
        "mode": None, "host": HOST, "db": DB,
        "dryRun": False, "backup": True,
        "undoOffset": 0, "pos": [],
    }
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-h", "--help"):
            print(__doc__)
            sys.exit(0)
        elif a == "-l":
            opts["mode"] = "list"
        elif a == "-u":
            opts["mode"] = "undo"
            # Optional following integer (may be negative, e.g. -1).
            if i + 1 < len(argv):
                nxt = argv[i + 1]
                try:
                    opts["undoOffset"] = int(nxt)
                    i += 1
                except ValueError:
                    pass  # next token isn't an index; leave offset at 0
        elif a == "--dry-run":
            opts["dryRun"] = True
        elif a == "--no-backup":
            opts["backup"] = False
        elif a == "--host":
            i += 1
            opts["host"] = argv[i]
        elif a == "--db":
            i += 1
            opts["db"] = argv[i]
        elif a.startswith("-") and a != "-" and not _looksNumeric(a):
            fail(f"unknown option: {a}")
        else:
            opts["pos"].append(a)
        i += 1

    if opts["mode"] is None:
        opts["mode"] = "apply"
    return opts


def _looksNumeric(s):
    try:
        float(s)
        return True
    except ValueError:
        return False


def main():
    opts = parseArgs(sys.argv[1:])
    remote = Remote(opts["host"], opts["db"])

    if opts["mode"] == "list":
        doList()
    elif opts["mode"] == "undo":
        doUndo(remote, opts["undoOffset"], opts["dryRun"])
    else:  # apply
        pos = opts["pos"]
        if len(pos) != 3:
            fail('apply mode needs: START END AMOUNT  (see -h for help)')
        try:
            amount = float(pos[2])
        except ValueError:
            fail(f"AMOUNT must be a number, got {pos[2]!r}")
        doApply(remote, pos[0], pos[1], amount, opts["dryRun"], opts["backup"])


if __name__ == "__main__":
    main()
