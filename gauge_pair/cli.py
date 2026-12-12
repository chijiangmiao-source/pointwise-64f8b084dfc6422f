"""Command line demo / self-check for the gauge-pair store.

Usage:
    python3 -m gauge_pair.cli demo      # end-to-end walkthrough
    python3 -m gauge_pair.cli crash     # kill-and-reopen consistency demo
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import random
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SINGLES = 4095
BULK_THICKNESS = 100_000
BULK_COUNT = 595_905
BULK_BASE_ID = 2_000_000
TARGET_LOW = 100_000
TARGET_HIGH = 100_002
TARGET_PAIR = [1, BULK_BASE_ID]


# --------------------------------------------------------------- demo parts
def demo_basics():
    print("== 基本流程 ==")
    with tempfile.TemporaryDirectory() as tmp:
        from .store import open_store

        store = open_store(tmp)
        store.apply({10: 1, 20: 2, 30: 3, 40: 4, 50: 5, 60: 5})
        print("登记 6 片，厚度 1..5")
        first = store.reserve("order-1", 7, 8)
        print("领取 order-1 [7,8):", first)
        second = store.reserve("order-2", 7, 8)
        print("领取 order-2 [7,8):", second)
        third = store.reserve("order-3", 7, 8)
        print("领取 order-3 [7,8):", third)
        print("查单 order-1:", store.lookup("order-1"))
        print("同号同参复领 order-1:", store.reserve("order-1", 7, 8))
        try:
            store.reserve("order-1", 8, 9)
        except ValueError as exc:
            print("同号改参 ->", type(exc).__name__, exc)
        try:
            store.apply({first[0]: None})
        except ValueError as exc:
            print("删除被占用片 ->", type(exc).__name__, exc)
        store.release("order-1")
        print("归还 order-1，状态:", store.status("order-1"))
        store.close()
        store = open_store(tmp)
        print("冷开后查单 order-2:", store.lookup("order-2"))
        print("冷开后查单 order-3:", store.lookup("order-3"))
        store.close()


def demo_scale_cold():
    print("\n== 60 万片 / 4096 种厚度的冷开最优配对 ==")
    build_script = os.path.join(ROOT, "scripts", "build_scale_fixture.py")
    measure_script = os.path.join(ROOT, "scripts", "measure_cold.py")
    if not (os.path.exists(build_script) and os.path.exists(measure_script)):
        print("缺少 scripts/ 下的规模工具，跳过")
        return
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ)
        env["PYTHONPATH"] = ROOT + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )
        start = time.time()
        built = subprocess.run(
            [sys.executable, "-B", build_script, tmp], env=env,
            capture_output=True, text=True,
        )
        if built.returncode != 0:
            raise RuntimeError(built.stderr)
        print("建库耗时 %.2fs" % (time.time() - start))

        db = os.path.join(tmp, "gauge_pair.sqlite3")
        conn = sqlite3.connect(db)
        total = conn.execute("SELECT SUM(cnt) FROM summary").fetchone()[0]
        kinds = conn.execute("SELECT COUNT(*) FROM summary").fetchone()[0]
        inside = conn.execute(
            "SELECT COALESCE(SUM(cnt),0) FROM summary "
            "WHERE thickness >= ? AND thickness < ?",
            (TARGET_LOW, TARGET_HIGH),
        ).fetchone()[0]
        conn.close()

        # Measure in a fresh process so the numbers are a true cold start.
        measured = subprocess.run(
            [sys.executable, "-B", measure_script, tmp,
             str(TARGET_LOW), str(TARGET_HIGH), "cold"],
            env=env, capture_output=True, text=True,
        )
        if measured.returncode != 0:
            raise RuntimeError(measured.stderr)
        info = json.loads(measured.stdout.strip().splitlines()[-1])
        pair = info["pair"]
        read_bytes = info["read_bytes"]
        rchar = info["rchar"]
        rss = info["peak_rss_kib"]
        print("库存 %d 片, %d 种厚度" % (total, kinds))
        print(
            "目标区间 [%d,%d) 内有 %d 片，唯一有效厚度对只有 1+100000"
            % (TARGET_LOW, TARGET_HIGH, inside)
        )
        print("冷开一次领取结果:", pair)
        print(
            "实际读盘 %d 字节 (%.0f KiB), 进程读 %d 字节, 峰值 RSS %.1f MiB"
            % (read_bytes, read_bytes / 1024, rchar, rss / 1024)
        )
        assert pair == TARGET_PAIR, pair
        assert read_bytes < 2 * 1024 * 1024, read_bytes
        assert rss < 96 * 1024, rss
        print("满足 <=2 MiB 读盘、<=96 MiB 峰值 RSS")


def _reserve_worker(directory, seed, count, queue):
    from .store import open_store

    store = open_store(directory)
    rng = random.Random(seed)
    found = []
    for i in range(count):
        low = rng.randint(0, 9000)
        high = low + rng.randint(1, 200)
        token = "w%d-%d" % (seed, i)
        pair = store.reserve(token, low, high)
        found.append((token, tuple(pair) if pair else None))
    store.close()
    queue.put(found)


def demo_concurrency():
    print("\n== 两个独立工位并发领取 ==")
    with tempfile.TemporaryDirectory() as tmp:
        from .store import open_store

        seed = open_store(tmp)
        seed.apply(((i, (i % 900) + 1) for i in range(1, 60001)))
        seed.close()
        ctx = mp.get_context("fork")
        queue = ctx.Queue()
        procs = [
            ctx.Process(target=_reserve_worker, args=(tmp, 1, 300, queue)),
            ctx.Process(target=_reserve_worker, args=(tmp, 2, 300, queue)),
        ]
        for proc in procs:
            proc.start()
        for proc in procs:
            proc.join()
        results = []
        for _ in procs:
            results.extend(queue.get())
        used = {}
        duplicated = []
        for token, pair in results:
            if pair is None:
                continue
            for pid in pair:
                if pid in used:
                    duplicated.append((pid, used[pid], token))
                used[pid] = token
        store = open_store(tmp)
        held_ids = {pid for (pid,) in store._conn.execute("SELECT id FROM held")}
        avail_ids = {pid for (pid,) in store._conn.execute("SELECT id FROM avail")}
        inconsistent = 0
        for token, pair in results:
            recorded = store.lookup(token)
            if (tuple(recorded) if recorded else None) != pair:
                inconsistent += 1
            if pair is not None:
                for pid in pair:
                    if pid not in held_ids or pid in avail_ids:
                        inconsistent += 1
        store.close()
        print("两个工位共 %d 单，成功 %d 单，占用 %d 片（互不重叠）"
              % (len(results), len(used), len(used)))
        print("重复占用:", duplicated[:3] or "无")
        print("查单与占用不符:", inconsistent)
        assert not duplicated and inconsistent == 0


def demo_crash():
    print("\n== 强停后重开 ==")
    with tempfile.TemporaryDirectory() as tmp:
        from .store import open_store

        seed = open_store(tmp)
        seed.apply(((pid, (pid % 900) + 1) for pid in range(1, 120001)))
        seed.close()

        code = (
            "import sys\n"
            "from gauge_pair import open_store\n"
            "s = open_store(sys.argv[1])\n"
            "i = 0\n"
            "while True:\n"
            "    low = 100 + (i * 37) % 400\n"
            "    s.reserve('k%d' % i, low, low + 300)\n"
            "    i += 1\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = ROOT + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )
        proc = subprocess.Popen([sys.executable, "-B", "-c", code, tmp], env=env)
        time.sleep(0.7)
        proc.send_signal(signal.SIGKILL)
        proc.wait()
        print("写入进程被 SIGKILL 打断后重开同一目录")
        store = open_store(tmp)
        conn = store._conn
        held = conn.execute("SELECT COUNT(*) FROM held").fetchone()[0]
        live = conn.execute(
            "SELECT COUNT(*) FROM tokens WHERE found=1 AND released=0"
        ).fetchone()[0]
        avail = conn.execute("SELECT COUNT(*) FROM avail").fetchone()[0]
        print("可用 %d 片, 被占 %d 片, 未归还单 %d 个" % (avail, held, live))
        assert held == 2 * live, (held, live)
        for token, a, b in conn.execute(
            "SELECT token, a, b FROM tokens WHERE found=1 AND released=0"
        ):
            rows = conn.execute(
                "SELECT id FROM held WHERE token=? ORDER BY id", (token,)
            ).fetchall()
            assert [r[0] for r in rows] == [a, b], token
        store.close()
        print("核对通过：每个未归还单恰好持有它记录的两片")


def demo():
    demo_basics()
    demo_scale_cold()
    demo_concurrency()
    demo_crash()
    print("\n全部演示通过")
    return 0


def crash():
    demo_crash()
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="gauge_pair")
    parser.add_argument("command", choices=["demo", "crash"])
    args = parser.parse_args(argv)
    if args.command == "demo":
        return demo()
    return crash()


if __name__ == "__main__":
    raise SystemExit(main())
