#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SJF vs FIFO Live Benchmark — GPU-Aware Scheduling with LTR Priority Queue

Both modes go through the LTR queue (same code path, no throttle).
The queue only reorders — concurrency is handled by vLLM continuous batching.

Test methodology:
  1. Warmup round to populate KV caches
  2. Interleaved rounds: SJF → FIFO → SJF → FIFO
  3. Average the two SJF and two FIFO rounds for fair comparison

Usage:
    python scripts/benchmark_sjf_vs_fifo.py
    python scripts/benchmark_sjf_vs_fifo.py --url http://192.168.1.100:8080
"""
import argparse
import io
import json
import os
import sqlite3
import sys
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

if sys.platform == "win32":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GATEWAY = "http://localhost:8080"
SCHEDULER = "http://localhost:8001"
USERNAME = "admin"
PASSWORD = "admin123"
INTERNAL_TOKEN = "internal-secret-change-me"
DB_PATH = os.path.join(BASE_DIR, "gateway", "gateway.db")

# ── 20 Prompts: long→medium→short (SJF reorders; FIFO keeps this order) ──
TEST_REQUESTS = [
    # Long (6)
    {"prompt": "Write a comprehensive essay on the impact of artificial intelligence on modern society, covering economic, social, and ethical implications", "max_tokens": 800, "category": "long"},
    {"prompt": "Provide a detailed comparison of Python, JavaScript, and Go as backend programming languages, including performance benchmarks and ecosystem", "max_tokens": 700, "category": "long"},
    {"prompt": "Explain the complete lifecycle of a web request from browser to server and back, including DNS resolution, TCP handshake, TLS negotiation, HTTP parsing, and response rendering", "max_tokens": 800, "category": "long"},
    {"prompt": "详细解释Kubernetes的架构设计，包括Pod、Service、Deployment、Ingress等核心概念，以及它们如何协同工作来管理容器化应用", "max_tokens": 700, "category": "long"},
    {"prompt": "写一篇详细的论文，讨论大语言模型在自然语言处理中的最新进展，包括预训练方法、微调策略、以及对下游任务的影响", "max_tokens": 800, "category": "long"},
    {"prompt": "Analyze the evolution of cloud computing from IaaS to serverless, covering the architectural shifts, trade-offs, and future directions", "max_tokens": 600, "category": "long"},
    # Medium (8)
    {"prompt": "Explain how neural networks work in a few paragraphs", "max_tokens": 250, "category": "medium"},
    {"prompt": "Compare REST and GraphQL APIs", "max_tokens": 250, "category": "medium"},
    {"prompt": "描述HTTP和HTTPS的主要区别", "max_tokens": 200, "category": "medium"},
    {"prompt": "What are the pros and cons of microservices?", "max_tokens": 300, "category": "medium"},
    {"prompt": "简述机器学习和深度学习的区别", "max_tokens": 200, "category": "medium"},
    {"prompt": "Summarize the key ideas behind containerization", "max_tokens": 200, "category": "medium"},
    {"prompt": "Explain the difference between TCP and UDP", "max_tokens": 250, "category": "medium"},
    {"prompt": "What is the theory of relativity? Explain briefly.", "max_tokens": 200, "category": "medium"},
    # Short (6)
    {"prompt": "Hi", "max_tokens": 50, "category": "short"},
    {"prompt": "What is 2+2?", "max_tokens": 50, "category": "short"},
    {"prompt": "一句话解释什么是人工智能", "max_tokens": 80, "category": "short"},
    {"prompt": "List three primary colors", "max_tokens": 60, "category": "short"},
    {"prompt": "简述递归的定义", "max_tokens": 80, "category": "short"},
    {"prompt": "Yes or no: is the earth round?", "max_tokens": 30, "category": "short"},
]

WARMUP_PROMPTS = [
    {"prompt": "简要介绍什么是云计算", "max_tokens": 100},
    {"prompt": "What is an API?", "max_tokens": 100},
    {"prompt": "列举两种编程语言", "max_tokens": 80},
]

# ── Colors ────────────────────────────────────────────────────────────────
GREEN, YELLOW, BLUE, RED, CYAN, BOLD, DIM, RESET = (
    "\033[92m", "\033[93m", "\033[94m", "\033[91m", "\033[96m",
    "\033[1m", "\033[2m", "\033[0m",
)
print_lock = threading.Lock()


def safe_print(*a, **kw):
    with print_lock:
        print(*a, **kw)


# ── API helpers ───────────────────────────────────────────────────────────


def login(base: str) -> str:
    r = requests.post(f"{base}/auth/login", data={"username": USERNAME, "password": PASSWORD}, timeout=10)
    r.raise_for_status()
    return r.json()["access_token"]


def set_strategy(sched: str, strategy: str):
    requests.put(f"{sched}/api/strategy", json={"strategy": strategy}, timeout=5,
                 headers={"x-internal-token": INTERNAL_TOKEN}).raise_for_status()


def configure_ltr(base: str, token: str, *, enabled: bool, predictor_type: str = "heuristic") -> dict:
    r = requests.put(f"{base}/api/admin/ltr",
                     json={"enabled": enabled, "predictor_type": predictor_type},
                     headers={"Authorization": f"Bearer {token}"}, timeout=10)
    r.raise_for_status()
    return r.json()


def check_nodes(sched: str) -> int:
    r = requests.get(f"{sched}/api/nodes", timeout=5, headers={"x-internal-token": INTERNAL_TOKEN})
    nodes = r.json()
    healthy = [n for n in nodes if n.get("status") == "healthy"]
    print(f"  {DIM}Nodes:{RESET}", end="")
    for n in nodes:
        c = GREEN if n["status"] == "healthy" else RED
        print(f"  {c}{n['node_id']}({n['status']}, {n.get('active_connections',0)}conns){RESET}", end="")
    print()
    return len(healthy)


def send_request(base: str, token: str, req: dict, idx: int) -> dict:
    headers = {"Authorization": f"Bearer {token}"}
    payload = {"model": "auto", "messages": [{"role": "user", "content": req["prompt"]}],
               "max_tokens": req["max_tokens"], "temperature": 0.7}
    t0 = time.time()
    try:
        r = requests.post(f"{base}/v1/chat/completions", json=payload, headers=headers, timeout=300)
        elapsed = time.time() - t0
        if r.status_code == 200:
            data = r.json()
            return {"idx": idx, "status": "ok", "latency": elapsed,
                    "tokens": data.get("usage", {}).get("total_tokens", 0),
                    "category": req.get("category", "warmup"), "max_tokens": req["max_tokens"],
                    "prompt": req["prompt"][:30]}
        return {"idx": idx, "status": f"HTTP {r.status_code}", "latency": elapsed,
                "tokens": 0, "category": req.get("category", "warmup"),
                "max_tokens": req["max_tokens"], "prompt": req["prompt"][:30]}
    except Exception as e:
        return {"idx": idx, "status": "error", "latency": time.time() - t0,
                "tokens": 0, "category": req.get("category", "warmup"),
                "max_tokens": req["max_tokens"], "prompt": req["prompt"][:30]}


# ── Metrics ───────────────────────────────────────────────────────────────


def pctl(arr: list[float], p: float) -> float:
    if not arr: return 0.0
    s = sorted(arr)
    return s[min(int(len(s) * p / 100), len(s) - 1)]


def compute_metrics(results: list[dict], label: str) -> dict:
    ok = [r for r in results if r["status"] == "ok"]
    if not ok:
        return {"policy": label, "total": len(results), "success": 0,
                "mean": 0, "p50": 0, "p95": 0, "short_mean": 0, "medium_mean": 0, "long_mean": 0, "total_tokens": 0}
    lats = [r["latency"] for r in ok]
    by_cat: dict[str, list[float]] = defaultdict(list)
    for r in ok:
        by_cat[r["category"]].append(r["latency"])
    return {
        "policy": label, "total": len(results), "success": len(ok),
        "mean": round(sum(lats) / len(lats), 3),
        "p50": round(pctl(lats, 50), 3), "p95": round(pctl(lats, 95), 3),
        "short_mean": round(sum(by_cat.get("short", [])) / max(len(by_cat.get("short", [])), 1), 3),
        "medium_mean": round(sum(by_cat.get("medium", [])) / max(len(by_cat.get("medium", [])), 1), 3),
        "long_mean": round(sum(by_cat.get("long", [])) / max(len(by_cat.get("long", [])), 1), 3),
        "total_tokens": sum(r["tokens"] for r in ok if isinstance(r["tokens"], (int, float))),
    }


def avg_metrics(ml: list[dict], label: str) -> dict:
    if not ml: return compute_metrics([], label)
    out = {"policy": label}
    for k in ("mean", "p50", "p95", "short_mean", "medium_mean", "long_mean"):
        vals = [m[k] for m in ml]
        out[k] = round(sum(vals) / len(vals), 3)
    out["success"] = ml[0].get("success", 0)
    out["total"] = ml[0].get("total", 0)
    out["total_tokens"] = ml[0].get("total_tokens", 0)
    # Average success rate across rounds.
    sr_vals = [m.get("success_rate", 0.0) for m in ml]
    out["success_rate"] = round(sum(sr_vals) / len(sr_vals), 4)
    return out


# ── Execution ─────────────────────────────────────────────────────────────


def run_warmup(base: str, token: str, max_concurrency: int, ramp_delay: float):
    print(f"\n  {DIM}── Warmup (max_concurrency={max_concurrency}, ramp={ramp_delay}s) ──{RESET}")
    with ThreadPoolExecutor(max_workers=max_concurrency) as pool:
        futs = []
        for i, r in enumerate(WARMUP_PROMPTS):
            futs.append(pool.submit(send_request, base, token, r, i))
            time.sleep(ramp_delay)
        for f in as_completed(futs):
            r = f.result()
            c = GREEN if r["status"] == "ok" else RED
            safe_print(f"    #{r['idx']}  {r['latency']:.1f}s  {c}{r['status']}{RESET}")
    print(f"  {DIM}Warmup done.{RESET}")


def run_round(
    base: str,
    token: str,
    reqs: list[dict],
    label: str,
    max_concurrency: int,
    ramp_delay: float,
) -> tuple[dict, list[dict]]:
    n = len(reqs)
    print(f"\n{BOLD}  ── {label} (concurrency={max_concurrency}, ramp={ramp_delay}s) ──{RESET}")
    results: list[dict] = []
    wall = time.time()
    # Bounded concurrency: cap workers at max_concurrency (was n=20, which
    # fired all requests at once and conflated scheduling policy with
    # concurrency collapse). Ramp delay spreads submissions so the LTR
    # queue has time to reorder rather than seeing a single burst.
    with ThreadPoolExecutor(max_workers=max_concurrency) as pool:
        futs = {}
        for i, r in enumerate(reqs):
            futs[pool.submit(send_request, base, token, r, i)] = i
            time.sleep(ramp_delay)
        for f in as_completed(futs):
            r = f.result()
            results.append(r)
            sc = GREEN if r["status"] == "ok" else RED
            cc = CYAN if r["category"] == "short" else YELLOW if r["category"] == "medium" else RED
            safe_print(f"  {r['idx']:>2} {cc}{r['category']:<8}{RESET} {r['max_tokens']:>5} {r['latency']:>6.1f}s {sc}{r['status']:<8}{RESET} {DIM}{r['prompt']}{RESET}")
    wt = time.time() - wall
    m = compute_metrics(results, label)
    m["wall_time"] = round(wt, 2)
    ok = [r for r in results if r["status"] == "ok"]
    success_rate = len(ok) / n if n else 0.0
    m["success_rate"] = round(success_rate, 4)
    print(f"  {BOLD}Stats:{RESET} wall={wt:.1f}s ok={GREEN}{len(ok)}/{n}{RESET} ({success_rate*100:.0f}%) mean={m['mean']:.1f}s short={m['short_mean']:.1f}s med={m['medium_mean']:.1f}s long={m['long_mean']:.1f}s")
    return m, results


def print_comparison(sjf: dict, fifo: dict):
    def d(s, f):
        if f == 0: return "N/A"
        p = (s - f) / f * 100
        return f"{GREEN if p < 0 else RED}{p:+.1f}%{RESET}"

    print(f"\n{BOLD}{'=' * 60}")
    print(f"  Final Comparison (averaged over 2 rounds each)")
    print(f"{'=' * 60}{RESET}\n")
    print(f"  {'Metric':<18} {'SJF':>8} {'FIFO':>8} {'Delta':>10}")
    print(f"  {'─' * 18} {'─' * 8} {'─' * 8} {'─' * 10}")

    # Success rate FIRST — if either policy is below 90%, the latency
    # comparison is confounded by concurrency collapse.
    sr_sjf = sjf.get("success_rate", 0.0)
    sr_fifo = fifo.get("success_rate", 0.0)
    print(f"  {'Success rate':<18} {sr_sjf*100:>7.1f}% {sr_fifo*100:>7.1f}% {d(sr_sjf, sr_fifo):>10}")

    for k, lab in [("mean", "Mean"), ("p50", "P50"), ("p95", "P95"),
                    ("short_mean", "Short"), ("medium_mean", "Medium"), ("long_mean", "Long")]:
        print(f"  {lab:<18} {sjf[k]:>7.1f}s {fifo[k]:>7.1f}s {d(sjf[k], fifo[k]):>10}")

    if sr_sjf < 0.9 or sr_fifo < 0.9:
        print(f"\n  {RED}{BOLD}WARNING: success rate below 90% — latency comparison may be")
        print(f"  confounded by infrastructure failures, not scheduling policy.{RESET}")

    if sjf["mean"] > 0 and fifo["mean"] > 0:
        r = fifo["mean"] / sjf["mean"]
        sr = fifo["short_mean"] / sjf["short_mean"] if sjf["short_mean"] > 0 else 0
        print(f"\n  {BOLD}Verdict:{RESET} SJF {r:.2f}x {'faster' if r > 1 else 'slower'} overall")
        if sr: print(f"           SJF {sr:.2f}x {'faster' if sr > 1 else 'slower'} for short requests")


# ── Main ──────────────────────────────────────────────────────────────────


def main():
    parser = argparse.ArgumentParser(description="SJF vs FIFO Benchmark")
    parser.add_argument("--url", default=GATEWAY)
    parser.add_argument("--sched", default=SCHEDULER)
    parser.add_argument("--cooldown", type=int, default=15)
    parser.add_argument("--max-concurrency", type=int, default=4,
                        help="Max concurrent requests per round (default: 4, matches LTR_MAX_CONCURRENT). "
                             "The old default of n=20 fired all requests at once and conflated "
                             "scheduling policy with concurrency collapse.")
    parser.add_argument("--ramp-delay", type=float, default=0.5,
                        help="Delay between request submissions in seconds (default: 0.5). "
                             "Gives the LTR queue time to reorder rather than seeing a single burst.")
    args = parser.parse_args()
    base = args.url.rstrip("/")
    sched = args.sched.rstrip("/")

    n_s = sum(1 for r in TEST_REQUESTS if r["category"] == "short")
    n_m = sum(1 for r in TEST_REQUESTS if r["category"] == "medium")
    n_l = sum(1 for r in TEST_REQUESTS if r["category"] == "long")
    print(f"\n{BOLD}{'=' * 60}")
    print(f"  SJF vs FIFO Benchmark  (bounded concurrency={args.max_concurrency})")
    print(f"{'=' * 60}{RESET}")
    print(f"  Requests:  {len(TEST_REQUESTS)} ({n_l}L/{n_m}M/{n_s}S)  arrival: long→short")
    print(f"  Rounds:    warmup + SJF/FIFO/SJF/FIFO (averaged)")
    print(f"  Concurrency: {args.max_concurrency}  ramp_delay: {args.ramp_delay}s")

    print(f"\n  {DIM}Login...{RESET}", end=" ", flush=True)
    try: token = login(base); print(f"{GREEN}OK{RESET}")
    except Exception as e: print(f"{RED}FAIL: {e}{RESET}"); return

    try: set_strategy(sched, "gpu_aware"); print(f"  {DIM}Strategy → gpu_aware{RESET}")
    except Exception: pass

    if check_nodes(sched) == 0: print(f"  {RED}No healthy nodes.{RESET}"); return

    print(f"\n  {DIM}Enabling LTR...{RESET}", end=" ")
    try:
        resp = configure_ltr(base, token, enabled=True, predictor_type="passthrough")
        print(f"{GREEN}OK{RESET} (loop={resp.get('dispatch_loop_running')})")
    except Exception as e: print(f"{RED}FAIL: {e}{RESET}"); return

    # Warmup
    run_warmup(base, token, args.max_concurrency, args.ramp_delay)
    print(f"\n  {DIM}Cooldown {args.cooldown}s...{RESET}")
    time.sleep(args.cooldown)

    # Interleaved: SJF → FIFO → SJF → FIFO
    rounds = [("SJF", "heuristic"), ("FIFO", "passthrough"),
              ("SJF", "heuristic"), ("FIFO", "passthrough")]
    sjf_m, fifo_m = [], []
    all_res = {}

    for i, (name, pred) in enumerate(rounds):
        try:
            resp = configure_ltr(base, token, enabled=True, predictor_type=pred)
            print(f"\n  {DIM}Round {i+1}/4: {name} (predictor={pred}, loop={resp.get('dispatch_loop_running')}){RESET}")
        except Exception as e: print(f"  {RED}Config failed: {e}{RESET}"); break

        m, res = run_round(
            base, token, TEST_REQUESTS, f"R{i+1} {name}",
            args.max_concurrency, args.ramp_delay,
        )
        (sjf_m if name == "SJF" else fifo_m).append(m)
        all_res[f"round{i+1}_{name.lower()}"] = res

        if i < len(rounds) - 1:
            print(f"\n  {DIM}Cooldown {args.cooldown}s...{RESET}")
            time.sleep(args.cooldown)

    # Compare
    if sjf_m and fifo_m:
        print_comparison(avg_metrics(sjf_m, "SJF"), avg_metrics(fifo_m, "FIFO"))

    try: configure_ltr(base, token, enabled=False)
    except Exception: pass

    out = {"sjf_rounds": sjf_m, "fifo_rounds": fifo_m,
           "sjf_avg": avg_metrics(sjf_m, "SJF") if sjf_m else None,
           "fifo_avg": avg_metrics(fifo_m, "FIFO") if fifo_m else None,
           "all_results": all_res}
    fname = "benchmark_sjf_vs_fifo_results.json"
    with open(fname, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2, ensure_ascii=False, default=str)
    print(f"\n  {DIM}Saved to {fname}{RESET}\n{DIM}Done.{RESET}\n")


if __name__ == "__main__":
    main()
