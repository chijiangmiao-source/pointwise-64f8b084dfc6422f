"""Crash worker: mutates a store forever so the parent can SIGKILL it."""

import random
import sys


def main():
    directory, mode, seed = sys.argv[1], sys.argv[2], int(sys.argv[3])
    from gauge_pair import open_store

    store = open_store(directory)
    rng = random.Random(seed)

    if mode == "apply":
        pid = 1_000_000 + seed * 100_000
        while True:
            try:
                store.apply(
                    {
                        pid: rng.randint(1, 4096),
                        pid + 1: rng.randint(1, 4096),
                        pid + 2: None,
                    }
                )
            except ValueError:
                pass
            pid += 3
    elif mode == "reserve":
        i = 0
        while True:
            low = rng.randint(0, 8000)
            store.reserve("crash-%d-%d" % (seed, i), low, low + rng.randint(1, 400))
            i += 1
    elif mode == "release":
        tokens = []
        i = 0
        while True:
            low = rng.randint(0, 8000)
            token = "rel-%d-%d" % (seed, i)
            if store.reserve(token, low, low + rng.randint(1, 400)):
                tokens.append(token)
            i += 1
            if len(tokens) > 10:
                store.release(tokens.pop(0))
    elif mode == "compact":
        while True:
            store.compact()


if __name__ == "__main__":
    main()
