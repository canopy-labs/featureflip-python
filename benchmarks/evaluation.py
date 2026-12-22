"""In-process flag-evaluation microbenchmark for the Python SDK.

Measures ONLY ``FlagEvaluator.evaluate`` (flag, context, get_segment, all_flags)
for the five engine-generated ``bench-*`` flag vectors in
tests/golden/vectors.json: no network, no store lookup, no event queue. Flags,
segments and context are built outside the timed loop, exactly as the golden
flag-vector test passes them. Each evaluation is timed individually with
``time.perf_counter_ns()``.

Run from packages/python-sdk (uses the SDK's own source tree, no install needed):

    python benchmarks/evaluation.py

Env overrides: FEATUREFLIP_BENCH_WARMUP (default 100000),
FEATUREFLIP_BENCH_ITERATIONS (default 200000).
Output: one compact JSON line per scenario on stdout; logging goes to stderr.
Not collected by pytest (testpaths is "tests").
"""

from __future__ import annotations

import json
import math
import os
import platform
import sys
import time
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "src"))

from featureflip.context import EvaluationContext  # noqa: E402
from featureflip.detail import EvaluationDetail, EvaluationReason  # noqa: E402
from featureflip.evaluation import FlagEvaluator  # noqa: E402
from featureflip.models import (  # noqa: E402
    Condition,
    ConditionGroup,
    ConditionLogic,
    ConditionOperator,
    FlagConfiguration,
    FlagType,
    Prerequisite,
    Segment,
    ServeConfig,
    ServeType,
    TargetingRule,
    Variation,
    WeightedVariation,
)

_KIND: dict[EvaluationReason, str] = {
    EvaluationReason.FLAG_DISABLED: "FlagDisabled",
    EvaluationReason.RULE_MATCH: "RuleMatch",
    EvaluationReason.FALLTHROUGH: "Fallthrough",
    EvaluationReason.PREREQUISITE_FAILED: "PrerequisiteFailed",
    EvaluationReason.FLAG_NOT_FOUND: "FlagNotFound",
    EvaluationReason.ERROR: "Error",
}


def _reason(detail: EvaluationDetail) -> dict[str, Any]:
    out: dict[str, Any] = {"kind": _KIND[detail.reason]}
    if detail.rule_id is not None:
        out["ruleId"] = detail.rule_id
    if detail.prerequisite_key is not None:
        out["prerequisiteKey"] = detail.prerequisite_key
    return out


def _parse_serve(data: dict[str, Any]) -> ServeConfig:
    variations = None
    if "variations" in data:
        variations = [
            WeightedVariation(key=v["key"], weight=v["weight"])
            for v in data["variations"]
        ]
    return ServeConfig(
        type=ServeType(data["type"].lower()),
        variation=data.get("variation"),
        bucket_by=data.get("bucketBy"),
        salt=data.get("salt"),
        variations=variations,
    )


def _parse_condition(data: dict[str, Any]) -> Condition:
    return Condition(
        attribute=data["attribute"],
        operator=ConditionOperator(data["operator"]),
        values=data["values"],
        negate=data.get("negate", False),
    )


def _parse_group(data: dict[str, Any]) -> ConditionGroup:
    return ConditionGroup(
        operator=ConditionLogic(data.get("operator", "And").lower()),
        conditions=[_parse_condition(c) for c in data.get("conditions", [])],
    )


def _parse_rule(data: dict[str, Any]) -> TargetingRule:
    return TargetingRule(
        id=data["id"],
        priority=data["priority"],
        condition_groups=[_parse_group(g) for g in data.get("conditionGroups", [])],
        serve=_parse_serve(data["serve"]),
        segment_key=data.get("segmentKey"),
    )


def _parse_flag(data: dict[str, Any]) -> FlagConfiguration:
    return FlagConfiguration(
        key=data["key"],
        version=data["version"],
        type=FlagType(data["type"].lower()),
        enabled=data["enabled"],
        variations=[Variation(key=v["key"], value=v["value"]) for v in data["variations"]],
        rules=[_parse_rule(r) for r in data.get("rules", [])],
        fallthrough=_parse_serve(data["fallthrough"]),
        off_variation=data["offVariation"],
        prerequisites=[
            Prerequisite(
                prerequisite_flag_key=p["prerequisiteFlagKey"],
                expected_variation_key=p["expectedVariationKey"],
            )
            for p in data.get("prerequisites", []) or []
        ],
    )


def _parse_segment(data: dict[str, Any]) -> Segment:
    return Segment(
        key=data["key"],
        version=data["version"],
        conditions=[_parse_condition(c) for c in data.get("conditions", [])],
        condition_logic=ConditionLogic(data.get("conditionLogic", "and").lower()),
    )


def _context(v: dict[str, Any]) -> EvaluationContext:
    if "wireContext" in v:
        return EvaluationContext.from_dict(dict(v["wireContext"]))
    ctx = v["context"]
    flat: dict[str, Any] = {}
    if "userId" in ctx:
        flat["userId"] = ctx["userId"]
    if "user_id" in ctx:
        flat["user_id"] = ctx["user_id"]
    flat.update(ctx.get("attributes", {}))
    return EvaluationContext.from_dict(flat)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    return int(raw) if raw else default


def main() -> int:
    warmup = _env_int("FEATUREFLIP_BENCH_WARMUP", 100_000)
    iterations = _env_int("FEATUREFLIP_BENCH_ITERATIONS", 200_000)
    fixture = _ROOT / "tests" / "golden" / "vectors.json"
    vectors = json.loads(fixture.read_text())
    bench = [v for v in vectors["flagVectors"] if v["id"].startswith("bench-")]
    if not bench:
        print("no bench-* flag vectors in fixture", file=sys.stderr)
        return 1

    ev = FlagEvaluator()
    runtime = f"{platform.python_implementation()} {platform.python_version()}"
    now = time.perf_counter_ns

    for v in bench:
        all_flags = {f["key"]: _parse_flag(f) for f in v["flags"]}
        segments = {s["key"]: _parse_segment(s) for s in v.get("segments", [])}
        ctx = _context(v)
        flag = all_flags[v["flagKey"]]
        get_segment = segments.get

        result = ev.evaluate(flag, ctx, get_segment=get_segment, all_flags=all_flags)
        exp = v["expected"]
        if result.variation_key != exp["variation"] or _reason(result) != exp["reason"]:
            print(
                f"[{v['id']}] mismatch: got variation={result.variation_key!r} "
                f"reason={_reason(result)!r}, expected {exp['variation']!r} "
                f"{exp['reason']!r}",
                file=sys.stderr,
            )
            return 1

        sink = result
        for _ in range(warmup):
            sink = ev.evaluate(flag, ctx, get_segment=get_segment, all_flags=all_flags)

        durations = [0] * iterations
        for i in range(iterations):
            t0 = now()
            sink = ev.evaluate(flag, ctx, get_segment=get_segment, all_flags=all_flags)
            durations[i] = now() - t0
        if sink is None:  # keep the sink live
            return 1

        durations.sort()
        n = iterations
        line = {
            "featureflipBench": 1,
            "sdk": "python",
            "scenario": v["id"],
            "warmup": warmup,
            "iterations": n,
            "p50Ns": durations[math.ceil(0.50 * n) - 1],
            "p99Ns": durations[math.ceil(0.99 * n) - 1],
            "meanNs": round(sum(durations) / n),
            "runtime": runtime,
        }
        print(json.dumps(line, separators=(",", ":")), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
