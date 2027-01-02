import os
import threading
import sqlite3
import json
import logging
from datetime import datetime, timezone
from contextlib import contextmanager
from pathlib import Path

import config
from config import DB_PATH

logger = logging.getLogger(__name__)


def _inserted_id(cur: sqlite3.Cursor) -> int:
    """Row id of the INSERT just run on cur.

    sqlite3 types lastrowid as Optional because it is None before any INSERT;
    after one it is always set, so a None here means the statement did not
    insert anything and carrying on would attach rows to a missing parent.
    """
    row_id = cur.lastrowid
    if row_id is None:
        raise RuntimeError("INSERT did not produce a row id")
    return row_id


def utcnow() -> datetime:
    """Current UTC time as a naive datetime, the form every stored timestamp uses.

    Same value and isoformat() as the utcnow() it replaces, which
    Python 3.12+ deprecates and plans to remove.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


def use_account(account_pk: str | None) -> Path:
    """Point every later query at this account's own database file.

    Called whenever an account is signed in (password login, 2FA, a reused
    session), so the lists one account collects are only ever compared with
    that same account's earlier lists. None goes back to the unassigned file.

    The first time an account is seen, a database from before files were kept
    per account is adopted as this account's history, unless it records a
    different owner.
    """
    global DB_PATH
    if not account_pk:
        DB_PATH = config.DB_PATH
    else:
        target = config.db_path_for(str(account_pk))
        if not target.exists():
            _adopt_unassigned(config.DB_PATH, target, str(account_pk))
        DB_PATH = target
    init_db()
    return DB_PATH


def _adopt_unassigned(source: Path, target: Path, account_pk: str) -> None:
    """Move a pre-per-account database into this account's file, if it is theirs.

    Adopted when it holds at least one scan and either names this account as its
    owner or names no one (signing out cleared the owner row). A file that names
    another account is left where it is for that account to claim.
    """
    if not source.exists():
        return
    conn = sqlite3.connect(str(source))
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "scan_history" not in tables:
            return
        if not conn.execute("SELECT COUNT(*) FROM scan_history").fetchone()[0]:
            return  # nothing in it worth keeping
        owner = None
        if "account" in tables:
            row = conn.execute("SELECT pk FROM account WHERE id=1").fetchone()
            owner = str(row[0]) if row else None
        if owner is not None and owner != account_pk:
            logger.info("Unassigned database belongs to account %s, not %s; left in place.", owner, account_pk)
            return
        # Fold the write-ahead log into the main file, so the file moved below
        # is complete on its own.
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    os.replace(source, target)
    for suffix in ("-wal", "-shm"):
        leftover = source.with_name(source.name + suffix)
        if leftover.exists():
            leftover.unlink()
    logger.info("Existing database adopted as account %s's history (%s).", account_pk, target.name)


def get_connection():
    """Return a new SQLite connection with row_factory."""
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


# The connection of the transaction open in this thread, if any (transaction()).
_tx = threading.local()


@contextmanager
def db():
    """Context manager for database connections.

    Inside transaction() it hands out that transaction's connection and leaves
    committing to it; otherwise each block is its own connection and commit.
    """
    shared = getattr(_tx, "conn", None)
    if shared is not None:
        yield shared
        return
    conn = get_connection()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def transaction():
    """Make every write in the block land together, or none of them.

    A scan stores its result in several steps (snapshots, flags, events, the
    scan row). Committed one by one, a crash or Ctrl+C between them left a new
    snapshot without the events it implied: the next scan compared against
    that snapshot, and those departures were never recorded. One transaction
    per scan makes it all or nothing. Reads from other threads (the web page)
    keep seeing the previous state until it commits.
    """
    if getattr(_tx, "conn", None) is not None:
        yield  # already inside one: it is the outer block that commits
        return
    conn = get_connection()
    # Take the write lock up front, so the block cannot fail halfway for lack
    # of it.
    conn.execute("BEGIN IMMEDIATE")
    _tx.conn = conn
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        _tx.conn = None
        conn.close()


def init_db():
    """Initialize all database tables."""
    with db() as conn:
        conn.executescript("""
            -- Authenticated account info
            CREATE TABLE IF NOT EXISTS account (
                id          INTEGER PRIMARY KEY CHECK (id = 1),
                pk          TEXT NOT NULL,
                username    TEXT NOT NULL,
                full_name   TEXT,
                profile_pic_url TEXT,
                updated_at  TEXT NOT NULL
            );

            -- Follower snapshots (one per scan)
            CREATE TABLE IF NOT EXISTS follower_snapshots (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                scan_id         INTEGER,
                taken_at        TEXT NOT NULL,
                follower_count  INTEGER NOT NULL DEFAULT 0,
                missing         INTEGER NOT NULL DEFAULT 0  -- see save_follower_snapshot()
            );

            -- Individual followers per snapshot
            CREATE TABLE IF NOT EXISTS followers (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                snapshot_id INTEGER NOT NULL REFERENCES follower_snapshots(id) ON DELETE CASCADE,
                user_pk     TEXT NOT NULL,
                username    TEXT NOT NULL,
                full_name   TEXT,
                profile_pic_url TEXT,
                assumed     INTEGER NOT NULL DEFAULT 0  -- 1: kept without being observed
            );

            -- Following snapshots (one per scan)
            CREATE TABLE IF NOT EXISTS following_snapshots (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                scan_id         INTEGER,
                taken_at        TEXT NOT NULL,
                following_count INTEGER NOT NULL DEFAULT 0
            );

            -- Individual users I follow per snapshot
            CREATE TABLE IF NOT EXISTS following (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                snapshot_id INTEGER NOT NULL REFERENCES following_snapshots(id) ON DELETE CASCADE,
                user_pk     TEXT NOT NULL,
                username    TEXT NOT NULL,
                full_name   TEXT,
                profile_pic_url TEXT
            );

            -- Events detected (unfollows, blocks, deactivations)
            CREATE TABLE IF NOT EXISTS events (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                user_pk         TEXT NOT NULL,
                username        TEXT NOT NULL,
                full_name       TEXT,
                profile_pic_url TEXT,
                event_type      TEXT NOT NULL,   -- unfollowed | blocked | deactivated | new_follower | reactivated
                still_following INTEGER NOT NULL DEFAULT 0,  -- 1 if I still follow this person
                detected_at     TEXT NOT NULL,
                details         TEXT,            -- JSON string for extra info
                returned_at     TEXT             -- set when the person is back in the follower list
            );

            -- Scan history
            CREATE TABLE IF NOT EXISTS scan_history (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at      TEXT NOT NULL,
                completed_at    TEXT,
                status          TEXT NOT NULL DEFAULT 'running',  -- running | completed | failed | offline
                new_followers   INTEGER DEFAULT 0,
                lost_followers  INTEGER DEFAULT 0,
                error_message   TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_events_type ON events(event_type);
            CREATE INDEX IF NOT EXISTS idx_events_detected ON events(detected_at);
            CREATE INDEX IF NOT EXISTS idx_events_user_pk ON events(user_pk);
            CREATE INDEX IF NOT EXISTS idx_followers_snapshot ON followers(snapshot_id);
            CREATE INDEX IF NOT EXISTS idx_followers_user ON followers(user_pk);
            CREATE INDEX IF NOT EXISTS idx_following_snapshot ON following(snapshot_id);
        """)

        # Migration: returned_at was added after the first databases were
        # created, and CREATE TABLE IF NOT EXISTS cannot add a column to a
        # table that already exists. SQLite has no ADD COLUMN IF NOT EXISTS, so
        # the column list is read first. Running this twice is harmless.
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(events)")}
        if "returned_at" not in columns:
            conn.execute("ALTER TABLE events ADD COLUMN returned_at TEXT")
            logger.info("events tablosuna returned_at sütunu eklendi")

        # Same reason, for followers.assumed. Every row written before it
        # existed was a real observation, so the default of 0 is the truth.
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(followers)")}
        if "assumed" not in columns:
            conn.execute("ALTER TABLE followers ADD COLUMN assumed INTEGER NOT NULL DEFAULT 0")
            logger.info("followers tablosuna assumed sütunu eklendi")

        # And for follower_snapshots.missing. Whether an older list had come back
        # short is not known; the usual case is that it had not.
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(follower_snapshots)")}
        if "missing" not in columns:
            conn.execute("ALTER TABLE follower_snapshots ADD COLUMN missing INTEGER NOT NULL DEFAULT 0")
            logger.info("follower_snapshots tablosuna missing sütunu eklendi")

        # events.window_start: the start of the span an event happened in, kept
        # on the row instead of worked out from old snapshots on every read, so
        # old snapshots can be deleted without losing any event's dates. Rows
        # from before the column existed get it now, while every snapshot they
        # refer to is still there.
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(events)")}
        if "window_start" not in columns:
            conn.execute("ALTER TABLE events ADD COLUMN window_start TEXT")
            conn.execute(f"UPDATE events SET window_start = ({_WINDOW_START})")
            logger.info("events tablosuna window_start sütunu eklendi")


# ── Account ──────────────────────────────────────────────────────────────────

def save_account(pk: str, username: str, full_name: str, profile_pic_url: str | None):
    with db() as conn:
        conn.execute("""
            INSERT INTO account (id, pk, username, full_name, profile_pic_url, updated_at)
            VALUES (1, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                pk=excluded.pk,
                username=excluded.username,
                full_name=excluded.full_name,
                profile_pic_url=excluded.profile_pic_url,
                updated_at=excluded.updated_at
        """, (pk, username, full_name, profile_pic_url, utcnow().isoformat()))


def get_account():
    with db() as conn:
        row = conn.execute("SELECT * FROM account WHERE id=1").fetchone()
        return dict(row) if row else None


# ── Snapshots ─────────────────────────────────────────────────────────────────

def save_follower_snapshot(scan_id: int, users: list[dict],
                           assumed_pks: frozenset = frozenset(), missing: int = 0) -> int:
    """Save a follower snapshot and return its id.

    assumed_pks are people kept in the snapshot without having been observed:
    the listing omitted them and Instagram could not be asked. They stay in so
    the next scan looks at them again, and are flagged so nothing later treats
    that row as a sighting — see the departure window in get_events().

    missing says how many more followers the profile showed, if the first list
    (or the one that replaced it) came back short; 0 for a complete one.
    """
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO follower_snapshots (scan_id, taken_at, follower_count, missing) VALUES (?,?,?,?)",
            (scan_id, utcnow().isoformat(), len(users), missing)
        )
        snapshot_id = _inserted_id(cur)
        conn.executemany(
            "INSERT INTO followers"
            " (snapshot_id, user_pk, username, full_name, profile_pic_url, assumed)"
            " VALUES (?,?,?,?,?,?)",
            [(snapshot_id, u["pk"], u["username"], u.get("full_name"),
              u.get("profile_pic_url"), 1 if u["pk"] in assumed_pks else 0)
             for u in users]
        )
        return snapshot_id


def save_following_snapshot(scan_id: int, users: list[dict]) -> int:
    """Save a following snapshot and return its id."""
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO following_snapshots (scan_id, taken_at, following_count) VALUES (?,?,?)",
            (scan_id, utcnow().isoformat(), len(users))
        )
        snapshot_id = _inserted_id(cur)
        conn.executemany(
            "INSERT INTO following (snapshot_id, user_pk, username, full_name, profile_pic_url) VALUES (?,?,?,?,?)",
            [(snapshot_id, u["pk"], u["username"], u.get("full_name"), u.get("profile_pic_url")) for u in users]
        )
        return snapshot_id


def get_latest_follower_snapshot_users() -> list[dict]:
    """
    Return all users from the PREVIOUS (second-most-recent) follower snapshot.

    This function is called in tracker_service BEFORE the new snapshot is saved,
    so the DB still contains snapshots from previous runs only.
    OFFSET 1 is intentionally NOT used here — we simply return the most recent
    snapshot at call-time, which is the baseline for comparison.

    If no previous snapshot exists (first scan), returns an empty list.
    """
    with db() as conn:
        snap = conn.execute(
            "SELECT id FROM follower_snapshots ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if not snap:
            return []
        rows = conn.execute(
            "SELECT user_pk, username, full_name, profile_pic_url FROM followers WHERE snapshot_id=?",
            (snap["id"],)
        ).fetchall()
        return [dict(r) for r in rows]


def get_latest_follower_snapshot_missing() -> int:
    """How many followers the most recent list lacks — see save_follower_snapshot()."""
    with db() as conn:
        snap = conn.execute(
            "SELECT missing FROM follower_snapshots ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return snap["missing"] if snap else 0


def get_latest_following_snapshot_users() -> list[dict]:
    """Return all users from the most recent following snapshot."""
    with db() as conn:
        snap = conn.execute(
            "SELECT id FROM following_snapshots ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if not snap:
            return []
        rows = conn.execute(
            "SELECT user_pk, username, full_name, profile_pic_url FROM following WHERE snapshot_id=?",
            (snap["id"],)
        ).fetchall()
        return [dict(r) for r in rows]


def sync_usernames() -> int:
    """Bring the names on events up to date with the latest lists.

    An event keeps the username and full name the person had when it was
    recorded; people rename themselves. Whoever appears in the newest follower
    or following list (matched by user_pk, which never changes) gets the name
    shown there, so the lists and `cli.py unfollow <name>` use current names.
    Returns the number of events changed.
    """
    with db() as conn:
        current = """
            SELECT user_pk, username, full_name FROM following
             WHERE snapshot_id = (SELECT MAX(id) FROM following_snapshots)
            UNION ALL
            SELECT user_pk, username, full_name FROM followers
             WHERE snapshot_id = (SELECT MAX(id) FROM follower_snapshots)
               AND assumed = 0
        """
        conn.execute(f"""
            WITH latest AS ({current})
            UPDATE events
               SET username = (SELECT l.username FROM latest l WHERE l.user_pk = events.user_pk LIMIT 1),
                   full_name = (SELECT l.full_name FROM latest l WHERE l.user_pk = events.user_pk LIMIT 1)
             WHERE EXISTS (
                SELECT 1 FROM latest l
                 WHERE l.user_pk = events.user_pk
                   AND (l.username IS NOT events.username OR l.full_name IS NOT events.full_name)
             )
        """)
        # Not rowcount: sqlite3 leaves that at -1 for a statement that starts with WITH.
        return conn.execute("SELECT changes()").fetchone()[0]


def find_people_by_username(username: str) -> list[dict]:
    """Everyone recorded under this username, most likely match first.

    The latest following list comes first: it holds the people this account
    follows, and so the ones it can unfollow. Then events, newest first. One
    row per person (user_pk); case is ignored, as Instagram ignores it. A
    username can pass to another account after a rename, so more than one
    person can come back.
    """
    name = username.strip().lstrip("@").lower()
    found: dict[str, dict] = {}
    with db() as conn:
        snap = conn.execute("SELECT id FROM following_snapshots ORDER BY id DESC LIMIT 1").fetchone()
        if snap:
            for r in conn.execute(
                "SELECT user_pk, username, full_name FROM following "
                "WHERE snapshot_id=? AND lower(username)=?",
                (snap["id"], name),
            ):
                found.setdefault(r["user_pk"], {**dict(r), "followed": True, "detected_at": None})
        for r in conn.execute(
            "SELECT user_pk, username, full_name, detected_at FROM events "
            "WHERE lower(username)=? ORDER BY detected_at DESC",
            (name,),
        ):
            found.setdefault(r["user_pk"], {**dict(r), "followed": False})
    return list(found.values())


def find_people_by_pk(user_pk: str) -> list[dict]:
    """The records of one person (same shape as find_people_by_username)."""
    with db() as conn:
        snap = conn.execute("SELECT id FROM following_snapshots ORDER BY id DESC LIMIT 1").fetchone()
        if snap:
            row = conn.execute(
                "SELECT user_pk, username, full_name FROM following WHERE snapshot_id=? AND user_pk=?",
                (snap["id"], user_pk),
            ).fetchone()
            if row:
                return [{**dict(row), "followed": True, "detected_at": None}]
        row = conn.execute(
            "SELECT user_pk, username, full_name, detected_at FROM events "
            "WHERE user_pk=? ORDER BY detected_at DESC LIMIT 1",
            (user_pk,),
        ).fetchone()
        return [{**dict(row), "followed": False}] if row else []


def get_snapshot_count() -> int:
    with db() as conn:
        row = conn.execute("SELECT COUNT(*) as c FROM follower_snapshots").fetchone()
        return row["c"] if row else 0


# ── Events ────────────────────────────────────────────────────────────────────

def save_event(user_pk: str, username: str, full_name: str | None,
               profile_pic_url: str | None, event_type: str,
               still_following: bool = False, details: dict | None = None):
    with db() as conn:
        conn.execute("""
            INSERT INTO events
              (user_pk, username, full_name, profile_pic_url, event_type, still_following, detected_at, details)
            VALUES (?,?,?,?,?,?,?,?)
        """, (
            user_pk, username, full_name, profile_pic_url,
            event_type, 1 if still_following else 0,
            utcnow().isoformat(),
            json.dumps(details) if details else None
        ))


# Instagram records no unfollow event, only who follows an account right now,
# so the moment someone left is not knowable — all this tool can honestly say is
# "between these two scans". The lower bound is the start of the last completed
# scan before this event, because that scan is where the person was last seen
# present; using its completion time instead would exclude a departure that
# happened while that scan was still running.
#
# Only completed scans count. A failed scan saves no snapshot, so it observed
# nothing and cannot narrow the window — and fail_scan() stamps completed_at
# too, which is why the status is checked rather than the timestamp alone.
_LAST_SCAN_START = """
    SELECT s.started_at FROM scan_history s
     WHERE s.status = 'completed'
       AND s.completed_at IS NOT NULL
       AND s.completed_at < events.detected_at
     ORDER BY s.completed_at DESC
     LIMIT 1
"""

# For a departure the bound is narrower and has to be tied to the person: the
# last completed scan whose snapshot really contains them. Usually that is the
# previous scan, the same answer as above. It differs after a scan that could
# not verify an absence — that scan kept the person in its snapshot so the next
# one would look again, but it never saw them, and treating its row as a
# sighting would put the start of the window after the moment they may already
# have been gone.
_LAST_SIGHTING_START = """
    SELECT s.started_at FROM scan_history s
      JOIN follower_snapshots fs ON fs.scan_id = s.id
      JOIN followers f ON f.snapshot_id = fs.id
     WHERE s.status = 'completed'
       AND s.completed_at IS NOT NULL
       AND s.completed_at < events.detected_at
       AND f.user_pk = events.user_pk
       AND f.assumed = 0
     ORDER BY s.completed_at DESC
     LIMIT 1
"""

_WINDOW_START = f"""
    CASE WHEN events.event_type IN ('unfollowed', 'blocked', 'deactivated')
         THEN ({_LAST_SIGHTING_START})
         ELSE ({_LAST_SCAN_START})
    END
"""


def get_events(event_type: str | None = None, limit: int = 200,
               include_returned: bool = False, before: int | None = None) -> list[dict]:
    """Events, newest first; limit=-1 returns all of them, before=<id> older ones.

    Departures the person has since reversed are left out by default: the lists
    are read as the current state, so a returned follower listed under
    "unfollowed" is simply wrong. Pass include_returned=True for the full
    history.
    """
    with db() as conn:
        rows = conn.execute(
            """
            SELECT * FROM events
             WHERE (:type IS NULL OR event_type = :type)
               AND (:include_returned OR returned_at IS NULL)
               AND (:before IS NULL OR id < :before)
             ORDER BY id DESC
             LIMIT :limit
            """,
            {"type": event_type, "include_returned": include_returned, "before": before, "limit": limit},
        ).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d["still_following"] = bool(d["still_following"])
            d["details"] = json.loads(d["details"]) if d.get("details") else None
            result.append(d)
        return result


def record_window_starts() -> int:
    """Store window_start on every event that does not have it yet.

    Run by each scan after it records its events and before it is marked
    completed, so the scan in progress is not counted as a sighting. Must run
    before prune_snapshots(): the departure window is found in the snapshots.
    """
    with db() as conn:
        cur = conn.execute(f"UPDATE events SET window_start = ({_WINDOW_START}) WHERE window_start IS NULL")
        return cur.rowcount


def prune_snapshots(keep: int) -> int:
    """Delete all but the newest `keep` follower and following snapshots.

    Their rows go with them (ON DELETE CASCADE). Returns the number of snapshots
    deleted. Nothing reads an older snapshot once events carry their own
    window_start; the newest one is the baseline for the next scan.
    """
    keep = max(1, keep)
    deleted = 0
    with db() as conn:
        for table in ("follower_snapshots", "following_snapshots"):
            cur = conn.execute(
                f"DELETE FROM {table} WHERE id NOT IN "
                f"(SELECT id FROM {table} ORDER BY id DESC LIMIT ?)",
                (keep,),
            )
            deleted += cur.rowcount
    return deleted


def close_interrupted_scans() -> int:
    """Mark scans left on 'running' by a killed process as failed.

    Call it only while holding the Instagram lock (ig.exclusive), which a scan
    holds from start to end: then no scan is really running. completed_at stays
    empty, so the rate guard still measures from when that scan began.
    """
    with db() as conn:
        cur = conn.execute(
            "UPDATE scan_history SET status='failed', error_message=? WHERE status='running'",
            ("Tarama yarıda kaldı: uygulama tarama sırasında kapandı.",),
        )
        return cur.rowcount


def update_event_still_following(user_pk: str, still_following: bool):
    """Update still_following flag for a user's latest event."""
    with db() as conn:
        conn.execute(
            "UPDATE events SET still_following=? WHERE user_pk=? AND event_type IN ('unfollowed','blocked','deactivated')",
            (1 if still_following else 0, user_pk)
        )


def sync_still_following(following_pks: set[str], complete: bool = True) -> int:
    """Re-derive still_following for *every* event from the current following list.

    complete=False says that the list is known to be missing people: flags are
    then only set, never cleared.

    The scan can only refresh people it sees change in that one run, so anyone
    who dropped out of the follower list in an earlier scan kept whatever flag
    they were first recorded with — forever. Unfollowing them on the phone
    never cleared the "Hala Takip Ediyorsunuz" warning, because no later scan
    ever looked at them again.

    Returns the number of rows whose flag actually changed.
    """
    with db() as conn:
        conn.execute(
            "CREATE TEMP TABLE _current_following (user_pk TEXT PRIMARY KEY)"
        )
        conn.executemany(
            "INSERT OR IGNORE INTO _current_following (user_pk) VALUES (?)",
            [(pk,) for pk in following_pks],
        )
        in_list = "user_pk IN (SELECT user_pk FROM _current_following)"
        changed = conn.execute(
            f"UPDATE events SET still_following = 1 WHERE still_following = 0 AND {in_list}"
        ).rowcount
        if complete:
            changed += conn.execute(
                f"UPDATE events SET still_following = 0 WHERE still_following = 1 AND NOT {in_list}"
            ).rowcount
        conn.execute("DROP TABLE _current_following")
        return changed


# A departure is only true until the person comes back. These are the event
# types that claim someone left; new_follower is not one of them.
DEPARTURE_TYPES = ("unfollowed", "blocked", "deactivated")


def sync_returned(follower_pks: set[str]) -> int:
    """Close departure events for anyone who is in the follower list again.

    Without this the lists answer "who has ever left?" while reading as "who is
    gone right now". Someone Instagram dropped from a single enumeration, or who
    left and came back, stayed on the list for good.

    The row is kept — only stamped — so the history survives and a later
    departure still creates its own event.

    Returns the number of events closed.
    """
    if not follower_pks:
        return 0
    placeholders = ",".join("?" for _ in DEPARTURE_TYPES)
    with db() as conn:
        conn.execute("CREATE TEMP TABLE _current_followers (user_pk TEXT PRIMARY KEY)")
        conn.executemany(
            "INSERT OR IGNORE INTO _current_followers (user_pk) VALUES (?)",
            [(pk,) for pk in follower_pks],
        )
        cur = conn.execute(
            f"""
            UPDATE events
               SET returned_at = ?
             WHERE returned_at IS NULL
               AND event_type IN ({placeholders})
               AND user_pk IN (SELECT user_pk FROM _current_followers)
            """,
            (utcnow().isoformat(), *DEPARTURE_TYPES),
        )
        changed = cur.rowcount
        conn.execute("DROP TABLE _current_followers")
        return changed


def get_dashboard_stats() -> dict:
    with db() as conn:
        total_events = conn.execute("SELECT COUNT(*) as c FROM events").fetchone()["c"]
        # The dashboard reports the present, so a departure the person has
        # since reversed does not count. See sync_returned().
        unfollowed = conn.execute(
            "SELECT COUNT(*) as c FROM events WHERE event_type='unfollowed' AND returned_at IS NULL"
        ).fetchone()["c"]
        blocked = conn.execute(
            "SELECT COUNT(*) as c FROM events WHERE event_type='blocked' AND returned_at IS NULL"
        ).fetchone()["c"]
        deactivated = conn.execute(
            "SELECT COUNT(*) as c FROM events WHERE event_type='deactivated' AND returned_at IS NULL"
        ).fetchone()["c"]
        new_followers = conn.execute("SELECT COUNT(*) as c FROM events WHERE event_type='new_follower'").fetchone()["c"]
        still_following = conn.execute(
            "SELECT COUNT(*) as c FROM events WHERE still_following=1 AND returned_at IS NULL"
            " AND event_type IN ('unfollowed','blocked','deactivated')"
        ).fetchone()["c"]

        # Latest follower count
        snap = conn.execute("SELECT follower_count FROM follower_snapshots ORDER BY id DESC LIMIT 1").fetchone()
        follower_count = snap["follower_count"] if snap else 0

        # Latest following count
        fsnap = conn.execute("SELECT following_count FROM following_snapshots ORDER BY id DESC LIMIT 1").fetchone()
        following_count = fsnap["following_count"] if fsnap else 0

        total_scans = conn.execute("SELECT COUNT(*) as c FROM scan_history WHERE status='completed'").fetchone()["c"]
        last_scan = conn.execute(
            "SELECT completed_at FROM scan_history WHERE status='completed' ORDER BY id DESC LIMIT 1"
        ).fetchone()

        return {
            "total_events": total_events,
            "unfollowed": unfollowed,
            "blocked": blocked,
            "deactivated": deactivated,
            "new_followers": new_followers,
            "still_following_count": still_following,
            "follower_count": follower_count,
            "following_count": following_count,
            "total_scans": total_scans,
            "last_scan": last_scan["completed_at"] if last_scan else None,
        }


# ── Scan history ──────────────────────────────────────────────────────────────

def create_scan() -> int:
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO scan_history (started_at, status) VALUES (?,?)",
            (utcnow().isoformat(), "running")
        )
        return _inserted_id(cur)


def complete_scan(scan_id: int, new_followers: int, lost_followers: int):
    with db() as conn:
        conn.execute(
            "UPDATE scan_history SET status='completed', completed_at=?, new_followers=?, lost_followers=? WHERE id=?",
            (utcnow().isoformat(), new_followers, lost_followers, scan_id)
        )


def fail_scan(scan_id: int, error: str, status: str = "failed"):
    """Record how a scan ended; status 'offline' means it never reached Instagram."""
    with db() as conn:
        conn.execute(
            "UPDATE scan_history SET status=?, completed_at=?, error_message=? WHERE id=?",
            (status, utcnow().isoformat(), error, scan_id)
        )


def get_scan_history(limit: int = 20, before: int | None = None) -> list[dict]:
    """Scans, newest first; before=<id> returns older ones."""
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM scan_history WHERE (:before IS NULL OR id < :before) ORDER BY id DESC LIMIT :limit",
            {"before": before, "limit": limit},
        ).fetchall()
        return [dict(r) for r in rows]


def get_last_scan_time() -> str | None:
    """ISO timestamp of the last request this app made to Instagram.

    Every scan that reached Instagram counts, whatever its status. A failed one
    still enumerated part of the follower list, and a row left on 'running' means
    the process was killed mid-scan — the moment when retrying immediately is most
    dangerous.

    Prefers completed_at: scans take several minutes under the current pacing,
    so measuring the cooldown from started_at would let the next one begin long
    before the intended quiet period had actually elapsed.
    """
    with db() as conn:
        row = conn.execute(
            "SELECT COALESCE(completed_at, started_at) AS last_at "
            "FROM scan_history WHERE status <> 'offline' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return row["last_at"] if row else None


def get_current_scan() -> dict | None:
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM scan_history WHERE status='running' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None
