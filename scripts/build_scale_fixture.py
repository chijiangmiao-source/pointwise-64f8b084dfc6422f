"""Build the 600k-piece / 4096-thickness fixture used by the scale tests.

Run as a subprocess with ``PYTHONPATH`` pointing at the repository root.
Writes into the directory given as ``sys.argv[1]``.

The inventory is awkward on purpose:

* 4096 distinct thicknesses: all of ``1..4095`` plus ``100000``.
* 600000 pieces: one each of thickness ``1..4095``, and 595905 pieces of
  thickness ``100000`` (ids ``2000000..``).
* For the target range ``[100000, 100002)`` roughly six hundred thousand pieces
  have a thickness inside the range, yet the *only* thickness pair whose sum
  lands in the range is ``1 + 100000 = 100001``.  A naive piece-by-piece scan
  would be hopeless; the summary-based search answers immediately.
"""

import sys

sys.path.insert(0, __file__.rsplit("/scripts/", 1)[0])

SINGLES = 4095
BULK_THICKNESS = 100_000
BULK_COUNT = 595_905
BULK_BASE_ID = 2_000_000
TARGET_LOW = 100_000
TARGET_HIGH = 100_002
TARGET_PAIR = [1, BULK_BASE_ID]


def main():
    directory = sys.argv[1]
    from gauge_pair import open_store

    store = open_store(directory)
    store.apply(((i, i) for i in range(1, SINGLES + 1)))
    store.apply(
        ((BULK_BASE_ID + i, BULK_THICKNESS) for i in range(BULK_COUNT))
    )
    store.close()


if __name__ == "__main__":
    main()
