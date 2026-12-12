"""Functional tests for gauge_pair (no scale / subprocess tests here)."""

import random
import unittest

from gauge_pair import open_store
from gauge_pair.store import Pair


class BasicTests(unittest.TestCase):
    def setUp(self):
        import tempfile, shutil
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.store = open_store(self.dir)
        self.addCleanup(self.store.close)

    def test_empty_store_returns_none(self):
        self.assertIsNone(self.store.reserve("a", 1, 100))

    def test_single_piece_cannot_form_pair(self):
        self.store.apply({7: 50})
        self.assertIsNone(self.store.reserve("a", 100, 101))
        self.assertIsNone(self.store.reserve("b", 1, 1000))

    def test_two_pieces_of_same_thickness(self):
        self.store.apply({5: 7, 9: 7})
        self.assertEqual(self.store.reserve("a", 14, 15), [5, 9])
        self.assertIsNone(self.store.reserve("b", 14, 15))

    def test_half_open_range(self):
        self.store.apply({1: 10, 2: 20})
        self.assertIsNone(self.store.reserve("a", 31, 40))
        self.assertIsNone(self.store.reserve("b", 10, 30))
        self.assertEqual(self.store.reserve("c", 30, 31), [1, 2])
        self.store.release("c")
        self.assertEqual(self.store.reserve("d", 5, 100), [1, 2])

    def test_lowest_total_preferred(self):
        self.store.apply({1: 100, 2: 100, 3: 1, 4: 60, 5: 5})
        # sums >= 50: 1+60, 60+5, 1+100, ... lowest is 61 -> ids [3,4]
        self.assertEqual(self.store.reserve("a", 50, 300), [3, 4])

    def test_tie_break_lexicographic_ids(self):
        # three pieces of thickness 10 with ids 10, 2, 7 plus 99 holding 1
        self.store.apply({99: 1, 10: 10, 2: 10, 7: 10})
        # 1+10=11 beats 10+10=20
        self.assertEqual(self.store.reserve("a", 10, 30), [2, 99])
        # remaining equal-thickness pieces tie on total; smallest ids win
        self.assertEqual(self.store.reserve("b", 10, 30), [7, 10])
        self.assertIsNone(self.store.reserve("c", 10, 30))

    def test_tie_break_across_thicknesses(self):
        # two distinct ways to make 10; the smaller id pair must win even
        # though it lives on the larger thickness
        self.store.apply({50: 1, 60: 9, 40: 3, 20: 7})
        self.assertEqual(self.store.reserve("a", 10, 11), [20, 40])
        self.assertEqual(self.store.reserve("b", 10, 11), [50, 60])

    def test_replay_same_bounds_returns_same(self):
        self.store.apply({1: 10, 2: 20})
        first = self.store.reserve("t", 5, 100)
        self.assertEqual(self.store.reserve("t", 5, 100), first)
        self.assertEqual(self.store.lookup("t"), first)

    def test_replay_none_recorded(self):
        self.assertIsNone(self.store.reserve("t", 5, 100))
        self.assertIsNone(self.store.reserve("t", 5, 100))
        self.assertIsNone(self.store.lookup("t"))

    def test_replay_different_bounds_conflict(self):
        self.store.reserve("t", 5, 100)
        with self.assertRaises(ValueError):
            self.store.reserve("t", 6, 100)

    def test_unknown_token_lookup_keyerror(self):
        with self.assertRaises(KeyError):
            self.store.lookup("nope")

    def test_unknown_release_keyerror(self):
        with self.assertRaises(KeyError):
            self.store.release("nope")

    def test_release_returns_both(self):
        self.store.apply({1: 10, 2: 20})
        self.store.reserve("t", 30, 31)
        self.store.release("t")
        self.assertEqual(self.store.reserve("u", 30, 31), [1, 2])
        self.store.release("u")
        self.store.release("u")  # idempotent

    def test_held_piece_cannot_be_deleted(self):
        self.store.apply({1: 10, 2: 20, 3: 30, 4: 40})
        pair = self.store.reserve("t", 30, 31)
        with self.assertRaises(ValueError):
            self.store.apply({pair[0]: None})
        self.assertEqual(self.store.lookup("t"), pair)
        # the other pieces stay usable; the held ones do not come back
        self.assertEqual(self.store.reserve("u", 70, 71), [3, 4])

    def test_held_piece_cannot_be_retyped(self):
        self.store.apply({1: 10, 2: 20, 3: 30, 4: 50})
        self.store.reserve("t", 30, 31)
        with self.assertRaises(ValueError):
            self.store.apply({1: 11})
        with self.assertRaises(ValueError):
            self.store.apply({2: None})
        self.assertEqual(self.store.reserve("u", 80, 81), [3, 4])

    def test_held_piece_reassertion_is_noop(self):
        self.store.apply({1: 10, 2: 20})
        self.store.reserve("t", 30, 31)
        self.store.apply({1: 10})  # same value: harmless
        self.store.apply({2: 20})
        with self.assertRaises(ValueError):
            self.store.apply({1: 11})

    def test_apply_atomic_on_bad_value(self):
        self.store.apply({1: 10})
        with self.assertRaises(ValueError):
            self.store.apply({2: 20, 3: 0})
        self.store.apply({2: 20})
        self.assertEqual(self.store.reserve("t", 30, 31), [1, 2])

    def test_retype_piece(self):
        self.store.apply({1: 10, 2: 20})
        self.assertIsNone(self.store.reserve("a", 31, 32))
        self.store.apply({1: 15})
        self.assertEqual(self.store.reserve("b", 35, 36), [1, 2])

    def test_mixed_changes_same_batch(self):
        self.store.apply({1: 10, 2: 20, 3: 30})
        self.store.apply({1: None, 4: 5})
        self.assertIsNone(self.store.reserve("a", 10, 11))
        self.assertEqual(self.store.reserve("b", 25, 26), [2, 4])

    def test_apply_accepts_iterable_pairs(self):
        self.store.apply([(1, 10), (2, 20)])
        self.assertEqual(self.store.reserve("a", 30, 31), [1, 2])

    def test_token_types(self):
        self.store.apply({1: 10, 2: 20})
        self.assertEqual(self.store.reserve(1, 30, 31), [1, 2])
        self.assertEqual(self.store.lookup(1), [1, 2])
        with self.assertRaises(KeyError):
            self.store.lookup("1")  # distinct from integer token
        # a distinct string token is a brand new order
        self.assertIsNone(self.store.reserve("1", 1, 2))

    def test_pair_type(self):
        self.store.apply({1: 10, 2: 20})
        pair = self.store.reserve("a", 30, 31)
        self.assertIsInstance(pair, Pair)
        self.assertEqual(pair, [1, 2])
        self.assertEqual(pair, (1, 2))
        a, b = pair

    def test_greedy_pick_lowest_total(self):
        # 8 distinct pieces; repeatedly take the globally lowest available sum
        self.store.apply({1: 10, 2: 20, 3: 40, 4: 60, 5: 5, 6: 15, 7: 25, 8: 35})
        expected = [
            [5, 1],   # 15
            [6, 5],   # 20
            [2, 6],   # 35 ties 1+7=35 -> [1,2] smaller
            [1, 7],   # 35
            [3, 7],   # 65? ...
        ]
        # compute model-driven expectations instead of hand values
        pieces = {1: 10, 2: 20, 3: 40, 4: 60, 5: 5, 6: 15, 7: 25, 8: 35}
        for i in range(4):
            want = brute_force(pieces, 0, 1000)
            got = self.store.reserve("r%d" % i, 0, 1000)
            self.assertEqual(list(got), want, "pick %d" % i)
            pieces.pop(want[0])
            pieces.pop(want[1])

    def test_empty_changes(self):
        self.store.apply({})
        self.store.apply([])

    def test_negative_and_zero_thickness_rejected(self):
        for bad in (0, -5):
            with self.assertRaises(ValueError):
                self.store.apply({1: bad})
        with self.assertRaises(ValueError):
            self.store.apply({1: True})
        with self.assertRaises(TypeError):
            self.store.apply({"x": 5})

    def test_close_then_use_raises(self):
        self.store.close()
        with self.assertRaises(ValueError):
            self.store.reserve("a", 1, 2)
        with self.assertRaises(ValueError):
            self.store.lookup("a")


