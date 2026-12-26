# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fixed weekly controls outside incoming traffic's observation window."""

import hashlib
import time
from datetime import timedelta
from tempfile import TemporaryDirectory
from pathlib import Path

from sediment_derive.mirror import MirrorManager
from sediment_export import derived_bundle as db
from sediment_export.bounded_training import project_training_bundle
from sediment_export.operational_scope import OperationalReportScope
from sediment_export.outcome_report import generate_operational_model_report

from sim.capacity_capture import ORG, expected
from sim.capacity_storage import history, ci_history
from sim.capacity_workload import START, payloads, proposal
from sim.reliability.cluster import require
from sim.reliability.load import developer

END = START + timedelta(days=7)


def week_time(week, turn):
    return START - timedelta(weeks=week) + timedelta(seconds=turn)


def retained(a, book):
    selected = {
        f.inference_call_id
        for f in book.calls.values()
        if f.session_id == book.first.session_id
    }
    for f in history(a.metadata):
        require(book.store.store_inference_call(f), "metadata duplicate")
    if not a.weeks:
        return selected
    require(a.turns >= 10, "ten seed calls required")
    for week in range(a.weeks):
        for lane in range(a.weekly):
            s = 1000000 + week * a.weekly + lane if week or lane else 0
            for t, p in enumerate(
                payloads(s, a.turns, a.seed, size=a.size, developers=a.engineers)
                if s
                else payloads(0, a.turns)
            ):
                if not s and t < 10:
                    continue
                f = expected(p, s, t).model_copy(
                    update=dict(
                        observed_at=week_time(week, t), captured_at=week_time(week, t)
                    )
                )
                require(book.store.store_inference_call(f), "history duplicate")
                if not week:
                    selected.add(f.inference_call_id)
                if t == 0:
                    developer(book, f, s)
    for attempt, outcome in enumerate(ci_history(2), 1):
        ci = outcome.model_copy(
            update=dict(
                repository_id="520",
                repo="synthetic/tasks",
                commit_sha=book.pushes[0].after_sha,
                run_id="weekly",
                run_attempt=attempt,
                result="failed" if attempt == 1 else "passed",
                captured_at=week_time(0, 100 + attempt),
            )
        )
        require(book.store.store_ci_outcome(ci), "CI duplicate")
    require(len(selected) == a.weekly * a.turns, "weekly population")
    return selected


def check(actual, control):
    require(actual == control, "semantic control mismatch")


def background(a, stop, epoch, report, batch, export):
    """One serial reader, two absolute clocks. Never replay expired slots."""
    periods = {"reads": a.read_ms}
    if a.mode == "mixed":
        periods["exports"] = a.export_ms
    counts = report["background"] = {
        k: dict(
            scheduled=(a.duration * 1000 + ms - 1) // ms,
            completed=0,
            missed=0,
            attempted=0,
        )
        for k, ms in periods.items()
    }
    indices = dict.fromkeys(periods, 0)
    while not stop.is_set():
        slots = [
            (i * periods[k], k)
            for k, i in indices.items()
            if i < counts[k]["scheduled"]
        ]
        if not slots:
            break
        due, k = min(slots)
        if stop.wait(max(0, epoch + due / 1000 - time.monotonic())):
            break
        indices[k] += 1
        expires = epoch + min(a.duration, (due + periods[k]) / 1000)
        if time.monotonic() >= expires:
            continue
        counts[k]["attempted"] += 1
        (batch if k == "reads" else export)()
        if time.monotonic() <= expires:
            counts[k]["completed"] += 1
    for row in counts.values():
        row["missed"] = row["scheduled"] - row["completed"]
    stop.wait(max(0, epoch + a.duration - time.monotonic()))


