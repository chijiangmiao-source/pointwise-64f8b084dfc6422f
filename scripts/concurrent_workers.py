"""Two independent workstations reserving concurrently from one store.

Besides checking that no piece is handed out twice, this replays the orders in
their commit order against a model of the initial inventory and asserts that
each workstation received the optimal still-available pair at its turn.
"""

import bisect
import multiprocessing as mp
import random
import sys

sys.path.insert(0, __file__.rsplit("/scripts/", 1)[0])


def worker(directory, seed, count, out):
    from gauge_pair import open_store

    store = open_store(directory)
    rng = random.Random(seed)
    found = []
    for i in range(count):
        low = rng.randint(0, 6000)
        high = low + rng.randint(1, 300)
        token = "w%d-%d" % (seed, i)
        pair = store.reserve(token, low, high)
        found.append((token, tuple(pair) if pair else None))
    store.close()
    out.put(found)


class Model:
    """Independent summary model: thickness -> sorted list of available ids."""

    def __init__(self, pieces):
        self.ids_by_thickness = {}
        for pid, thickness in pieces.items():
            self.ids_by_thickness.setdefault(thickness, []).append(pid)
        for ids in self.ids_by_thickness.values():
            ids.sort()

    def _multiset(self):
        items = []
        for thickness in sorted(self.ids_by_thickness):
            ids = self.ids_by_thickness[thickness]
            if not ids:
                continue
            items.append(thickness)
            if len(ids) >= 2:
                items.append(thickness)
        return items

    def optimal(self, low, high):
        items = self._multiset()
        if len(items) < 2:
            return None
        i, j = 0, len(items) - 1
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
        names = sorted(t for t, ids in self.ids_by_thickness.items() if ids)
        best = None
        for a in names:
            if a > best_total // 2:
                break
            ids_a = self.ids_by_thickness[a]
            b = best_total - a
            ids_b = self.ids_by_thickness.get(b)
            if not ids_b:
                continue
            if a == b:
                if len(ids_a) < 2:
                    continue
                candidate = (ids_a[0], ids_a[1])
            else:
                lo, hi = ids_a[0], ids_b[0]
                candidate = (lo, hi) if lo < hi else (hi, lo)
            if best is None or candidate < best:
                best = candidate
        return best

    def take(self, pair):
        for pid in pair:
            for ids in self.ids_by_thickness.values():
                pos = bisect.bisect_left(ids, pid)
                if pos < len(ids) and ids[pos] == pid:
                    ids.pop(pos)
                    break


def main():
    directory = sys.argv[1]
    each = int(sys.argv[2]) if len(sys.argv) > 2 else 200

    from gauge_pair import open_store

    probe = open_store(directory)
    initial = dict(probe._conn.execute("SELECT id, thickness FROM avail"))
    probe.close()

    ctx = mp.get_context("fork")
    queue = ctx.Queue()
    procs = [
        ctx.Process(target=worker, args=(directory, seed, each, queue))
        for seed in (1, 2)
    ]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join()
    results = []
    for _ in procs:
        results.extend(queue.get())

    store = open_store(directory)
    problems = []
    owners = {}
    for token, pair in results:
        if pair is None:
            continue
        for pid in pair:
            if pid in owners:
                problems.append(("piece %d in two orders" % pid, owners[pid], token))
            owners[pid] = token

    held = {pid for (pid,) in store._conn.execute("SELECT id FROM held")}
    avail = {pid for (pid,) in store._conn.execute("SELECT id FROM avail")}
    for token, pair in results:
        recorded = store.lookup(token)
        if (tuple(recorded) if recorded else None) != pair:
            problems.append(("lookup differs", token, pair, recorded))
        if pair is not None:
            for pid in pair:
                if pid not in held:
                    problems.append(("piece not held", token, pid))
                if pid in avail:
                    problems.append(("piece still available", token, pid))

    rows = store._conn.execute(
        "SELECT rowid, token, low, high, found, a, b FROM tokens ORDER BY rowid"
    ).fetchall()
    model = Model(initial)
    replay_mismatch = 0
    for _rowid, token, low, high, found, a, b in rows:
        want = model.optimal(low, high)
        got = (a, b) if found else None
        if want != got:
            replay_mismatch += 1
            if replay_mismatch <= 3:
                problems.append(("not optimal at turn", token, low, high, want, got))
        if want is not None:
            model.take(want)
    store.close()

    print(
        "orders=%d found=%d distinct_pieces=%d replay_mismatch=%d problems=%s"
        % (len(results), len(owners), len(set(owners)), replay_mismatch, problems[:3])
    )
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
