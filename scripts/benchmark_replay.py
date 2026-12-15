"""Time a fixed offline DEX replay workload. Run with python -m scripts.benchmark_replay."""

import argparse
import json
import math
from hashlib import sha256
from pathlib import Path
from statistics import median
from time import perf_counter_ns

from trades.services.reconcile_dex import canonical_json, reconcile
from trades.solana_verify import replay

_ROOT = Path(__file__).resolve().parents[1] / "tests" / "fixtures"
# Pin the workload. A faster decoder that silently drops swaps must not pass.
_SOLANA = {
    "jupiter_route": (1, 1),
    "jupiter_route_v2": (1, 1),
    "jupiter_shared_accounts_route": (2, 1),
    "jupiter_shared_accounts_route_v2": (3, 1),
    "meteora_dlmm_orca": (2, 0),
    "meteora_swap2": (1, 1),
    "orca_swap": (1, 0),
    "orca_swap_v2": (1, 0),
    "raydium_clmm": (2, 0),
    "raydium_clmm_v2": (2, 0),
    "raydium_cpmm": (3, 0),
}


def _batch(solana: dict[str, bytes], uniswap: dict[str, bytes]) -> list[dict[str, object]]:
    reports: list[dict[str, object]] = []
    for name, raw in solana.items():
        result = replay(json.loads(raw))
        if (len(result["swaps"]), len(result["routes"])) != _SOLANA[name]:
            raise ValueError(f"Unexpected number of decoded instructions for {name}")
        reports.append(result)
    for raw in uniswap.values():
        reports.append(reconcile(json.loads(raw), source_kind="synthetic"))
    return reports


def _run(rounds: int, limit_ms: float) -> dict[str, object]:
    solana = {name: (_ROOT / "solana" / f"{name}.json").read_bytes() for name in _SOLANA}
    folder = _ROOT / "uniswap_v2"
    uniswap = {name: (folder / name).read_bytes() for name in ("clean.json", "anomalies.json")}
    manifest = json.loads((folder / "manifest.json").read_bytes())
    expected = _batch(solana, uniswap)
    for i, name in enumerate(uniswap, start=len(solana)):
        if expected[i]["report_sha256"] != manifest["files"][name]["report_sha256"]:
            raise ValueError(f"Unexpected Uniswap report for {name}")

    samples: list[float] = []
    for _ in range(rounds):
        start = perf_counter_ns()
        reports = _batch(solana, uniswap)
        samples.append((perf_counter_ns() - start) / 1_000_000)
        if reports != expected:
            raise ValueError("Offline replay is not deterministic")
    p95 = sorted(samples)[math.ceil(0.95 * rounds) - 1]
    return {
        "rounds": rounds,
        "solana_transactions": len(solana),
        "uniswap_batches": len(uniswap),
        "report_sha256": sha256(canonical_json(expected).encode("ascii")).hexdigest(),
        "batch_median_ms": round(median(samples), 3),
        "batch_p95_ms": round(p95, 3),
        "max_p95_ms": limit_ms,
        "passed": p95 <= limit_ms,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=30)
    parser.add_argument("--max-p95-ms", type=float, default=60)
    args = parser.parse_args(argv)
    if args.rounds < 1 or not math.isfinite(args.max_p95_ms) or args.max_p95_ms <= 0:
        parser.error("A positive number of rounds and a finite positive p95 budget are required")
    result = _run(args.rounds, args.max_p95_ms)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
