# SPDX-License-Identifier: AGPL-3.0-or-later
"""Screen identical redacted bytes before paying for physical populations."""

import hashlib
import json
import random
import resource
import sys
import time
from collections import Counter
from itertools import groupby
from pathlib import Path

import zstandard as zstd
from sediment_core.redaction import redact_fact
from sediment_core.store import _serialize

from .capacity_storage import FIELDS, MIB
from .inference_storage import PROFILES, fixture, join_fields


def records(profile):
    for fact in fixture(profile):
        call, _ = redact_fact(fact)
        data = call.model_dump()
        yield (
            (call.org_id, call.session_id, call.observed_at, call.inference_call_id),
            tuple(_serialize(data[f]).encode() for f in FIELDS),
        )


def blocks(rows, target, order):
    rng = random.Random(525)
    for _, group in groupby(rows, key=lambda r: r[0][: 1 if order == "org" else 2]):
        items = list(group)
        if order != "ordered":
            rng.shuffle(items)
        batch = []
        size = 0
        for _, value in items:
            if batch and size + len(value) > target:
                yield batch
                batch = []
                size = 0
            batch.append(value)
            size += len(value)
        if batch:
            yield batch


def trial(rows, target, order, log):
    params = zstd.ZstdCompressionParameters.from_level(
        3, window_log=log, write_checksum=1
    )
    encoder = zstd.ZstdCompressor(compression_params=params)
    decoder = zstd.ZstdDecompressor()
    counts = Counter()
    windows = Counter()
    occupancy = Counter()
    for batch in blocks(rows, target, order):
        data = b"".join(batch)
        start = time.thread_time_ns()
        frame = encoder.compress(data)
        mid = time.thread_time_ns()
        restored = decoder.decompress(frame)
        end = time.thread_time_ns()
        info = zstd.get_frame_parameters(frame)
        if restored != data or info.content_size != len(data):
            raise ValueError("codec mismatch")
        counts.update(
            logical=len(data),
            compressed=len(frame),
            encode_ns=mid - start,
            decode_ns=end - mid,
            frames=1,
        )
        counts["largest"] = max(len(data), counts["largest"])
        windows[info.window_size] += 1
        occupancy[len(batch)] += 1
    return dict(
        counts,
        windows=windows,
        records=occupancy,
        encoder=encoder.memory_size(),
        decoder=decoder.memory_size(),
        rss=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
    )


def screen(profile):
    rows = sorted(records(profile))
    digest = hashlib.sha256()
    for key, fields in sorted(rows, key=lambda r: r[0][-1]):
        digest.update(key[-1].encode())
        for v in fields:
            digest.update(len(v).to_bytes(8, "big") + v)
    result = dict(
        sha256=digest.hexdigest(), calls=len(rows), dimensions=PROFILES[profile]
    )
    for name, indices in dict(
        F=(0, 1, 2), G=(0, 2), input=(0,), raw=(2,), output=(1,)
    ).items():
        values = [
            (k, join_fields([v[i] if i in indices else b"" for i in range(3)]))
            for k, v in rows
        ]
        result[name] = {}
        for kib in [0, 256, 1024, 4096, 16384] if name != "output" else [0]:
            for order in (
                ["ordered", "shuffle", "org"] if kib and name == "G" else ["ordered"]
            ):
                for log in (
                    [18, 21, 24] if name == "G" and kib in (4096, 16384) else [21]
                ):
                    result[name][f"{kib}/{order}/{log}"] = trial(
                        values, kib * MIB // 1024, order, log
                    )
    outputs = [v[1] for _, v in rows]
    codec = zstd.ZstdCompressor(level=3, write_checksum=True)
    result["outputs"] = {
        n: sum(len(x) if len(x) < n else len(codec.compress(x)) for x in outputs)
        for n in (0, 128, 512, 2**32)
    }
    return result


if __name__ == "__main__":
    with Path(sys.argv[1]).open("x") as out:
        json.dump({profile: screen(profile) for profile in PROFILES}, out)