def controls(a, book, r):
    store = book.store
    root = book.root
    mirrors = MirrorManager(str(root / "mirrors"))
    stage = root / "stage"
    stage.mkdir(mode=0o700)

    def sft_control():
        """Positive SFT rows from the seed cohort before weekly CI is attached."""
        digest = hashlib.sha256()
        with db.build_derived_bundle_context(
            store,
            mirrors,
            ORG,
            scope=db.DerivationScope(since=START, until=END),
            temporary_parent=stage,
        ) as bundle:
            with project_training_bundle(
                bundle, objective="sft", temporary_parent=stage
            ) as projected:
                require(len(projected.rows) >= 1, "missing positive SFT control")
                for row in projected.rows:
                    digest.update(
                        db.canonical_json_bytes([row.split, row.body]) + b"\n"
                    )
                return dict(rows=len(projected.rows), sha256=digest.hexdigest())

    # Measure a positive SFT control against seed Facts alone. Weekly history and
    # CI attempts are attached afterward and may yield zero scoped SFT rows.
    if a.mode == "mixed" and a.weeks:
        r["sft_control"] = sft_control()

    selected = retained(a, book)
    r["selected"] = len(selected)

    def context():
        with (
            store.read_snapshot() as snapshot,
            snapshot.stream_context_source(ORG, book.first.session_id) as (_, rows),
        ):
            return [key for key, _ in rows]

    def report(ids=selected):
        result = generate_operational_model_report(
            store, mirrors, ORG, OperationalReportScope(START, END, END)
        )
        check(sorted(f.inference_call_id for f in result.completions), sorted(ids))
        return result.result, result.attributed_completions

    def project(bundle):
        check(
            sorted(f.inference_call_id for f in bundle.inference_calls),
            sorted(selected),
        )
        results = {}
        for objective in ("dpo", "sft"):
            digest = hashlib.sha256()
            with project_training_bundle(
                bundle, objective=objective, temporary_parent=stage
            ) as projected:
                for row in projected.rows:
                    if objective == "dpo":
                        require(
                            proposal(1).strip() in row.body["chosen"][0]["content"]
                            and proposal(0).strip()
                            in row.body["rejected"][0]["content"],
                            "incorrect training preference",
                        )
                    digest.update(
                        db.canonical_json_bytes([row.split, row.body]) + b"\n"
                    )
                results[objective] = dict(
                    rows=len(projected.rows), sha256=digest.hexdigest()
                )
                r["working_bytes"] = max(
                    r.get("working_bytes", 0),
                    sum(p.stat().st_size for p in stage.rglob("*") if p.is_file()),
                )
        require(results["dpo"]["rows"] == 1, "missing DPO")
        if a.weeks:
            require(results["sft"]["rows"] == 0, "weekly SFT must stay empty")
        else:
            require(results["sft"]["rows"] >= 1, "missing positive SFT")
            check(results["sft"], r["sft_control"])
        return results

    def export():
        with TemporaryDirectory(dir=root) as tmp:
            with db.build_derived_bundle_context(
                store,
                mirrors,
                ORG,
                scope=db.DerivationScope(since=START, until=END),
                temporary_parent=stage,
            ) as bundle:
                result = project(bundle)
                dest = db.write_derived_bundle(bundle, Path(tmp) / "published")
                r["destination_bytes"] = sum(
                    p.stat().st_size for p in dest.rglob("*") if p.is_file()
                )
            with db.open_derived_bundle(dest, temporary_parent=stage) as opened:
                r["reopened"] = project(opened)
                check(r["reopened"], result)
            return result

    if a.mode == "mixed":
        # The reliability keyless control predates this selection. Hide a
        # selected non-proposal call too, so an unfiltered read must fail.
        victim = next(
            f
            for f in book.calls.values()
            if f.inference_call_id in selected and f.observed_at == week_time(0, 8)
        )
        key = victim.inference_call_id
        revision = store.quarantine_revision(ORG)
        store.quarantine_fact(ORG, "inference_calls", key, reason="weekly control")
        visible = selected - {key}
        report(visible)
        with db.build_derived_bundle_context(
            store,
            mirrors,
            ORG,
            scope=db.DerivationScope(since=START, until=END),
            temporary_parent=stage,
        ) as restricted:
            check(
                sorted(f.inference_call_id for f in restricted.inference_calls),
                sorted(visible),
            )
        store.release_fact(ORG, "inference_calls", key, reason="weekly control")
        check(store.quarantine_revision(ORG), revision + 2)
        r["visibility_checked"] = True
        # Without weekly CI, compare the entire seed row at the same audit
        # revision as the export, after the visibility round trip.
        if not a.weeks:
            r["sft_control"] = sft_control()

    if a.mode in ("reads", "mixed"):
        baseline = report()
        context_keys = context()
        inventory = store.read_evidence_inventory(ORG, book.first.session_id)
        dossier = store.read_session_dossier(ORG, book.first.session_id)
        session = store.read_session_inference_calls(ORG, book.first.session_id)
        require(len(session) == (a.turns if a.weeks else 10), "seed length")
        metadata = store.read_inference_call_summaries(
            ORG, inference_call_ids={book.first.inference_call_id}
        )
        require(len(metadata) == 1, "metadata missing")
        if a.mode == "mixed":
            r["training"] = export()

    def read(stop, intervals, epoch):
        if a.mode not in ("reads", "mixed"):
            return

        def timed(label, fn, control):
            start = time.monotonic()
            check(fn(), control)
            intervals.append((label, start - epoch, time.monotonic() - epoch))

        first = book.first

        def batch():
            timed(
                "point",
                lambda: store.read_inference_calls(
                    ORG, inference_call_ids={first.inference_call_id}
                ),
                [first],
            )
            timed(
                "summary",
                lambda: store.read_inference_call_summaries(
                    ORG, inference_call_ids={first.inference_call_id}
                ),
                metadata,
            )
            timed(
                "session",
                lambda: store.read_session_inference_calls(ORG, first.session_id),
                session,
            )
            timed(
                "inventory",
                lambda: store.read_evidence_inventory(ORG, first.session_id),
                inventory,
            )
            timed(
                "dossier",
                lambda: store.read_session_dossier(ORG, first.session_id),
                dossier,
            )
            timed("context", context, context_keys)
            timed("report", report, baseline)

        background(
            a, stop, epoch, r, batch, lambda: timed("export", export, r["training"])
        )
        # Keep revision-sensitive comparisons within one audit revision.
        if a.mode == "mixed":
            store.release_fact(ORG, "inference_calls", book.hidden, reason="control")
            check(
                store.read_inference_calls(ORG, inference_call_ids={book.hidden}),
                [book.calls[book.hidden]],
            )
            store.quarantine_fact(ORG, "inference_calls", book.hidden, reason="control")
            check(
                store.read_inference_calls(ORG, inference_call_ids={book.hidden}),
                [],
            )
            check(store.quarantine_revision(ORG), inventory.quarantine_revision + 2)
            r["release_cycles"] = 1

    return read
