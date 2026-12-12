"""Scale, cold-start, concurrency and crash-durability tests.

These exercise the requirement profile: 600k pieces, 4096 thicknesses, 50k
mutations, a cold best-pair lookup under 2 MiB of file reads and 96 MiB RSS,
two workstations reserving concurrently, and SIGKILL recovery.

Set ``GAUGE_PAIR_SCALE=0`` to skip the slow fixtures.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")
MEASURE = os.path.join(SCRIPTS, "measure_cold.py")
BUILD = os.path.join(SCRIPTS, "build_scale_fixture.py")
CRASH = os.path.join(SCRIPTS, "crash_worker.py")
CONCURRENT = os.path.join(SCRIPTS, "concurrent_workers.py")

sys.path.insert(0, ROOT)

from gauge_pair import open_store  # noqa: E402

SCALE = os.environ.get("GAUGE_PAIR_SCALE", "1") != "0"
ENV = dict(os.environ)
ENV["PYTHONPATH"] = ROOT + (
    os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else ""
)


def run(args, timeout=600):
    return subprocess.run(
        [sys.executable, "-B"] + args,
        cwd=ROOT,
        env=ENV,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


@unittest.skipUnless(SCALE, "scale tests disabled")
class ScaleFixture:
    _dir = None
    _copies = {}

    @classmethod
    def get(cls):
        if cls._dir is None:
            cls._dir = tempfile.mkdtemp(prefix="gauge-scale-")
            result = run([BUILD, cls._dir])
            if result.returncode != 0:
                raise RuntimeError(result.stderr)
        return cls._dir

    @classmethod
    def get_token_dir(cls, name):
        """A private copy of the fixture so each test starts untouched."""
        if name in cls._copies:
            return cls._copies[name]
        target = tempfile.mkdtemp(prefix="gauge-scale-%s-" % name)
        db = os.path.join(cls.get(), "gauge_pair.sqlite3")
        shutil.copyfile(db, os.path.join(target, "gauge_pair.sqlite3"))
        cls._copies[name] = target
        return target

    @classmethod
    def cleanup(cls):
        if cls._dir is not None:
            shutil.rmtree(cls._dir, ignore_errors=True)
            cls._dir = None
        for path in cls._copies.values():
            shutil.rmtree(path, ignore_errors=True)
        cls._copies.clear()


class ColdReadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if SCALE:
            ScaleFixture.get()

    @classmethod
    def tearDownClass(cls):
        if SCALE:
            ScaleFixture.cleanup()

    @unittest.skipUnless(SCALE, "scale tests disabled")
    def test_cold_lookup_reads_under_2mib_and_rss_under_96mib(self):
        directory = ScaleFixture.get_token_dir("cold_target")
        result = run([MEASURE, directory, "100000", "100002", "cold"])
        self.assertEqual(result.returncode, 0, result.stderr)
        info = json.loads(result.stdout.strip().splitlines()[-1])
        # Roughly 596k pieces have a thickness inside [100000,100002) but the
        # only valid thickness pair is 1 + 100000; the smallest ids realise it.
        self.assertEqual(info["pair"], [1, 2_000_000])
        # The read volume that actually comes back from storage must stay
        # under 2 MiB.  rchar counts every byte pulled through read().
        self.assertLess(info["read_bytes"], 2 * 1024 * 1024)
        self.assertLess(info["rchar"], 2 * 1024 * 1024)
        self.assertLess(info["peak_rss_kib"], 96 * 1024)

    @unittest.skipUnless(SCALE, "scale tests disabled")
    def test_cold_lookup_of_ordinary_range(self):
        directory = ScaleFixture.get_token_dir("cold_ordinary")
        result = run([MEASURE, directory, "5000", "5100", "cold2"])
        info = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertIsNotNone(info["pair"])
        self.assertLess(info["read_bytes"], 2 * 1024 * 1024)
        self.assertLess(info["peak_rss_kib"], 96 * 1024)


class MutationLoadTests(unittest.TestCase):
    @unittest.skipUnless(SCALE, "scale tests disabled")
    def test_fifty_thousand_mixed_operations(self):
        directory = tempfile.mkdtemp(prefix="gauge-load-")
        try:
            build = run([BUILD, directory])
            self.assertEqual(build.returncode, 0, build.stderr)
            code = (
                "import random, sys\n"
                "from gauge_pair import open_store\n"
                "s = open_store(sys.argv[1]); rng = random.Random(9)\n"
                "tokens = []; t0 = __import__('time').time()\n"
                "for i in range(50000):\n"
                "    r = rng.random()\n"
                "    if r < 0.4:\n"
                "        try: s.apply({rng.randint(1,600000): rng.randint(1,4096)})\n"
                "        except ValueError: pass\n"
                "    elif r < 0.7:\n"
                "        try: s.apply({rng.randint(1,600000): None})\n"
                "        except ValueError: pass\n"
                "    elif r < 0.9:\n"
                "        t = rng.randint(0,8000); tok = 'x%d' % i\n"
                "        s.reserve(tok, t, t + rng.randint(1,500)); tokens.append(tok)\n"
                "    else:\n"
                "        if tokens: s.release(tokens.pop())\n"
                "print('elapsed', __import__('time').time() - t0)\n"
                "s.close()\n"
            )
            result = subprocess.run(
                [sys.executable, "-B", "-c", code, directory],
                cwd=ROOT, env=ENV, capture_output=True, text=True, timeout=600,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
        finally:
            shutil.rmtree(directory, ignore_errors=True)


class ConcurrencyTests(unittest.TestCase):
    @unittest.skipUnless(SCALE, "scale tests disabled")
    def test_two_workstations_get_disjoint_optimal_pairs(self):
        directory = tempfile.mkdtemp(prefix="gauge-conc-")
        try:
            build = run([BUILD, directory])
            self.assertEqual(build.returncode, 0, build.stderr)
            result = run([CONCURRENT, directory, "250"])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("problems=[]", result.stdout)
        finally:
            shutil.rmtree(directory, ignore_errors=True)


class InterruptTests(unittest.TestCase):
    @unittest.skipUnless(SCALE, "scale tests disabled")
    def test_sigkill_then_reopen_keeps_ownership_consistent(self):
        directory = tempfile.mkdtemp(prefix="gauge-crash-")
        try:
            build = run([BUILD, directory])
            self.assertEqual(build.returncode, 0, build.stderr)
            for mode, delay in (
                ("reserve", 0.6),
                ("apply", 0.7),
                ("release", 0.8),
                ("compact", 0.9),
            ):
                proc = subprocess.Popen(
                    [sys.executable, "-B", CRASH, directory, mode, "5"],
                    cwd=ROOT, env=ENV,
                )
                time.sleep(delay)
                proc.send_signal(signal.SIGKILL)
                proc.wait()
                self.verify_consistency(directory, "%s kill" % mode)
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    def verify_consistency(self, directory, label):
        from gauge_pair import open_store

        store = open_store(directory)
        conn = store._conn
        avail = dict(conn.execute("SELECT id, thickness FROM avail"))
        held = dict(conn.execute("SELECT id, thickness FROM held"))
        self.assertFalse(set(avail) & set(held), label)
        summary = {
            t: (c, i1, i2) for t, c, i1, i2 in conn.execute("SELECT * FROM summary")
        }
        expected = {}
        for pid, thickness in avail.items():
            expected.setdefault(thickness, []).append(pid)
        self.assertEqual(set(summary), set(expected), label)
        for thickness, ids in expected.items():
            ids.sort()
            count, id1, id2 = summary[thickness]
            self.assertEqual(count, len(ids), label)
            self.assertEqual(id1, ids[0], label)
            self.assertEqual(id2, ids[1] if len(ids) > 1 else None, label)
        live = {
            token: (a, b)
            for token, a, b in conn.execute(
                "SELECT token, a, b FROM tokens WHERE found=1 AND released=0"
            )
        }
        for token, (a, b) in live.items():
            self.assertEqual(
                conn.execute(
                    "SELECT id FROM held WHERE token=? ORDER BY id", (token,)
                ).fetchall(),
                [(a,), (b,)],
                "%s: order %s ownership" % (label, token),
            )
        held_count = conn.execute("SELECT COUNT(*) FROM held").fetchone()[0]
        self.assertEqual(held_count, 2 * len(live), label)
        store.close()


if __name__ == "__main__":
    unittest.main()
