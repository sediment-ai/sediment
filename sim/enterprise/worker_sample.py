# SPDX-License-Identifier: AGPL-3.0-or-later
import json
from pathlib import Path
import psutil

if __name__ == "__main__":
    import sys

    rows = {}
    for file in Path().glob("ready-*"):
        pid = file.name.split("-")[1]
        process = psutil.Process(int(pid))
        rows[pid] = dict(
            cpu_s=sum(process.cpu_times()[:2]), rss=process.memory_info().rss
        )
    result = {"processes": rows, "acks": {}}
    for file in Path().glob("worker-*"):
        pid = file.name.split("-")[1]
        if "final" in sys.argv:
            result.setdefault("logs", {})[pid] = file.read_text()
        else:
            result["acks"][pid] = file.read_bytes().count(b"ack\n")
    print(json.dumps(result))
