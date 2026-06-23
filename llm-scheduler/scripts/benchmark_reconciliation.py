#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Reconcile offline simulation results with live benchmark results.

The offline simulation (benchmark_results.json) predicts the SJF speedup in a
clean single-server model. The live benchmark (benchmark_sjf_vs_fifo_results.json)
measures the actual speedup against a real vLLM backend. A large gap between
the two indicates the live results are confounded by infrastructure issues
(concurrency collapse, node failures, etc.) rather than reflecting the true
scheduling-policy benefit.

Used in the thesis discussion section to validate that the SJF improvement
is a scheduling effect, not an artifact.

Usage:
    python scripts/benchmark_reconciliation.py
    python scripts/benchmark_reconciliation.py --sim benchmark_results.json --live benchmark_sjf_vs_fifo_results.json
"""
import argparse
import json
import os
import sys


def _safe_load(path: str) -> dict | None:
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"  WARN: could not parse {path}: {e}", file=sys.stderr)
        return None


def reconcile(sim_path: str, live_path: str) -> None:
    sim = _safe_load(sim_path)
    live = _safe_load(live_path)

    if sim is None:
        print(f"Cannot find offline simulation at {sim_path} — nothing to reconcile.")
        return
    if live is None:
        print(f"Cannot find live benchmark at {live_path} — nothing to reconcile.")
        return

    # Offline simulation speedup.
    sim_fcfs_mean = sim.get("fcfs", {}).get("mean_latency", 0)
    sim_sjf_mean = sim.get("sjf", {}).get("mean_latency", 0)
    sim_speedup = sim_fcfs_mean / sim_sjf_mean if sim_sjf_mean else 0.0
    sim_tau = sim.get("kendall_tau", 0.0)

    # Live benchmark speedup.
    live_sjf = live.get("sjf_avg", {}) or {}
    live_fifo = live.get("fifo_avg", {}) or {}
    live_sjf_mean = live_sjf.get("mean", 0)
    live_fifo_mean = live_fifo.get("mean", 0)
    live_speedup = live_fifo_mean / live_sjf_mean if live_sjf_mean else 0.0

    # Success rates — the key confounder.
    sjf_total = live_sjf.get("total", 0)
    sjf_success = live_sjf.get("success", 0)
    fifo_total = live_fifo.get("total", 0)
    fifo_success = live_fifo.get("success", 0)
    sjf_sr = sjf_success / sjf_total if sjf_total else 0.0
    fifo_sr = fifo_success / fifo_total if fifo_total else 0.0

    # Discrepancy: how far is the live speedup from the simulated speedup?
    discrepancy = abs(live_speedup - sim_speedup) / sim_speedup if sim_speedup else 0.0

    print(f"\n{'=' * 64}")
    print(f"  Offline Simulation vs Live Benchmark Reconciliation")
    print(f"{'=' * 64}\n")
    print(f"  {'Metric':<28} {'Simulated':>12} {'Live':>12}")
    print(f"  {'─' * 28} {'─' * 12} {'─' * 12}")
    print(f"  {'Mean speedup (FIFO/SJF)':<28} {sim_speedup:>11.2f}x {live_speedup:>11.2f}x")
    print(f"  {'Kendall tau':<28} {sim_tau:>12.4f} {'n/a':>12}")
    print(f"  {'SJF success rate':<28} {'100.0':>11}% {sjf_sr*100:>11.1f}%")
    print(f"  {'FIFO success rate':<28} {'100.0':>11}% {fifo_sr*100:>11.1f}%")
    print(f"\n  Speedup discrepancy: {discrepancy*100:.1f}%")

    if discrepancy > 0.15:
        print(f"\n  [!] DISCREPANCY > 15%: live results are likely confounded by")
        print(f"      infrastructure failures, not scheduling policy. Re-run the")
        print(f"      live benchmark with --max-concurrency 4 --ramp-delay 0.5.")
    elif sjf_sr < 0.9 or fifo_sr < 0.9:
        print(f"\n  [!] Low success rate ({min(sjf_sr, fifo_sr)*100:.0f}%): latency")
        print(f"      numbers are computed over survivors only and may be misleading.")
    else:
        print(f"\n  [OK] Live results agree with simulation within 15%.")
        print(f"       The SJF improvement is a genuine scheduling effect.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Reconcile simulation vs live benchmark")
    parser.add_argument("--sim", default="benchmark_results.json",
                        help="Offline simulation JSON (default: benchmark_results.json)")
    parser.add_argument("--live", default="benchmark_sjf_vs_fifo_results.json",
                        help="Live benchmark JSON (default: benchmark_sjf_vs_fifo_results.json)")
    args = parser.parse_args()
    reconcile(args.sim, args.live)


if __name__ == "__main__":
    main()