class PersistenceTests(unittest.TestCase):
    def test_reopen_preserves_state(self):
        import tempfile, shutil
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        s = open_store(d)
        s.apply({1: 10, 2: 20, 3: 30, 4: 40})
        pair = s.reserve("t1", 30, 31)
        s.apply({5: 50})
        s.close()

        s = open_store(d)
        self.assertEqual(s.lookup("t1"), pair)
        with self.assertRaises(KeyError):
            s.lookup("missing")
        self.assertIsNone(s.reserve("t2", 30, 31))
        self.assertEqual(s.reserve("t3", 70, 71), [3, 4])
        s.release("t1")
        self.assertEqual(s.reserve("t4", 30, 31), pair)
        s.close()
        s = open_store(d)
        self.assertEqual(s.lookup("t1"), pair)
        self.assertEqual(s.lookup("t4"), pair)
        s.close()

    def test_compact_keeps_data(self):
        import tempfile, shutil
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        s = open_store(d)
        s.apply({i: (i % 100) + 1 for i in range(1, 501)})
        p = s.reserve("t", 2, 3)
        held = set(p)
        s.apply({i: None for i in range(1, 251) if i not in held})
        s.compact()
        self.assertEqual(s.lookup("t"), p)
        s.close()
        s = open_store(d)
        self.assertEqual(s.lookup("t"), p)
        s.close()

    def test_unknown_token_keyerror_after_reopen(self):
        import tempfile, shutil
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        open_store(d).close()
        s = open_store(d)
        with self.assertRaises(KeyError):
            s.lookup("x")
        s.close()


