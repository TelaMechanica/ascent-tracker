#!/usr/bin/env python3
"""Compare annotated settled antenna positions in decoded MAX QoS JSON Lines."""
import argparse
from decimal import Decimal, InvalidOperation
import json
from math import log10
from pathlib import Path
from statistics import median

METRICS = ("ground_snr_display_raw", "ground_agc_a_raw", "ground_agc_b_raw")
LINK_FIELDS = ("display_link_state_raw", "baseband_connected_raw",
               "ground_tx_frequency_khz", "sky_tx_frequency_khz",
               "sky_power_indication_raw", "ground_power_indication_raw",
               "ground_rx_bandwidth_raw")


def timestamp(value):
    try:
        time = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError("Invalid timestamp") from error
    if not time.is_finite() or time < 0:
        raise ValueError("Invalid timestamp")
    return time


def summarize(samples):
    if not samples:
        return {"records": 0}
    times = [time for time, _ in samples]
    receipt_steps = [float(1000 * (b - a)) for a, b in zip(times, times[1:])]
    elapsed = [row["producer_elapsed_ms"] for _, row in samples]
    producer_steps = [(b - a) % 2**32 for a, b in zip(elapsed, elapsed[1:])]
    metrics = {field: [row[field] for _, row in samples] for field in METRICS}
    return {
        "records": len(samples),
        "distinct_producer_timestamps": len(set(elapsed)),
        "median_receipt_interval_ms": median(receipt_steps) if receipt_steps else None,
        "max_receipt_interval_ms": max(receipt_steps, default=None),
        "median_producer_interval_ms": median(producer_steps) if producer_steps else None,
        "max_producer_interval_ms": max(producer_steps, default=None),
        "sequence_discontinuities": sum(row["sequence_delta"] != 1 for _, row in samples[1:]),
        "observed_link_contexts": sorted({tuple(row[field] for field in LINK_FIELDS)
                                          for _, row in samples}),
        "metrics": {field: {"min": min(values), "median": median(values), "max": max(values),
                            "value_changes": sum(a != b for a, b in zip(values, values[1:]))}
                    for field, values in metrics.items()},
    }


def rf_candidate(row):
    return (row["baseband_connected_raw"] == 1
            and row["ground_tx_frequency_khz"] != 0
            and row["sky_tx_frequency_khz"] != 0)


def analyze_loss(samples, event):
    lost, restored, end = (timestamp(event[key]) for key in ("lost", "restored", "end"))
    if not lost < restored < end:
        raise ValueError("Expected ordered loss, restoration and end timestamps")
    during = [(at, row) for at, row in samples if lost <= at < restored]
    after = [(at, row) for at, row in samples if restored <= at < end]
    invalid = next((at for at, row in during if not rf_candidate(row)), None)
    recovered = next((at for at, row in after if rf_candidate(row)), None)
    false_valid = [at for at, row in during if rf_candidate(row)]
    return {
        "label": event["label"],
        "records_during_loss": len(during),
        "records_after_restoration": len(after),
        "candidate_records_during_loss": len(false_valid),
        "last_candidate_during_loss_ms": float(1000 * (false_valid[-1] - lost)) if false_valid else None,
        "first_invalid_after_loss_ms": float(1000 * (invalid - lost)) if invalid is not None else None,
        "first_candidate_after_restoration_ms": float(1000 * (recovered - restored))
        if recovered is not None else None,
        "records_missing_during_loss": not during,
    }


