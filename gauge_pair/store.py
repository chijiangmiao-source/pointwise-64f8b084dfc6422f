"""Persistent, crash-safe store for reserving pairs of standard gauge blocks.

Public entry point: :func:`open_store`.

A store keeps an inventory of gauge blocks (``piece id -> positive integer
thickness``).  :meth:`Store.reserve` hands out two *distinct* available blocks
whose thickness sum lies in a half-open target range ``[low, high)``.  The
chosen pair is the one with the lowest total thickness; ties are broken by the
lexicographically smallest ascending pair of ids.

Design
------
* SQLite is the source of truth.  Every mutation runs in one transaction, so a
  hard kill can never leave a pair half-reserved or half-returned.
* A compact ``summary`` table holds one row per *available* thickness: the
  number of available pieces plus the two smallest available piece ids.  That
  is all the pair search needs, so a cold lookup never touches the large
  ``avail`` table.  Cold-start read volume and RSS scale with the number of
  distinct thicknesses (<= 4096), never with the piece count.
* The summary is mirrored in memory behind a version counter in ``meta``.
  Writers take ``BEGIN IMMEDIATE``, verify the version and reload if another
  workstation wrote in between.  Two independent workstations therefore see
  each other's reservations and always hand out disjoint, still-available
  pairs.
"""

from __future__ import annotations

import bisect
import os
import sqlite3
import threading