class RandomisedModelTests(unittest.TestCase):
    """Compare reserve() against a brute-force model on random inventories."""

    def test_random_against_bruteforce(self):
        import tempfile, shutil
        rng = random.Random(2024)
        for round_no in range(25):
            d = tempfile.mkdtemp()
            try:
                store = open_store(d)
                pieces = {}
                orders = {}  # token -> ((id_a, id_b), (ta, tb))
                tokens = 0
                for step in range(80):
                    action = rng.random()
                    if action < 0.45:
                        changes = {}
                        for _ in range(rng.randint(1, 8)):
                            pid = rng.randint(1, 40)
                            value = None if rng.random() < 0.25 else rng.randint(1, 12)
                            changes[pid] = value
                        held_now = {
                            pid: thickness
                            for (_ids, vals) in orders.values()
                            for pid, thickness in zip(_ids, vals)
                        }
                        forbidden = [
                            pid for pid, value in changes.items()
                            if pid in held_now and value != held_now[pid]
                        ]
                        if forbidden:
                            with self.assertRaises(ValueError):
                                store.apply(changes)
                            continue
                        store.apply(changes)
                        for pid, val in changes.items():
                            if pid in held_now:
                                continue  # no-op reassertion
                            if val is None:
                                pieces.pop(pid, None)
                            else:
                                pieces[pid] = val
                        # verify the in-memory summary matches the DB view
                        check_summary(self, store, pieces)
                    elif action < 0.85:
                        low = rng.randint(0, 25)
                        high = low + rng.randint(1, 10)
                        tokens += 1
                        tok = "t%d" % tokens
                        expected = brute_force(pieces, low, high)
                        got = store.reserve(tok, low, high)
                        self.assertEqual(
                            list(got) if got else None,
                            expected,
                            "round %d step %d" % (round_no, step),
                        )
                        self.assertEqual(store.lookup(tok),
                                         list(expected) if expected else None)
                        if expected:
                            ids = tuple(expected)
                            vals = (pieces[ids[0]], pieces[ids[1]])
                            # remove both only after both were captured
                            for pid in ids:
                                pieces.pop(pid)
                            orders[tok] = (ids, vals)
                    else:
                        if orders:
                            tok = rng.choice(list(orders))
                            ids, vals = orders.pop(tok)
                            store.release(tok)
                            for pid, val in zip(ids, vals):
                                pieces[pid] = val
                            self.assertEqual(store.lookup(tok), list(ids))
                            check_summary(self, store, pieces)
                store.close()
            finally:
                shutil.rmtree(d, ignore_errors=True)


def check_summary(testcase, store, pieces):
    summary = {}
    for pid, value in pieces.items():
        summary.setdefault(value, []).append(pid)
    expected = {
        t: [len(ids), *sorted(ids)[:2]] for t, ids in summary.items()
    }
    for t, ids in summary.items():
        if len(ids) < 2:
            expected[t] = expected[t][:2]
    got = {t: list(v) for t, v in store._summary.items()}
    for t, value in expected.items():
        value = list(value) + [None] * (3 - len(value))
        testcase.assertEqual(got.get(t), value[:3], "thickness %d" % t)
    testcase.assertEqual(set(got), set(expected))
    want_items = []
    for thickness in sorted(summary):
        want_items.append(thickness)
        if len(summary[thickness]) >= 2:
            want_items.append(thickness)
    testcase.assertEqual(store._items, want_items)
    testcase.assertEqual(store._names, sorted(summary))


def brute_force(pieces, low, high):
    ids = sorted(pieces)
    best = None
    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            total = pieces[ids[i]] + pieces[ids[j]]
            if low <= total < high:
                key = (total, ids[i], ids[j])
                if best is None or key < best:
                    best = key
    if best is None:
        return None
    return [best[1], best[2]]


if __name__ == "__main__":
    unittest.main()
