#!/usr/bin/env python3
"""Reproducible headless RF/actuator simulation. No hardware I/O."""
import argparse
from collections import deque
from dataclasses import asdict
import json
from math import hypot, sin
from pathlib import Path
from random import Random
import sys
from time import process_time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
from rf_tracking import Direction, Mode, Profile, Sample, StepTracker, virtual_position


SCENARIOS = ("clean", "noisy", "narrow", "multipath", "moving", "quantized",
             "backlash", "delayed", "power-change", "loss")


def simulate(scenario, algorithm, seed, *, seconds=90):
    rng = Random(seed)
    reference = Direction(0, 15)
    actual = target = reference
    controller = StepTracker(Profile((-35, 35), (2, 42), 3, 2, 1.2, .6, 2.5, .45),
                             diagonals=algorithm == "diagonal")
    trace = []
    pending = deque()
    if algorithm != "gps":
        controller.arm(Mode.HYBRID if algorithm == "hybrid" else Mode.RF, reference, "1", 0)
    distance = cpu = 0.0
    convergence = None
    stopped = False
    for tick in range(seconds * 10):
        now = tick / 10
        peak = Direction(12 + (5 * sin(now / 18) if scenario == "moving" else 0), 23)
        beam_az, beam_el = (10, 6) if scenario == "narrow" else (26, 16)
        baseline = -12 * (((actual.az - peak.az) / beam_az)**2 + ((actual.el - peak.el) / beam_el)**2)
        raw = baseline + rng.gauss(0, .08 if scenario == "clean" else .35)
        if scenario == "multipath":
            raw = max(raw, -3 - 12 * (((actual.az + 8) / 13)**2 + ((actual.el - 18) / 9)**2))
        epoch = "2" if scenario == "power-change" and now >= 30 else "1"
        if epoch == "2":
            raw += 7
        if scenario == "quantized":
            raw = round(raw / 2) * 2
        valid = scenario != "loss" or not 30 <= now < 38
        delay = 5 if scenario == "delayed" else 2
        pending.append((tick + delay, Sample(now, raw, epoch, valid)))
        received = pending.popleft()[1] if pending[0][0] <= tick else None
        start = process_time()
        controller.advance(now, received)
        cpu += process_time() - start
        command = controller.command
        stopped = stopped or (algorithm != "gps" and command is None)
        target = command.direction if command else (actual if stopped else reference)
        slack = .65 if scenario == "backlash" else 0
        scale = .13 if scenario == "delayed" else .37
        da, de = target.az - actual.az, target.el - actual.el
        actual = Direction(actual.az + (da * scale if abs(da) > slack else 0),
                           actual.el + (de * scale if abs(de) > slack else 0))
        distance += hypot(da, de) - hypot(target.az - actual.az, target.el - actual.el)
        error = hypot(actual.az - peak.az, actual.el - peak.el)
        if convergence is None and error <= 4:
            convergence = now
        trace.append(dict(at=now, raw=raw, received=asdict(received) if received else None,
                          conditioned=controller.score, improvement=controller.improvement,
                          requested=asdict(command) if command else None, estimated=asdict(actual),
                          virtual_position=virtual_position(40, -75, 100, target, 100) if command else None,
                          mode=controller.mode.value, state=controller.reason, epoch=epoch, valid=valid,
                          error=error, objective=baseline))
    tail = trace[-min(len(trace), 200):]
    summary = dict(scenario=scenario, algorithm=algorithm, seed=seed,
                   convergence_s=convergence, mean_error_deg=round(sum(x["error"] for x in tail)/len(tail), 3),
                   mean_objective=round(sum(x["objective"] for x in tail)/len(tail), 3),
                   movement_deg=round(distance, 3), cpu_ms=round(cpu * 1000, 3),
                   final_state=trace[-1]["state"])
    return summary, trace


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=(*SCENARIOS, "all"), default="all")
    parser.add_argument("--algorithm", choices=("gps", "axis", "diagonal", "hybrid", "all"), default="all")
    parser.add_argument("--seed", type=int, default=17)
    parser.add_argument("--trace", type=Path)
    args = parser.parse_args()
    scenarios = SCENARIOS if args.scenario == "all" else (args.scenario,)
    algorithms = ("gps", "axis", "diagonal", "hybrid") if args.algorithm == "all" else (args.algorithm,)
    if args.trace and (len(scenarios) != 1 or len(algorithms) != 1):
        parser.error("--trace requires one scenario and one algorithm")
    for scenario in scenarios:
        for algorithm in algorithms:
            summary, trace = simulate(scenario, algorithm, args.seed)
            print(json.dumps(summary))
            if args.trace:
                with args.trace.open("x") as output:
                    for row in trace:
                        print(json.dumps(row), file=output)


if __name__ == "__main__":
    main()
