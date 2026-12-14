# SPDX-License-Identifier: AGPL-3.0-or-later
"""Per-model outcome report — attribution, CI, and acceptance by model.

sediment report model --org acme-corp
sediment report model --org acme-corp --since-days 30
sediment report model --org acme-corp --json
sediment report model --org acme-corp --compare model-a model-b
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from datetime import UTC, datetime

from sediment_core import INFERENCE_REPORT_ROW_LIMIT, normalize_org_id
from sediment_derive import MirrorManager, Provenance
from sediment_derive.attribution_share import (
    AttributionShareAlert,
    RepoAttributionShare,
)
from sediment_export.attributed_completions import AbandonmentSummary
from sediment_export.operational_scope import OperationalReportScope
from sediment_export.outcome_report import (
    CIGrain,
    ModelOutcomeReport,
    ModelOutcomeReportResult,
    OutcomeReportPolicy,
    SignalFunnelReport,
    StratificationCheck,
    StratificationStatus,
    base_model_report_payload,
    generate_model_report_result,
    generate_operational_model_report,
)
from sediment_export.significance import (
    ModelComparison,
    ProportionComparison,
    compare_models,
)

from ._common import (
    add_json_argument,
    add_org_argument,
    add_storage_arguments,
    one_shot_fact_store,
)
from .attribution_share_report import format_repository_label


def _format_breakdown(counts: dict[str, int]) -> str:
    return ", ".join(f"{key}={value}" for key, value in counts.items()) or "-"


def _format_rate_ci(rate: float, ci: tuple[float, float]) -> str:
    lower, upper = ci
    return f"{rate:.1%} [{lower:.1%}, {upper:.1%}]"


def _fmt_rate(numerator: int, denominator: int, rate: float) -> str:
    return f"{rate:.1%} ({numerator}/{denominator})"


def _fmt_delta(delta: float) -> str:
    return f"{delta:+.1%}"


def _print_table(rows: list[ModelOutcomeReport]) -> None:
    if not rows:
        print("no data")
        return
    header = (
        f"{'model':<28} {'completions':>11} {'attributed':>10} {'attribution_rate':>23} "
        f"{'ci_linked':>9} {'ci_passed':>9} {'ci_pass':>23} {'accepts':>8} "
        f"{'rejects':>8} {'mean_sim':>9}"
    )
    print(header)
    for r in rows:
        print(
            f"{r.model:<28} {r.completions:>11} {r.attributed_inference_calls:>10} "
            f"{_format_rate_ci(r.attribution_rate, r.attribution_rate_ci):>23} "
            f"{r.ci_linked:>9} {r.ci_passed:>9} "
            f"{_format_rate_ci(r.ci_pass_rate, r.ci_pass_rate_ci):>23} "
            f"{r.explicit_accepts:>8} "
            f"{r.explicit_rejects:>8} {r.mean_similarity:>9.3f}"
        )
        print(
            f"{'':<28} {'session_commit_unobserved':>31}: {r.session_commit_unobserved}"
        )
        print(
            f"{'':<28} {'ci_failures_by_workflow':>31}: "
            f"{_format_breakdown(r.ci_failures_by_workflow)}"
        )
        print(
            f"{'':<28} {'explicit_rejects_by_agent_harness':>31}: "
            f"{_format_breakdown(r.explicit_rejects_by_agent_harness)}"
        )
        print(f"{'':<28} {'fates':>31}: {_format_breakdown(r.fates)}")
        print(
            f"{'':<28} {'human-explicit accept fates':>31}: "
            f"{_format_breakdown(r.explicit_accept_fates)}"
        )
        print(
            f"{'':<28} {'fates with external changes':>31}: "
            f"{_format_breakdown(r.fates_with_external_changes)}"
        )


def _print_fate_diagnostics(result: ModelOutcomeReportResult) -> None:
    print()
    print("Fate diagnostic")
    print(f"derivation_skipped: {_format_breakdown(result.fate_skipped)}")
    print(f"provenance: {result.fate_provenance or '-'}")


def _print_attribution_share(
    rows: list[RepoAttributionShare], alerts: list[AttributionShareAlert]
) -> None:
    print("attribution share")
    total = sum(row.agent_plausible_commits for row in rows)
    if total == 0:
        print("no agent-plausible commits in this window")
        return

    git_notes = sum(row.git_notes_attributed for row in rows)
    share = git_notes / total
    print(
        f"{share:.1%} of agent-plausible commits in this window carry a "
        "session stamp. "
        f"Token-overlap matches among the remaining {1 - share:.1%} carry a "
        "similarity discount in downstream confidence."
    )
    for row in rows:
        print(
            f"  {format_repository_label(row.repo, row.repository_identity)}: {row.git_notes_share:.1%} session-stamped "
            f"({row.git_notes_attributed}/{row.agent_plausible_commits}); "
            f"token_overlap={row.jaccard_attributed} "
            f"unattributed={row.unattributed}"
        )
    for alert in alerts:
        print(
            f"  alert {format_repository_label(alert.repo, alert.repository_identity)}: {alert.kind.value} -- {alert.reason}"
        )


def _print_signal_funnel(rows: list[SignalFunnelReport]) -> None:
    print()
    print("signal funnel")
    if not rows:
        print("no data")
        return
    header = (
        f"{'model':<28} {'completions':>11} {'attributed':>19} "
        f"{'ci_linked':>19} {'has_decision':>19} {'training_eligible':>21}"
    )
    print(header)
    for row in rows:
        print(
            f"{row.model:<28} {row.completions_total:>11} "
            f"{_fmt_rate(row.attributed, row.completions_total, row.attribution_rate):>19} "
            f"{_fmt_rate(row.ci_linked, row.attributed, row.ci_linked_retention_rate):>19} "
            f"{_fmt_rate(row.has_decision, row.attributed, row.has_decision_retention_rate):>19} "
            f"{_fmt_rate(row.training_row_eligible, row.attributed, row.training_row_eligible_retention_rate):>21}"
        )


def _print_abandonment(summary: AbandonmentSummary) -> None:
    print()
    print("abandonment")
    print(f"abandoned_sessions:        {summary.abandoned_sessions}")
    print(f"grade_eligible_sessions:   {summary.grade_eligible_sessions}")
    print(f"implicit_only_sessions:    {summary.implicit_only_sessions}")
    print(f"negative_completions:      {summary.negative_completions}")
    print(f"explicit_accepts_unjoined: {summary.explicit_accepts_unjoined}")
    print(f"derivation_skipped:       {_format_breakdown(summary.derivation_skipped)}")
    print(f"provenance:                {summary.provenance or '-'}")


def _row_for_model(
    rows: list[ModelOutcomeReport], model: str, since_days: int | None
) -> ModelOutcomeReport:
    for r in rows:
        if r.model == model:
            return r
    provenance = (
        rows[0].provenance
        if rows
        else Provenance(
            policy_version=OutcomeReportPolicy().policy_version,
            quarantine_revision=0,
        )
    )
    grain = rows[0].grain if rows else CIGrain.COMMIT
    return ModelOutcomeReport(
        model=model,
        since_days=since_days,
        completions=0,
        attributed_inference_calls=0,
        attribution_rate=0.0,
        attribution_rate_ci=(0.0, 0.0),
        ci_linked=0,
        ci_passed=0,
        ci_pass_rate=0.0,
        ci_pass_rate_ci=(0.0, 0.0),
        explicit_accepts=0,
        explicit_rejects=0,
        mean_similarity=0.0,
        provenance=provenance,
        grain=grain,
    )


def _print_proportion_row(name: str, pc: ProportionComparison) -> None:
    if pc.insufficient_data:
        placeholder = (
            f"{name:<14} {'--':>8} {'--':>8} {'--':>8} {'--':>7} "
            f"{'--':>8} {'--':>8} {'--':>7} {'--':>9} {'--':>10}"
        )
        print(
            f"{placeholder} {pc.n_a:>6} {pc.n_b:>6}  "
            "insufficient data (n=0 in at least one group)"
        )
        return
    note = "small n, less reliable" if pc.small_n else ""
    if pc.significant_after_bonferroni:
        sig = "corrected"
    elif pc.significant_at_alpha:
        sig = "raw_only"
    else:
        sig = "no"
    print(
        f"{name:<14} {pc.proportion_a:>8.1%} {pc.proportion_b:>8.1%} "
        f"{pc.difference:>+8.1%} {pc.cohens_h:>+7.3f} "
        f"{pc.ci_low:>+8.1%} {pc.ci_high:>+8.1%} "
        f"{pc.z_stat:>7.2f} {pc.p_value:>9.4f} {sig:>10} "
        f"{pc.n_a:>6} {pc.n_b:>6}  {note}"
    )


def _print_comparison(comparison: ModelComparison) -> None:
    print()
    print(f"compare: {comparison.model_a} vs {comparison.model_b}")
    header = (
        f"{'metric':<14} {'prop_a':>8} {'prop_b':>8} {'diff':>8} {'h':>7} "
        f"{'ci_low':>8} {'ci_high':>8} {'z':>7} {'p_value':>9} "
        f"{'sig':>10} {'n_a':>6} {'n_b':>6}"
    )
    print(header)
    _print_proportion_row("ci_pass_rate", comparison.ci_pass_rate)
    _print_proportion_row("attribution_rate", comparison.attribution_rate)
    print(
        f"multiple comparisons: raw alpha={comparison.alpha:.2f}; "
        "Bonferroni-adjusted threshold="
        f"{comparison.bonferroni_alpha:.4f} "
        f"for {comparison.comparison_family_size} tests. "
        "sig=corrected clears both thresholds; sig=raw_only clears only raw alpha."
    )
    print(
        "repeated-testing caveat: run --compare once on a pre-committed "
        "sample window; peeking as data accumulates inflates false positives "
        "beyond the nominal alpha."
    )


def _print_stratification(checks: list[StratificationCheck]) -> None:
    print()
    print("stratification")
    for check in checks:
        if check.status == StratificationStatus.REVERSAL_DETECTED:
            print(f"{check.metric}: reversal detected")
            for comparison in check.comparisons:
                if not comparison.reversals:
                    continue
                left = comparison.aggregate_left
                right = comparison.aggregate_right
                print(
                    f"  {comparison.left_model} vs {comparison.right_model}: "
                    f"aggregate delta {_fmt_delta(comparison.aggregate_delta)} "
                    f"[{_fmt_rate(left.numerator, left.denominator, left.rate)} vs "
                    f"{_fmt_rate(right.numerator, right.denominator, right.rate)}]"
                )
                for reversal in comparison.reversals:
                    repo_left = reversal.left
                    repo_right = reversal.right
                    print(
                        f"  - {reversal.repo}: repo delta "
                        f"{_fmt_delta(reversal.repo_delta)} "
                        f"[{_fmt_rate(repo_left.numerator, repo_left.denominator, repo_left.rate)} "
                        f"vs "
                        f"{_fmt_rate(repo_right.numerator, repo_right.denominator, repo_right.rate)}]"
                    )
        elif check.status == StratificationStatus.NO_REVERSAL_DETECTED:
            print(
                f"{check.metric}: no reversal detected "
                f"({check.checked_repos} repos checked)"
            )
        else:
            print(f"{check.metric}: {check.status} ({check.reason})")


def build_parser() -> argparse.ArgumentParser:
    """Return the argv contract consumed by the generated CLI reference."""
    parser = argparse.ArgumentParser(
        prog="model_report", description=__doc__.splitlines()[0]
    )
    add_org_argument(parser)
    parser.add_argument(
        "--since-days",
        type=int,
        default=None,
        help="window inference calls (and their attributed completions) to the last N days by "
        "capture time; default: history through the report time, at most "
        f"{INFERENCE_REPORT_ROW_LIMIT:,} calls",
    )
    add_json_argument(parser, help_text="emit JSON rows instead of a table")
    parser.add_argument(
        "--ci-grain",
        choices=[g.value for g in CIGrain],
        default=CIGrain.COMMIT.value,
        help="unit of analysis for ci_linked/ci_passed: 'commit' "
        "(default, correct) dedups a commit's file-grained attributed completions to one trial "
        "before counting; 'attributed_completion' is the legacy per-attributed-completion count, "
        "kept only as an escape hatch for explicit comparison — it "
        "inflates sample size and is not recommended for inference",
    )
    parser.add_argument(
        "--compare",
        nargs=2,
        metavar=("MODEL_A", "MODEL_B"),
        help="two-proportion z-test of MODEL_A vs MODEL_B on CI pass rate "
        "and attribution rate, over the same --org/--since-days window; "
        "a model with no data in this window compares as insufficient data, "
        "not an error",
    )
    add_storage_arguments(parser)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.since_days is not None and args.since_days <= 0:
        print("error: --since-days must be a positive integer", file=sys.stderr)
        return 2
    if args.compare and args.compare[0] == args.compare[1]:
        print(
            "error: --compare requires two different model names",
            file=sys.stderr,
        )
        return 2

    try:
        org_id = normalize_org_id(args.org)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    report_policy = OutcomeReportPolicy(ci_grain=CIGrain(args.ci_grain))
    now = datetime.now(UTC)
    try:
        with one_shot_fact_store(
            args.database_url, operation="generate model report"
        ) as store:
            mirrors = MirrorManager(args.mirror_path)
            if args.since_days is not None:
                result = generate_operational_model_report(
                    store,
                    mirrors,
                    org_id,
                    OperationalReportScope.trailing_days(args.since_days, as_of=now),
                    report_policy=report_policy,
                ).result
            else:
                result = generate_model_report_result(
                    store,
                    mirrors,
                    org_id,
                    report_policy=report_policy,
                    now=now,
                )
    except Exception as exc:
        print(f"error: couldn't generate model report: {exc}", file=sys.stderr)
        return 1

    rows = result.rows
    comparison = None
    if args.compare:
        model_a, model_b = args.compare
        report_a = _row_for_model(rows, model_a, args.since_days)
        report_b = _row_for_model(rows, model_b, args.since_days)
        comparison = compare_models(report_a, report_b)

    if args.json:
        payload = base_model_report_payload(result)
        if comparison is not None:
            payload["comparison"] = asdict(comparison)
        print(json.dumps(payload, indent=2))
    else:
        window = (
            f"last {args.since_days} day(s)"
            if args.since_days
            else f"history, at most {INFERENCE_REPORT_ROW_LIMIT:,} calls"
        )
        print(f"org: {org_id}  window: {window}")
        _print_attribution_share(result.attribution_share, result.attribution_alerts)
        _print_table(rows)
        for name, populations in (
            ("repository", result.repository_skipped),
            ("CI", result.ci_skipped),
        ):
            for unit, reasons in sorted(populations.items()):
                print(f"{name} skips ({unit}): {_format_breakdown(reasons)}")
        _print_fate_diagnostics(result)
        _print_signal_funnel(result.signal_funnel)
        _print_abandonment(result.abandonment)
        if comparison is not None:
            _print_comparison(comparison)
        if rows:
            _print_stratification(result.stratification)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