def compare_direct(samples, observations):
    comparisons = []
    for direct in observations:
        start = timestamp(Decimal(direct["rf_request_started_unix_ns"]) / 10**9)
        end = timestamp(Decimal(direct["rf_reply_received_unix_ns"]) / 10**9)
        if end < start:
            raise ValueError("Direct RF window reversed, possibly due to a clock correction")
        ground = direct["ground"]
        peer = direct.get("peer", {})
        expected_context = (
            (ground.get("tx_frequency_khz"), "ground_tx_frequency_khz"),
            (peer.get("tx_frequency_khz"), "sky_tx_frequency_khz"),
            (ground.get("rx_bandwidth_raw"), "ground_rx_bandwidth_raw"),
        )
        raw_snr = ground["snr_raw"]
        display_estimate = 1000 * log10(raw_snr / 36) if raw_snr > 0 else None
        before = next(((at, row) for at, row in reversed(samples) if at < start), None)
        during = [(at, row) for at, row in samples if start <= at <= end]
        after = next(((at, row) for at, row in samples if at > end), None)
        matched = []
        for at, row in ([before] if before else []) + during + ([after] if after else []):
            matched.append({
                "sequence": row["sequence"],
                "receipt_from_request_start_ms": float(1000 * (at - start)),
                "receipt_from_reply_ms": float(1000 * (at - end)),
                "passes_preliminary_rf_checks": rf_candidate(row),
                "context_mismatches": [field for value, field in expected_context
                                       if value is not None and value != row[field]],
                "gain_a_difference": row["ground_agc_a_raw"] - ground["gain_a_raw"],
                "gain_b_difference": row["ground_agc_b_raw"] - ground["gain_b_raw"],
                "snr_display_difference": row["ground_snr_display_raw"] - display_estimate
                if display_estimate is not None else None,
            })
        comparisons.append({"direct_snr_display_estimate": display_estimate,
                            "records_during_request": len(during), "passive_records": matched})
    return comparisons


def analyze(rows, annotations, direct_observations=()):
    samples = [(timestamp(row["received_at_unix_s"]), row) for row in rows]
    if not samples or any(a[0] > b[0] for a, b in zip(samples, samples[1:])):
        raise ValueError("Expected time-ordered timestamped QoS records")
    report = {"link_context_fields": LINK_FIELDS, "trials": []}
    if isinstance(annotations, dict):
        report["loss_events"] = [analyze_loss(samples, event) for event in annotations.get("loss_events", [])]
        annotations = annotations.get("trials", [])
    for trial in annotations:
        intervals = [(timestamp(start), timestamp(end)) for start, end in
                     (trial[key] for key in ("before", "probe", "after"))]
        if not all(start < end for start, end in intervals) or any(
                a[1] > b[0] for a, b in zip(intervals, intervals[1:])):
            raise ValueError("Expected ordered, disjoint before/probe/after intervals")
        windows = [summarize([(time, row) for time, row in samples if start <= time < end])
                   for start, end in intervals]
        start, end = intervals[0][0], intervals[-1][1]
        span_samples = [(time, row) for time, row in samples if start <= time < end]
        span = summarize(span_samples)
        reasons = []
        if any(window["records"] < 3 for window in windows):
            reasons.append("insufficient_records")
        elif any(window["distinct_producer_timestamps"] < 3 for window in windows):
            reasons.append("insufficient_producer_timestamps")
        if len(span.get("observed_link_contexts", [])) != 1:
            reasons.append("ambiguous_or_changed_rf_context")
        if any(row["baseband_connected_raw"] != 1 for _, row in span_samples):
            reasons.append("baseband_not_confirmed_connected")
        if any(row["ground_tx_frequency_khz"] == 0 or row["sky_tx_frequency_khz"] == 0
               for _, row in span_samples):
            reasons.append("missing_rf_frequency")
        if span.get("sequence_discontinuities"):
            reasons.append("ipc_sequence_discontinuity")
        comparison = {}
        if not reasons:
            before, probe, after = (window["metrics"] for window in windows)
            for field in METRICS:
                baseline = (before[field]["median"] + after[field]["median"]) / 2
                comparison[field] = {
                    "probe_minus_baseline_median": probe[field]["median"] - baseline,
                    "baseline_drift": after[field]["median"] - before[field]["median"],
                    "baseline_span": max(before[field]["max"], after[field]["max"])
                                     - min(before[field]["min"], after[field]["min"]),
                }
        report["trials"].append({"label": trial["label"],
                                 "windows": dict(zip(("before", "probe", "after"), windows)),
                                 "comparison": comparison, "exclusions": reasons})
    if direct_observations:
        report["direct_comparisons"] = compare_direct(samples, direct_observations)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("samples", type=Path)
    parser.add_argument("annotations", type=Path)
    parser.add_argument("--direct-rpc", type=Path, help="Direct probe observations, one JSON object per line")
    args = parser.parse_args()
    try:
        direct = ([json.loads(line) for line in args.direct_rpc.read_text().splitlines()]
                  if args.direct_rpc else [])
        with args.samples.open() as source:
            report = analyze((json.loads(line) for line in source),
                             json.loads(args.annotations.read_text()), direct)
        print(json.dumps(report, indent=2))
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
