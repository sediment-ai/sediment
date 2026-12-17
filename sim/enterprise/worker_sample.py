# SPDX-License-Identifier: AGPL-3.0-or-later
import json
from pathlib import Path
import psutil


def aggregate(path, offset):
    from array import array
    from math import ceil

    values = array("Q")
    responses = 0
    with path.open("rb") as f:
        if not 0 <= offset <= path.stat().st_size <= 128 * 1024**2:
            raise ValueError("worker log length")
        if offset:
            f.seek(offset - 1)
            if f.read(1) != b"\n":
                raise ValueError("worker log reset")
        while line := f.readline(24):
            if line == b"ack\n":
                responses += 1
            elif line.endswith(b"\n") and line[:-1].isdigit() and len(values) < 6000000:
                values.append(int(line))
            else:
                raise ValueError("invalid worker sample")
    n = len(values)
    ordered = sorted(values)
    ms = {"n": n}
    if n:
        ms.update(
            {
                f"p{p}": ordered[ceil(n * p / 100) - 1] / 1e6
                for p in (10, 50, 90, 95, 99)
            }
        )
        ms.update(
            total=sum(values) / 1e6,
            mean=sum(values) / n / 1e6,
            maximum=ordered[-1] / 1e6,
        )
    return dict(responses=responses, checkout_ms=ms, connections=0, cpu_s=0, rss=0)


if __name__ == "__main__":
    import sys

    offsets = json.load(sys.stdin) if "aggregate" in sys.argv else None
    rows = {}
    for file in Path().glob("ready-*"):
        pid = file.name.split("-")[1]
        process = psutil.Process(int(pid))
        rows[pid] = dict(
            cpu_s=sum(process.cpu_times()[:2]), rss=process.memory_info().rss
        )
    result = {"processes": rows, "offsets": {}}
    for file in Path().glob("worker-*"):
        pid = file.name.split("-")[1]
        if offsets is not None:
            peak = int(Path(f"checkout-peak-{pid}").read_text())
            if peak <= 0:
                raise ValueError("missing checkout peak")
            result.setdefault("workers", {})[pid] = dict(
                aggregate(file, offsets.get(pid, 0)), checkout_peak=peak
            )
        elif "final" in sys.argv:
            result.setdefault("logs", {})[pid] = file.read_text()
        else:
            result["offsets"][pid] = file.stat().st_size
    print(json.dumps(result))
