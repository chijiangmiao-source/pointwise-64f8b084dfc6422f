"""Cold-start measurement helper (run as a subprocess by the tests).

Prints one JSON line describing the cold reserve result and the process I/O
and peak-RSS counters.  ``PYTHONPATH`` must point at the repository root.
"""

import json
import os
import sys


def io_counters():
    out = {}
    with open("/proc/self/io", "r", encoding="ascii") as handle:
        for line in handle:
            key, value = line.split(":")
            out[key.strip()] = int(value.strip())
    return out


def peak_rss_kib():
    with open("/proc/self/status", "r", encoding="ascii") as handle:
        for line in handle:
            if line.startswith("VmHWM:"):
                return int(line.split()[1])
    return -1


def drop_cache(path):
    """Ask the kernel to forget this file's pages, so reads hit storage."""
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)
    except (AttributeError, OSError):
        pass


def main():
    directory = sys.argv[1]
    low = int(sys.argv[2])
    high = int(sys.argv[3])
    token = sys.argv[4] if len(sys.argv) > 4 else "cold"
    db = os.path.join(directory, "gauge_pair.sqlite3")
    drop_cache(db)

    from gauge_pair import open_store  # noqa: E402  (measured after import)

    before = io_counters()
    before_rss = peak_rss_kib()
    store = open_store(directory)
    pair = store.reserve(token, low, high)
    after = io_counters()
    result = {
        "pair": list(pair) if pair else None,
        "rchar": after.get("rchar", 0) - before.get("rchar", 0),
        "read_bytes": after.get("read_bytes", 0) - before.get("read_bytes", 0),
        "syscr": after.get("syscr", 0) - before.get("syscr", 0),
        "peak_rss_kib": peak_rss_kib(),
        "rss_before_kib": before_rss,
    }
    store.close()
    print(json.dumps(result))


if __name__ == "__main__":
    main()
