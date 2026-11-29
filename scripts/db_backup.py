"""Back up a Crossfit Records database, and prove that the backup can be restored.

Practice database on this computer:
    python scripts/db_backup.py                 # back up, check, delete old backups, write the log
    python scripts/db_backup.py --check         # check the newest backup again
    python scripts/db_backup.py --peek          # show what the newest backup contains

The live site's database (Neon):
    python scripts/db_backup.py --setup-live    # once: type the connection string, saved encrypted
    python scripts/db_backup.py --setup-live --from-clipboard   # or: copy it first, nothing to paste
    python scripts/db_backup.py --live          # the same full run, on the live data
                                                # (--check --live and --peek --live work too)
Every day, by itself (Windows Task Scheduler):
    python scripts/db_backup.py --schedule 20:00  # create or change the daily live backup
    python scripts/db_backup.py --run-now         # start the scheduled task right now
    python scripts/db_backup.py --status          # when it ran, and the newest live backup
    python scripts/db_backup.py --unschedule      # remove it
Demonstrations:
    python scripts/db_backup.py --demo-broken   # show that broken backups are caught
    python scripts/db_backup.py --demo-cleanup  # show which old backups would be deleted
    python scripts/db_backup.py --test-alert    # show the window that appears on failure

Needs only Python and Docker. A backup only READS the database. The check restores into a
throwaway database container that is deleted afterwards, so no existing database is changed.
"""

import argparse
import ctypes
import getpass
import gzip
import logging
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import traceback
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parent.parent
BACKUPS = ROOT / "backups"  # ignored by git: backups hold user data
PG_DUMP = 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --no-privileges'
LIVE_PG_DUMP = 'pg_dump "$PGURL" --no-owner --no-privileges'
END_MARKER = b"PostgreSQL database dump complete"

CHECK_IMAGE = "postgres:17-alpine"  # same version as the db service in docker-compose.yml
CHECK_PREFIX = "crossfit-restore-check-"
REQUIRED_TABLES = ("alembic_version", "users", "exercises", "records", "comments")
MUST_HAVE_ROWS = ("alembic_version", "users", "exercises")  # empty here means something is wrong

# the live connection string lives outside the project, so it can never end up in git
SECRET_FILE = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "crossfit-backup" / "neon-url.dpapi"
URL_PATTERN = re.compile(r"postgres(?:ql)?(?:\+psycopg)?://[^\s'\"]+")
LIVE_DOCKER_OPTIONS: list[str] = []  # extra "docker run" options, only used when testing
HIDDEN: set[str] = set()  # secret texts that are removed from every message and from the log

# Windows encrypts these for the current user on this computer (DPAPI).
ENCRYPT_SCRIPT = (
    "ConvertTo-SecureString -String $env:BACKUP_SECRET -AsPlainText -Force | ConvertFrom-SecureString"
)
DECRYPT_SCRIPT = """
$secure = (Get-Content -Raw -LiteralPath $env:BACKUP_SECRET_FILE).Trim() | ConvertTo-SecureString
(New-Object System.Net.NetworkCredential('', $secure)).Password
"""

KEEP_DAYS = 14  # older backups are deleted, but only after a new one passed the check
KEEP_AT_LEAST = 3  # the newest good backups are never deleted, however old they are
# only files with exactly this kind of name are ever deleted
BACKUP_NAME = re.compile(r"(local|live)-(\d{4}-\d{2}-\d{2}_\d{6})\.sql\.gz(\.failed)?")
LOG_NAME = "backup.log"

ALERT_SECONDS = 600  # the failure window closes by itself after this long
# A window that stays on top. The message arrives in an environment variable, so it cannot run as code.
ALERT_SCRIPT = """
$shell = New-Object -ComObject WScript.Shell
# 16 = error icon, 4096 = stay above other windows; -1 means nobody pressed OK
$answer = $shell.Popup($env:BACKUP_ALERT, [int]$env:BACKUP_ALERT_SECONDS, 'Crossfit backup', 16 + 4096)
if ($answer -eq -1) { 'timeout' } else { 'closed' }
"""

