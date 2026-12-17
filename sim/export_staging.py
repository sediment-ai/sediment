# SPDX-License-Identifier: AGPL-3.0-or-later
"""Run sim.capacity with a separate publication and offline replay probe."""

import hashlib
import time
from unittest.mock import patch
from sediment_export import derived_bundle as db
from sediment_export import bounded_training as training
from sim import capacity


def measure(store, root):
    report = {}
    stage = root / "stage"

    def files(label, parent):
        stats = [p for p in parent.rglob("*") if p.is_file()]
        report[label] = {
            p.name: p.stat().st_size for p in stats if p.suffix in {".jsonl", ".json"}
        }
        report[label + "_allocated"] = sum(p.stat().st_blocks * 512 for p in stats)

    def project(bundle, label):
        start = time.perf_counter()
        with training.project_training_bundle(
            bundle, objective="dpo", temporary_parent=stage
        ) as result:
            files(label, stage)
            digest = hashlib.sha256()
            for row in result.rows:
                digest.update(db.canonical_json_bytes([row.split, row.body]) + b"\n")
            report[label + "_sha256"] = digest.hexdigest()
        report[label + "_s"] = time.perf_counter() - start

    start = time.perf_counter()
    with db.build_derived_bundle_context(
        store,
        capacity.MirrorManager(str(root / "mirrors")),
        capacity.ORG,
        scope=db.DerivationScope(
            since=capacity.START, until=capacity.START + capacity.timedelta(days=1)
        ),
        temporary_parent=stage,
    ) as bundle:
        report["build_s"] = time.perf_counter() - start
        project(bundle, "online")
        start = time.perf_counter()
        dest = db.write_derived_bundle(bundle, root / "published")
        report["publish_s"] = time.perf_counter() - start
        files("published", dest)
        report["manifest_sha256"] = hashlib.sha256(
            (dest / "manifest.json").read_bytes()
        ).hexdigest()
    start = time.perf_counter()
    with db.open_derived_bundle(dest, temporary_parent=stage) as opened:
        report["open_s"] = time.perf_counter() - start
        project(opened, "offline")
    assert report["online_sha256"] == report["offline_sha256"]
    return report


def main():
    original = capacity.operations
    count = 0

    def measured(store, first, calls, root, *args, **kwargs):
        nonlocal count
        result = original(store, first, calls, root, *args, **kwargs)
        count += 1
        if count == 3:
            result["export"]["replay"] = measure(store, root)
        return result

    with patch.object(capacity, "operations", measured):
        capacity.main()


if __name__ == "__main__":
    main()