__all__ = ["Store", "Pair", "open_store"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS avail (
    id INTEGER PRIMARY KEY,
    thickness INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS avail_thickness ON avail (thickness, id);
CREATE TABLE IF NOT EXISTS held (
    id INTEGER PRIMARY KEY,
    thickness INTEGER NOT NULL,
    token TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS held_token ON held (token);
CREATE TABLE IF NOT EXISTS tokens (
    token TEXT PRIMARY KEY,
    low INTEGER NOT NULL,
    high INTEGER NOT NULL,
    found INTEGER NOT NULL,
    a INTEGER,
    b INTEGER,
    released INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS summary (
    thickness INTEGER PRIMARY KEY,
    cnt INTEGER NOT NULL,
    id1 INTEGER,
    id2 INTEGER
);
"""

_CHUNK = 400
_PAGE_CACHE_KIB = 2048


class Pair(list):
    """The two reserved piece ids in ascending order.

    A ``list`` subclass, so it unpacks, indexes and serialises like a list,
    while comparing equal to tuples and lists holding the same two ids.
    """

    __slots__ = ()

    def __eq__(self, other):
        if isinstance(other, (list, tuple)) and len(other) == 2:
            return self[0] == other[0] and self[1] == other[1]
        return NotImplemented

    def __ne__(self, other):
        result = self.__eq__(other)
        return result if result is NotImplemented else not result

    __hash__ = None  # mutable

    def __repr__(self):
        return "[%d, %d]" % (self[0], self[1])


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _token_key(token):
    if isinstance(token, bool) or not isinstance(token, (str, int)):
        raise TypeError("token must be str or int")
    return ("s:" if isinstance(token, str) else "i:") + str(token)


def _resolve_db_path(path):
    """Accept either a directory (preferred) or an explicit database file."""
    raw = os.fspath(path)
    if not isinstance(raw, str):
        raw = os.fsdecode(raw)
    if os.path.isdir(raw):
        return os.path.join(raw, "gauge_pair.sqlite3")
    if os.path.exists(raw):
        return raw
    if raw.lower().endswith((".sqlite3", ".sqlite", ".db")):
        parent = os.path.dirname(os.path.abspath(raw))
        if parent:
            os.makedirs(parent, exist_ok=True)
        return raw
    os.makedirs(raw, exist_ok=True)
    return os.path.join(raw, "gauge_pair.sqlite3")


class Store:
    """One workstation connection to a gauge-pair store."""

    def __init__(self, path, timeout=60.0):
        self.path = os.fspath(path)
        self._db_path = _resolve_db_path(self.path)
        self._lock = threading.RLock()
        self._closed = False
        self._version = None
        self._summary = {}      # thickness -> [available_count, id1, id2]
        self._names = []        # sorted unique available thicknesses
        self._items = []        # sorted thicknesses, each once, twice if cnt >= 2
        self._dirty = set()     # thicknesses whose summary row must be written
        self._need_ids = set()  # thicknesses whose two smallest ids must requery

        self._conn = sqlite3.connect(
            self._db_path,
            timeout=timeout,
            isolation_level=None,
            check_same_thread=False,
        )
        conn = self._conn
        conn.execute("PRAGMA busy_timeout=%d" % int(timeout * 1000))
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-%d" % _PAGE_CACHE_KIB)
        conn.executescript(_SCHEMA)
        conn.execute("INSERT OR IGNORE INTO meta (k, v) VALUES ('version', 0)")
        self._version = None

    # ---------------------------------------------------------------- basics
    def _ensure_open(self):
        if self._closed:
            raise ValueError("store is closed")

    def _rollback_quiet(self):
        try:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        self._dirty.clear()
        self._need_ids.clear()

    def _invalidate_cache(self):
        self._version = None
        self._summary = {}
        self._names = []
        self._items = []
        self._dirty.clear()
        self._need_ids.clear()

    # ----------------------------------------------------------- cache mgmt
    def _load_summary(self):
        rows = self._conn.execute(
            "SELECT thickness, cnt, id1, id2 FROM summary ORDER BY thickness"
        ).fetchall()
        summary = {}
        names = []
        items = []
        for thickness, cnt, id1, id2 in rows:
            summary[thickness] = [cnt, id1, id2]
            names.append(thickness)
            items.append(thickness)
            if cnt >= 2:
                items.append(thickness)
        self._summary = summary
        self._names = names
        self._items = items

    def _check_version(self):
        row = self._conn.execute("SELECT v FROM meta WHERE k='version'").fetchone()
        version = row[0] if row is not None else 0
        if version != self._version:
            self._load_summary()
            self._version = version

    def _bump_version(self):
        version = (self._version if self._version is not None else 0) + 1
        self._conn.execute("UPDATE meta SET v=? WHERE k='version'", (version,))
        self._version = version

    # --------------------------------------------------- in-memory summary
    def _summary_add(self, piece_id, thickness):
        entry = self._summary.get(thickness)
        if entry is None:
            self._summary[thickness] = [1, piece_id, None]
            bisect.insort(self._names, thickness)
            bisect.insort(self._items, thickness)
            self._dirty.add(thickness)
            return
        count = entry[0]
        entry[0] = count + 1
        if count == 1:
            bisect.insort(self._items, thickness)  # second copy
        id1, id2 = entry[1], entry[2]
        if id1 is None or piece_id < id1:
            entry[1], entry[2] = piece_id, id1
        elif id2 is None or piece_id < id2:
            entry[2] = piece_id
        self._dirty.add(thickness)

    def _summary_remove(self, piece_id, thickness):
        entry = self._summary[thickness]
        count = entry[0] - 1
        entry[0] = count
        if count <= 0:
            del self._summary[thickness]
            position = bisect.bisect_left(self._names, thickness)
            self._names.pop(position)
            position = bisect.bisect_left(self._items, thickness)
            self._items.pop(position)
            self._dirty.add(thickness)
            self._need_ids.discard(thickness)
            return
        if count == 1:
            position = bisect.bisect_left(self._items, thickness)
            self._items.pop(position)  # drop the second copy
        if piece_id == entry[1] or piece_id == entry[2]:
            self._need_ids.add(thickness)
        self._dirty.add(thickness)

    def _resolve_ids(self):
        if not self._need_ids:
            return
        for thickness in self._need_ids:
            entry = self._summary.get(thickness)
            if entry is None:
                continue
            rows = self._conn.execute(
                "SELECT id FROM avail WHERE thickness=? ORDER BY id LIMIT 2",
                (thickness,),
            ).fetchall()
            entry[1] = rows[0][0] if len(rows) > 0 else None
            entry[2] = rows[1][0] if len(rows) > 1 else None
        self._need_ids.clear()

    def _flush_summary(self):
        self._resolve_ids()
        if not self._dirty:
            return
        rows = []
        dead = []
        for thickness in self._dirty:
            entry = self._summary.get(thickness)
            if entry is None or entry[0] <= 0:
                dead.append((thickness,))
            else:
                rows.append((thickness, entry[0], entry[1], entry[2]))
        if dead:
            self._conn.executemany("DELETE FROM summary WHERE thickness=?", dead)
        if rows:
            self._conn.executemany(
                "INSERT INTO summary (thickness, cnt, id1, id2) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(thickness) DO UPDATE SET "
                "cnt=excluded.cnt, id1=excluded.id1, id2=excluded.id2",
                rows,
            )
        self._dirty.clear()

    # --------------------------------------------------------------- search
    def _find_pair(self, low, high):
        """Return [(chosen ids..., thicknesses...)] for the optimal pair or None.

        Picks the smallest achievable total in ``[low, high)`` over a sorted
        multiset where a thickness appears twice when at least two pieces of it
        are available.  Equal totals are resolved by the lexicographically
        smallest ascending id pair.  Only in-memory state is consulted.
        """
        if high <= low:
            return None
        items = self._items
        m = len(items)
        if m < 2:
            return None

        # Smallest total >= low (classic sorted two-pointer).
        i, j = 0, m - 1
        best_total = None
        while i < j:
            total = items[i] + items[j]
            if total < low:
                i += 1
            else:
                if best_total is None or total < best_total:
                    best_total = total
                j -= 1
        if best_total is None or best_total >= high:
            return None

        # Among all thickness pairs summing to best_total, take the smallest ids.
        summary = self._summary
        names = self._names
        best = None  # (id_lo, id_hi), (id, t), (id, t)
        limit = best_total // 2
        for a in names:
            if a > limit:
                break
            b = best_total - a
            other = summary.get(b)
            if other is None:
                continue
            if a == b:
                if summary[a][0] < 2:
                    continue
                id_lo, id_hi = summary[a][1], summary[a][2]
                candidate = ((id_lo, id_hi), (id_lo, a), (id_hi, b))
            else:
                ia = summary[a][1]
                ib = other[1]
                if ia < ib:
                    candidate = ((ia, ib), (ia, a), (ib, b))
                else:
                    candidate = ((ib, ia), (ib, b), (ia, a))
            if best is None or candidate < best:
                best = candidate
        if best is None:  # pragma: no cover - defensive
            return None
        return [best[1], best[2]]

    # ---------------------------------------------------------------- apply
    def apply(self, changes):
        """Add, retype or delete gauge blocks.

        ``changes`` maps piece id -> positive thickness, or ``None`` to delete;
        any iterable of ``(id, thickness_or_None)`` pairs is accepted too.
        Reserved pieces may neither be deleted nor modified; the whole batch is
        atomic and any conflict raises ``ValueError``.
        """
        self._ensure_open()
        try:
            iterator = changes.items()
        except AttributeError:
            try:
                iterator = iter(changes)
            except TypeError:
                raise TypeError(
                    "changes must map id -> thickness/None or be an iterable of "
                    "(id, thickness/None) pairs"
                )

        with self._lock:
            self._ensure_open()
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._check_version()
                touched = False
                batch = []
                for item in iterator:
                    try:
                        piece_id, value = item
                    except (TypeError, ValueError):
                        raise TypeError(
                            "each change must be an (id, thickness/None) pair"
                        )
                    if not _is_int(piece_id):
                        raise TypeError("piece id must be int")
                    if value is not None and (not _is_int(value) or value <= 0):
                        raise ValueError("thickness must be a positive integer")
                    batch.append((piece_id, value))
                    if len(batch) >= _CHUNK:
                        self._apply_chunk(batch)
                        touched = True
                        batch = []
                if batch:
                    self._apply_chunk(batch)
                    touched = True
                if touched:
                    self._flush_summary()
                    self._bump_version()
                self._conn.execute("COMMIT")
            except BaseException:
                self._rollback_quiet()
                self._invalidate_cache()
                raise

    def _apply_chunk(self, chunk):
        # Within one batch the last assignment to an id wins; dedupe so the
        # SQL statements and the summary never see the same id twice.
        latest = {}
        for piece_id, value in chunk:
            latest[piece_id] = value
        chunk = list(latest.items())
        ids = [piece_id for piece_id, _ in chunk]
        marks = ",".join("?" * len(ids))
        avail = {
            row[0]: row[1]
            for row in self._conn.execute(
                "SELECT id, thickness FROM avail WHERE id IN (%s)" % marks, ids
            )
        }
        held = {
            row[0]: row[1]
            for row in self._conn.execute(
                "SELECT id, thickness FROM held WHERE id IN (%s)" % marks, ids
            )
        }
        for piece_id, value in chunk:
            if piece_id in held:
                # A reserved piece must not be deleted or modified.  Naming it
                # again with its current thickness is a no-op and is tolerated
                # so that bulk re-registration of an inventory does not fail
                # just because a few pieces are checked out.
                if value is None or value != held[piece_id]:
                    raise ValueError(
                        "piece %r is reserved and cannot be changed" % (piece_id,)
                    )

        deletes = []
        inserts = []
        for piece_id, value in chunk:
            if piece_id in held:
                continue
            old = avail.get(piece_id)
            if value is None:
                if old is not None:
                    deletes.append((piece_id, old))
            elif old is None:
                inserts.append((piece_id, value))
            elif old != value:
                deletes.append((piece_id, old))
                inserts.append((piece_id, value))

        if deletes:
            self._conn.executemany(
                "DELETE FROM avail WHERE id=?", [(p,) for p, _ in deletes]
            )
        if inserts:
            self._conn.executemany(
                "INSERT INTO avail (id, thickness) VALUES (?, ?)", inserts
            )
        for piece_id, thickness in deletes:
            self._summary_remove(piece_id, thickness)
        for piece_id, thickness in inserts:
            self._summary_add(piece_id, thickness)

    # -------------------------------------------------------------- reserve
    def reserve(self, token, low, high):
        """Reserve two available pieces whose thickness sums to ``[low, high)``.

        Returns the ascending pair of piece ids, or ``None`` when no pair is
        available.  Replaying the same token with the same bounds returns the
        recorded result (including ``None``); different bounds raise
        ``ValueError``.
        """
        self._ensure_open()
        if not _is_int(low) or not _is_int(high):
            raise TypeError("low and high must be ints")
        key = _token_key(token)

        with self._lock:
            self._ensure_open()
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._check_version()
                row = self._conn.execute(
                    "SELECT low, high, found, a, b, released FROM tokens "
                    "WHERE token=?",
                    (key,),
                ).fetchone()
                if row is not None:
                    prev_low, prev_high, found, a, b, released = row
                    if prev_low != low or prev_high != high:
                        raise ValueError(
                            "token %r already used with different bounds" % (token,)
                        )
                    if not released:
                        # Replay of a live order: hand back the recorded answer,
                        # including a recorded "not found".
                        self._conn.execute("COMMIT")
                        return Pair((a, b)) if found else None
                    if not found:
                        # A returned order that originally found nothing keeps
                        # its negative answer on replay; use a new token to
                        # search again after the inventory changes.
                        self._conn.execute("COMMIT")
                        return None
                    # Re-opening a returned order that did own a pair acquires
                    # a fresh pair, since the old one may have gone elsewhere.

                picked = self._find_pair(low, high)
                if picked is None:
                    if row is None:
                        self._conn.execute(
                            "INSERT INTO tokens "
                            "(token, low, high, found, a, b, released) "
                            "VALUES (?, ?, ?, 0, NULL, NULL, 0)",
                            (key, low, high),
                        )
                    else:
                        self._conn.execute(
                            "UPDATE tokens SET found=0, a=NULL, b=NULL, released=0 "
                            "WHERE token=?",
                            (key,),
                        )
                    self._conn.execute("COMMIT")
                    return None

                (ia, ta), (ib, tb) = picked
                self._conn.executemany("DELETE FROM avail WHERE id=?", [(ia,), (ib,)])
                self._conn.executemany(
                    "INSERT INTO held (id, thickness, token) VALUES (?, ?, ?)",
                    [(ia, ta, key), (ib, tb, key)],
                )
                if row is None:
                    self._conn.execute(
                        "INSERT INTO tokens "
                        "(token, low, high, found, a, b, released) "
                        "VALUES (?, ?, ?, 1, ?, ?, 0)",
                        (key, low, high, ia, ib),
                    )
                else:
                    self._conn.execute(
                        "UPDATE tokens SET found=1, a=?, b=?, released=0 "
                        "WHERE token=?",
                        (ia, ib, key),
                    )
                self._summary_remove(ia, ta)
                self._summary_remove(ib, tb)
                self._flush_summary()
                self._bump_version()
                self._conn.execute("COMMIT")
                return Pair((ia, ib))
            except BaseException:
                self._rollback_quiet()
                self._invalidate_cache()
                raise

    # --------------------------------------------------------------- lookup
    def lookup(self, token):
        """Read-only order lookup.  Unknown tokens raise ``KeyError``."""
        self._ensure_open()
        key = _token_key(token)
        with self._lock:
            self._ensure_open()
            row = self._conn.execute(
                "SELECT found, a, b FROM tokens WHERE token=?", (key,)
            ).fetchone()
        if row is None:
            raise KeyError(token)
        found, a, b = row
        return Pair((a, b)) if found else None

    def status(self, token):
        """Return ``"held"``, ``"released"`` or ``"empty"`` for a known token."""
        self._ensure_open()
        key = _token_key(token)
        with self._lock:
            self._ensure_open()
            row = self._conn.execute(
                "SELECT found, released FROM tokens WHERE token=?", (key,)
            ).fetchone()
        if row is None:
            raise KeyError(token)
        found, released = row
        if not found:
            return "empty"
        return "released" if released else "held"

    # -------------------------------------------------------------- release
    def release(self, token):
        """Release the pair held under ``token``; both pieces return together.

        Unknown tokens raise ``KeyError``.  Releasing an already released token
        is a no-op.
        """
        self._ensure_open()
        key = _token_key(token)
        with self._lock:
            self._ensure_open()
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._check_version()
                row = self._conn.execute(
                    "SELECT found, released FROM tokens WHERE token=?", (key,)
                ).fetchone()
                if row is None:
                    raise KeyError(token)
                found, released = row
                if released:
                    self._conn.execute("COMMIT")
                    return None
                changed = False
                if found:
                    held = self._conn.execute(
                        "SELECT id, thickness FROM held WHERE token=? ORDER BY id",
                        (key,),
                    ).fetchall()
                    if held:
                        self._conn.executemany(
                            "DELETE FROM held WHERE id=?", [(pid,) for pid, _ in held]
                        )
                        self._conn.executemany(
                            "INSERT INTO avail (id, thickness) VALUES (?, ?)", held
                        )
                        for piece_id, thickness in held:
                            self._summary_add(piece_id, thickness)
                        changed = True
                self._conn.execute(
                    "UPDATE tokens SET released=1 WHERE token=?", (key,)
                )
                if changed:
                    self._flush_summary()
                    self._bump_version()
                self._conn.execute("COMMIT")
                return None
            except BaseException:
                self._rollback_quiet()
                self._invalidate_cache()
                raise

    # -------------------------------------------------------------- compact
    def compact(self):
        """Defragment the database; interrupt-safe, data stays consistent."""
        self._ensure_open()
        with self._lock:
            self._ensure_open()
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            self._dirty.clear()
            self._need_ids.clear()
            self._conn.execute("VACUUM")
            self._conn.execute("PRAGMA optimize")
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    # ---------------------------------------------------------------- close
    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._rollback_quiet()
            except Exception:
                pass
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def open_store(path):
    """Open (creating if needed) a gauge-pair store rooted at *path*."""
    return Store(path)