TASK_NAME = "crossfit-live-backup"
TASK_ARGUMENTS = f'"{Path(__file__).resolve()}" --live'
STALE_AFTER = timedelta(days=2)  # --status warns when the newest live backup is older than this
DOCKER_START_SECONDS = 240
# stops every helper command from flashing a black window when the task runs in the background
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Values arrive in environment variables. The task runs only while you are logged in (no password is
# stored), runs a missed day as soon as the computer is on again, and also runs on battery.
REGISTER_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$action = New-ScheduledTaskAction -Execute $env:TASK_PROGRAM -Argument $env:TASK_ARGS `
    -WorkingDirectory $env:TASK_FOLDER
$trigger = New-ScheduledTaskTrigger -Daily -At $env:TASK_TIME
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 1) -MultipleInstances IgnoreNew
$user = "$env:USERDOMAIN\$env:USERNAME"
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $env:TASK_NAME -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description 'Daily checked backup of the Crossfit Records database' -Force |
    Out-Null
"""
STATUS_SCRIPT = """
$task = Get-ScheduledTask -TaskName $env:TASK_NAME -ErrorAction SilentlyContinue
if (-not $task) { 'Schedule: not set'; exit 0 }
$info = $task | Get-ScheduledTaskInfo
$last = if ($info.LastRunTime -and $info.LastRunTime.Year -gt 2000) {
    '{0:yyyy-MM-dd HH:mm}, result code {1}' -f $info.LastRunTime, $info.LastTaskResult
} else { 'never yet' }
"Schedule: $($task.State)"
"Last run: $last"
"Next run: $('{0:yyyy-MM-dd HH:mm}' -f $info.NextRunTime)"
"""

log = logging.getLogger("db_backup")
log.addHandler(logging.NullHandler())  # the log file is attached only during a full run


class BackupError(Exception):
    pass


def redact(text: str) -> str:
    for secret in sorted(HIDDEN, key=len, reverse=True):
        text = text.replace(secret, "***")
    return text


def run(command: list[str], data: bytes | None = None, env: dict[str, str] | None = None) -> bytes:
    """Run a command in the project folder (optionally feeding it `data`) and return its output."""
    label = " ".join(command[:3])
    environment = {**os.environ, **env} if env else None
    try:
        feed = {"input": data} if data is not None else {"stdin": subprocess.DEVNULL}
        result = subprocess.run(
            command, cwd=ROOT, env=environment, capture_output=True, timeout=300,
            creationflags=NO_WINDOW, **feed,
        )
    except FileNotFoundError:
        raise BackupError(f"'{command[0]}' was not found on this computer") from None
    except subprocess.TimeoutExpired:
        raise BackupError(f"'{label}' did not finish within 5 minutes") from None
    if result.returncode != 0:
        reason = redact(result.stderr.decode(errors="replace").strip())
        if "daemon" in reason.lower():  # Docker's own wording when the engine is not up
            reason += "\nOpen Docker Desktop, wait until it is ready, and run again."
        raise BackupError(reason)
    return result.stdout


def succeeds(command: list[str]) -> bool:
    try:
        result = subprocess.run(
            command, stdin=subprocess.DEVNULL, capture_output=True, timeout=60, creationflags=NO_WINDOW
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def ensure_docker() -> None:
    """Open Docker Desktop if it is closed, so a scheduled run does not depend on you."""
    if succeeds(["docker", "info"]):
        return
    print("Starting Docker Desktop...")
    log.info("Docker is not running, starting Docker Desktop")
    succeeds(["docker", "desktop", "start", "--detach"])
    deadline = time.monotonic() + DOCKER_START_SECONDS
    while time.monotonic() < deadline:
        if succeeds(["docker", "info"]):
            return
        time.sleep(3)
    raise BackupError("Docker Desktop did not start. Open it by hand and run the backup again.")


# ---------- the live database's secret ----------


def powershell(script: str, **env: str) -> str:
    return run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], env=env).decode().strip()


def hide(url: str) -> None:
    """Remember every sensitive part of a connection string, so it is never printed or logged."""
    parts = urlsplit(url)
    password = parts.password or ""
    HIDDEN.update(text for text in (url, password, unquote(password), parts.hostname) if text)


def a_person_can_type() -> bool:
    """On Windows isatty() is also True for the empty device NUL, so ask for a real console."""
    if not sys.stdin.isatty():
        return False
    if sys.platform != "win32":
        return True
    handle = ctypes.windll.kernel32.GetStdHandle(-10)  # -10 = standard input
    return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(ctypes.c_ulong())))


def read_clipboard() -> str:
    return powershell("Get-Clipboard -Raw")


def clear_clipboard() -> None:
    powershell("Add-Type -AssemblyName System.Windows.Forms; [System.Windows.Forms.Clipboard]::Clear()")


def type_secret() -> str:
    if not a_person_can_type():
        raise BackupError("run this yourself in a terminal window, so you can type the secret")
    print("Paste the Neon connection string and press Enter.")
    print("Nothing appears while you paste, that is intended. (Right-click pastes in a terminal.)")
    return getpass.getpass("Connection string (hidden): ")


def setup_live(from_clipboard: bool = False) -> None:
    # the text is never printed, whichever way it arrives
    match = URL_PATTERN.search(read_clipboard() if from_clipboard else type_secret())
    if not match:
        where = "the clipboard does not hold" if from_clipboard else "that does not look like"
        raise BackupError(f"{where} a postgresql:// connection string. Nothing was saved.")
    url = match[0].replace("postgresql+psycopg://", "postgresql://")
    url = url.replace("-pooler.", ".")  # pg_dump should use Neon's direct address, not the pooled one
    hide(url)
    print("Testing the connection...")
    major = server_major(url)  # proves the string works before it is saved
    encrypted = powershell(ENCRYPT_SCRIPT, BACKUP_SECRET=url)
    SECRET_FILE.parent.mkdir(parents=True, exist_ok=True)
    SECRET_FILE.write_text(encrypted, encoding="ascii")
    print(f"Connected (PostgreSQL {major}). Saved, encrypted, in:\n  {SECRET_FILE}")
    if from_clipboard:
        clear_clipboard()
        print("The clipboard was cleared.")
    print("Next:  python scripts/db_backup.py --live")


def load_live_url() -> str:
    if not SECRET_FILE.exists():
        how = "python scripts/db_backup.py --setup-live"
        raise BackupError(f"the live database is not set up yet. Run: {how}")
    url = powershell(DECRYPT_SCRIPT, BACKUP_SECRET_FILE=str(SECRET_FILE))
    hide(url)
    return url


# ---------- backup ----------


def on_live_server(image: str, url: str, shell_command: str) -> bytes:
    """Run a PostgreSQL tool in a throwaway container. The secret travels as an environment variable."""
    command = ["docker", "run", "--rm", *LIVE_DOCKER_OPTIONS, "-e", "PGURL", "-e", "PGCONNECT_TIMEOUT=30"]
    return run(command + [image, "sh", "-c", shell_command], env={"PGURL": url})


def server_major(url: str) -> int:
    answer = on_live_server(CHECK_IMAGE, url, 'psql "$PGURL" -Atc "SHOW server_version_num"')
    return int(answer) // 10000


def dump_local() -> bytes:
    # start the database if it is stopped (for example after a restart) and wait until it is ready
    run(["docker", "compose", "up", "-d", "--wait", "db"])
    return run(["docker", "compose", "exec", "-T", "db", "sh", "-c", PG_DUMP])


def dump_live() -> bytes:
    url = load_live_url()
    # pg_dump refuses a server newer than itself, so use the same major version as the server
    return on_live_server(f"postgres:{server_major(url)}-alpine", url, LIVE_PG_DUMP)


def create_backup(source: str) -> Path:
    data = dump_live() if source == "live" else dump_local()
    # pg_dump writes this line last, so a cut-off dump does not have it
    if END_MARKER not in data:
        raise BackupError("the dump looks incomplete")
    BACKUPS.mkdir(exist_ok=True)
    path = BACKUPS / f"{source}-{datetime.now():%Y-%m-%d_%H%M%S}.sql.gz"
    # write to a temporary name first, so a half-written file never looks like a backup
    partial = path.with_name(path.name + ".partial")
    partial.write_bytes(gzip.compress(data))
    partial.replace(path)
    print(f"Backup written: {path.name}  (folder: backups)")
    print(f"Size: {len(data):,} bytes of SQL, {path.stat().st_size:,} bytes compressed")
    return path


# ---------- reading a backup file ----------


def newest_backup(source: str = "local") -> Path:
    files = sorted(BACKUPS.glob(f"{source}-*.sql.gz"))
    if not files:
        raise BackupError(f"there is no {source} backup yet")
    return files[-1]


def read_backup(path: Path) -> bytes:
    try:
        return gzip.decompress(path.read_bytes())
    except (OSError, EOFError, zlib.error) as error:
        raise BackupError(f"cannot open {path.name}: {error}") from None


def count_rows(sql: str) -> dict[str, int]:
    """Rows per table. In a dump, data sits between 'COPY <table> ... FROM stdin;' and a '\\.' line."""
    counts: dict[str, int] = {}
    table = None
    for line in sql.split("\n"):
        if table is None:
            if line.startswith("COPY ") and line.endswith("FROM stdin;"):
                table = line.split()[1].removeprefix("public.")
                counts[table] = 0
        elif line == "\\.":
            table = None
        else:
            counts[table] += 1
    return counts


# ---------- restore check ----------


def image_for(sql: bytes) -> str:
    """Restore with the same PostgreSQL version the dump came from (it is written in the file)."""
    match = re.search(rb"Dumped from database version (\d+)", sql)
    return f"postgres:{int(match[1])}-alpine" if match else CHECK_IMAGE


@contextmanager
def temporary_database(image: str) -> Iterator[str]:
    """A brand new PostgreSQL container with no network, removed when the block ends."""
    name = CHECK_PREFIX + secrets.token_hex(4)
    password = secrets.token_hex(16)  # required by the image; never needed again
    run(
        ["docker", "run", "-d", "--name", name, "--network", "none"]
        + ["-e", f"POSTGRES_PASSWORD={password}", "-e", "POSTGRES_DB=restore_check", image]
    )
    try:
        wait_until_ready(name)
        yield name
    finally:
        run(["docker", "rm", "--force", "--volumes", name])


def wait_until_ready(name: str, seconds: int = 60) -> None:
    # Ask over TCP (-h): while the image is still setting itself up it does not listen there yet.
    command = ["docker", "exec", name, "pg_isready", "-h", "127.0.0.1", "-U", "postgres"]
    for _ in range(seconds):
        if succeeds(command):
            return
        time.sleep(1)
    raise BackupError("the temporary database did not become ready")


def psql(name: str, *args: str, data: bytes | None = None) -> bytes:
    command = ["docker", "exec", "-i", name, "psql", "-U", "postgres", "-d", "restore_check"]
    # ON_ERROR_STOP: the first failing instruction fails the whole restore
    return run(command + ["-v", "ON_ERROR_STOP=1", "-qAt", *args], data)


def check_backup(path: Path) -> dict[str, int]:
    """Raise BackupError unless the file restores completely and holds the data we expect."""
    print(f"\nChecking: {path.name}")
    sql = read_backup(path)
    if END_MARKER not in sql:
        raise BackupError("the file is incomplete (the closing line of the dump is missing)")

    expected = count_rows(sql.decode("utf-8", errors="replace"))
    missing = [table for table in REQUIRED_TABLES if table not in expected]
    if missing:
        raise BackupError(f"tables missing from the file: {', '.join(missing)}")
    empty = [table for table in MUST_HAVE_ROWS if expected[table] == 0]
    if empty:
        raise BackupError(f"tables that should have data are empty: {', '.join(empty)}")

    print("Restoring into a temporary database...")
    with temporary_database(image_for(sql)) as database:
        psql(database, data=sql)
        restored = {
            table: int(psql(database, "-c", f"SELECT count(*) FROM public.{table}"))
            for table in expected
        }

    print(f"\n  {'table':<18}{'in file':>8}{'restored':>10}")
    for table, rows in expected.items():
        mark = "ok" if restored[table] == rows else "DIFFERENT"
        print(f"  {table:<18}{rows:>8}{restored[table]:>10}  {mark}")
    if restored != expected:
        raise BackupError("the restored row counts do not match the file")
    print("\nRestore check PASSED. The temporary database was deleted.")
    return restored


# ---------- cleanup, alert and the full run ----------


def backup_date(path: Path, source: str) -> datetime | None:
    """When the backup was made, read from its name. None for any file that is not such a backup."""
    match = BACKUP_NAME.fullmatch(path.name)
    if not match or match[1] != source:
        return None
    try:
        return datetime.strptime(match[2], "%Y-%m-%d_%H%M%S")
    except ValueError:
        return None


def old_backups(folder: Path, now: datetime, source: str = "local") -> list[Path]:
    """The files that may be deleted, oldest first. Practice and live backups are counted apart."""
    dated = sorted((when, path) for path in folder.iterdir() if (when := backup_date(path, source)))
    good = [path for _, path in dated if not path.name.endswith(".failed")]
    protected = set(good[-KEEP_AT_LEAST:])
    limit = now - timedelta(days=KEEP_DAYS)
    return [path for when, path in dated if when < limit and path not in protected]


def cleanup(folder: Path, source: str) -> None:
    files = old_backups(folder, datetime.now(), source)
    if not files:
        print(f"Cleanup: nothing to delete (nothing older than {KEEP_DAYS} days that may go).")
    for path in files:
        try:
            path.unlink()
        except OSError as error:  # for example the file is open elsewhere: try again next time
            print(f"Cleanup: could not delete {path.name}: {error}")
            log.warning("could not delete %s: %s", path.name, error)
        else:
            print(f"Cleanup: deleted {path.name}")
            log.info("deleted old backup %s", path.name)


def send_alert(message: str, seconds: int = ALERT_SECONDS) -> str | None:
    """Show a window with the message. Returns 'closed', 'timeout', or None if it could not be shown."""
    if sys.platform != "win32":
        return None
    command = ["powershell", "-NoProfile", "-NonInteractive", "-Command", ALERT_SCRIPT]
    environment = {
        **os.environ,
        "BACKUP_ALERT": message[:300] or "The backup failed",
        "BACKUP_ALERT_SECONDS": str(seconds),
    }
    try:
        result = subprocess.run(
            command, env=environment, stdin=subprocess.DEVNULL, capture_output=True,
            timeout=seconds + 30, creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    answer = result.stdout.decode(errors="replace").strip()
    return answer if result.returncode == 0 and answer in ("closed", "timeout") else None


def full_run(source: str = "local") -> None:
    """What the daily schedule will run: back up, check, clean up, and report any failure."""
    BACKUPS.mkdir(exist_ok=True)
    note = BACKUPS / f"LAST-{source.upper()}-BACKUP-FAILED.txt"
    handler = logging.FileHandler(BACKUPS / LOG_NAME, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        log.info("run started (%s database)", source)
        ensure_docker()
        path = create_backup(source)
        try:
            rows = check_backup(path)
        except Exception:
            # keep the file for investigation, but never let it count as a good backup
            path.replace(path.with_name(path.name + ".failed"))
            raise
        summary = ", ".join(f"{table}={count}" for table, count in rows.items())
        log.info("backup passed the restore check: %s (%s)", path.name, summary)
        cleanup(BACKUPS, source)  # reached only when the new backup is good
        note.unlink(missing_ok=True)
        log.info("run finished")
    except Exception as error:  # whatever went wrong must be written down and reported
        reason = redact(str(error).strip() or type(error).__name__)
        log.error("FAILED: %s", reason)
        if not isinstance(error, BackupError):
            log.error(redact(traceback.format_exc()))
        note.write_text(f"{datetime.now():%Y-%m-%d %H:%M}\n{reason}\n", encoding="utf-8")
        answer = send_alert(f"The {source} backup FAILED.\n\n{reason.splitlines()[0]}")
        if answer is None:
            log.warning("the failure window could not be shown")
        else:
            log.info("failure window: %s", answer)
        raise
    finally:
        log.removeHandler(handler)
        handler.close()


# ---------- the daily schedule ----------


def background_python() -> str:
    """pythonw.exe is Python without a console window."""
    quiet = Path(sys.executable).with_name("pythonw.exe")
    return str(quiet if quiet.exists() else sys.executable)


def schedule(at: str) -> None:
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", at):
        raise BackupError("write the time as HH:MM, for example 20:00")
    if not SECRET_FILE.exists():
        raise BackupError("first save the connection string: python scripts/db_backup.py --setup-live")
    powershell(
        REGISTER_SCRIPT,
        TASK_NAME=TASK_NAME,
        TASK_PROGRAM=background_python(),
        TASK_ARGS=TASK_ARGUMENTS,
        TASK_FOLDER=str(ROOT),
        TASK_TIME=at,
    )
    print(f"Scheduled: every day at {at} (task name: {TASK_NAME}).")
    print("If the computer is off then, it runs when you next log in.")
    status()


def unschedule() -> None:
    powershell(
        "$ErrorActionPreference = 'Stop'; Unregister-ScheduledTask -TaskName $env:TASK_NAME -Confirm:$false",
        TASK_NAME=TASK_NAME,
    )
    print("The daily backup was removed. Existing backup files were kept.")


def run_now() -> None:
    powershell(
        "$ErrorActionPreference = 'Stop'; Start-ScheduledTask -TaskName $env:TASK_NAME", TASK_NAME=TASK_NAME
    )
    print("Started in the background. Wait about a minute, then run --status")


def status() -> None:
    print(powershell(STATUS_SCRIPT, TASK_NAME=TASK_NAME))
    live = sorted(BACKUPS.glob("live-*.sql.gz"))
    if not live:
        print("Newest live backup: none yet")
    else:
        made = backup_date(live[-1], "live")
        print(f"Newest live backup: {live[-1].name}")
        if made and datetime.now() - made > STALE_AFTER:
            print(f"WARNING: it is more than {STALE_AFTER.days} days old.")
    note = BACKUPS / "LAST-LIVE-BACKUP-FAILED.txt"
    if note.exists():
        print(f"WARNING: the last live backup FAILED:\n{note.read_text(encoding='utf-8').strip()}")


# ---------- looking around ----------


def peek(source: str = "local") -> None:
    newest = newest_backup(source)
    sql = read_backup(newest).decode("utf-8")
    print(f"File: {newest.name}")
    print("\nRows saved per table:")
    for table, rows in count_rows(sql).items():
        print(f"  {table:<18}{rows:>6}")
    print("\nHow one table is rebuilt (an instruction from the file):")
    start = sql.index("CREATE TABLE public.comments")
    print(sql[start : sql.index(");", start) + 2])


def demo_broken() -> None:
    """Damage copies of the newest backup (in a temporary folder) and confirm the check fails."""
    sql = read_backup(newest_backup())
    first_record = sql.index(b"\n", sql.index(b"COPY public.records ")) + 1
    cases = {
        "file cut in half": sql[: len(sql) // 2],
        # a text where the record id should be a number: only a real restore notices this
        "one damaged data line": sql[:first_record] + b"broken" + sql[first_record:],
    }
    with tempfile.TemporaryDirectory() as folder:
        for number, (title, damaged) in enumerate(cases.items(), start=1):
            path = Path(folder) / f"damaged-{number}.sql.gz"
            path.write_bytes(gzip.compress(damaged))
            print(f"\n=== Test {number}: {title}")
            try:
                check_backup(path)
            except BackupError as error:
                print(f"Caught, as it should be: {str(error).splitlines()[0]}")
            else:
                raise BackupError(f"the check did NOT notice: {title}")
    print("\nBoth damaged files were rejected. Your real backups were not changed.")


def demo_cleanup() -> None:
    """Run the cleanup rule on empty pretend files in a temporary folder."""
    now = datetime.now()
    scenarios = {
        "backups from the last three months": [0, 3, 10, 20, 40, 90],
        "the computer was off for months, all backups are old": [60, 70, 80, 90, 100],
    }
    for title, ages in scenarios.items():
        with tempfile.TemporaryDirectory() as folder:
            names = {f"local-{now - timedelta(days=age):%Y-%m-%d_%H%M%S}.sql.gz": age for age in ages}
            for name in [*names, "my-notes.txt"]:
                (Path(folder) / name).touch()
            cleanup_list = {path.name for path in old_backups(Path(folder), now)}
            print(f"\n=== {title}")
            for name, age in sorted(names.items(), key=lambda item: item[1]):
                print(f"  {age:>3} days old   {'DELETE' if name in cleanup_list else 'keep'}")
            verdict = "DELETE" if "my-notes.txt" in cleanup_list else "keep"
            print(f"  my-notes.txt    {verdict} (not a backup)")
    print(f"\nRule: delete after {KEEP_DAYS} days, but always keep the newest {KEEP_AT_LEAST} backups.")
    print("These were pretend files. Your real backups were not changed.")


def test_alert() -> None:
    print("A window should appear now. Press OK in it.")
    answer = send_alert("This is only a test. Nothing failed.", seconds=60)
    if answer is None:
        raise BackupError("the window could not be shown")
    print("You closed the window." if answer == "closed" else "Nobody pressed OK for 60 seconds.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Back up a Crossfit Records database and check it.")
    parser.add_argument("--live", action="store_true", help="use the live (Neon) database")
    parser.add_argument(
        "--from-clipboard", action="store_true", help="with --setup-live: read the copied string"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="restore-check the newest backup")
    mode.add_argument("--peek", action="store_true", help="show what the newest backup contains")
    mode.add_argument("--setup-live", action="store_true", help="save the live connection string, encrypted")
    mode.add_argument("--demo-broken", action="store_true", help="show that broken backups are caught")
    mode.add_argument("--demo-cleanup", action="store_true", help="show which old backups get deleted")
    mode.add_argument("--test-alert", action="store_true", help="show the failure window")
    mode.add_argument("--schedule", metavar="HH:MM", help="back up the live database every day")
    mode.add_argument("--unschedule", action="store_true", help="remove the daily backup")
    mode.add_argument("--run-now", action="store_true", help="start the scheduled backup now")
    mode.add_argument("--status", action="store_true", help="show the schedule and newest backup")
    args = parser.parse_args()
    if args.live and (args.demo_broken or args.demo_cleanup or args.test_alert):
        parser.error("the demonstrations never use the live database: remove --live")
    if args.from_clipboard and not args.setup_live:
        parser.error("--from-clipboard goes together with --setup-live")
    source = "live" if args.live else "local"
    try:
        if args.setup_live:
            setup_live(args.from_clipboard)
        elif args.schedule:
            schedule(args.schedule)
        elif args.unschedule:
            unschedule()
        elif args.run_now:
            run_now()
        elif args.status:
            status()
        elif args.check:
            check_backup(newest_backup(source))
        elif args.peek:
            peek(source)
        elif args.demo_broken:
            demo_broken()
        elif args.demo_cleanup:
            demo_cleanup()
        elif args.test_alert:
            test_alert()
        else:
            full_run(source)
    except BackupError as error:
        print(f"FAILED: {redact(str(error))}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
