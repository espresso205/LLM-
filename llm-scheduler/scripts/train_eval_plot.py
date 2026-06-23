#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Train listMLE + approxNDCG models, evaluate both on the SAME disjoint
held-out set, and emit comparison plots.

Pipeline (single command, reproducible):
  1. Load sharegpt_train.jsonl once, compute embeddings once.
  2. Seeded 90/10 split — train_idx and val_idx are fixed across both models
     so the comparison is apples-to-apples AND the eval set is guaranteed
     disjoint from training (no leakage).
  3. Train model A (listMLE, new params) and model B (approxNDCG).
  4. Evaluate both on val_idx; compute Kendall's tau + NDCG@5.
  5. Plot:
       - training-curve.png  : per-epoch val tau for both losses
       - loss-curve.png      : per-epoch training loss for both losses
       - tau-bar.png         : final eval tau bar chart (listMLE vs approxNDCG vs baseline-0.7194)

Usage:
    python scripts/train_eval_plot.py                    # 20 epochs, default
    python scripts/train_eval_plot.py --epochs 30        # longer
    python scripts/train_eval_plot.py --max-samples 5000 # subset for speed
"""
import argparse
import json
import os
import random
import sys
from pathlib import Path

# UTF-8 on Windows console
if sys.platform == "win32":
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import matplotlib
matplotlib.use("Agg")  # headless
import matplotlib.pyplot as plt
import torch

from gateway.app.predictor_ml import SemanticRankingModel, _ENCODER_NAME, LTRPredictor
from train_ltr_model import (
    load_data,
    kendall_tau,
    list_mle_loss,
    approx_ndcg_loss,
    _mlp_forward_with_dropout,
)

# ndcg_at_k is defined in eval_kendall.py; replicate locally to avoid asyncio-timeout
# issues when importing that module's torch.load on cold cache.
def ndcg_at_k(predicted_scores, targets, k=5):
    n = len(predicted_scores)
    if n == 0:
        return 0.0
    pred_order = sorted(range(n), key=lambda i: predicted_scores[i], reverse=True)[:k]
    dcg = sum(max(0.0, targets[idx]) / (r + 1) for r, idx in enumerate(pred_order))
    ideal_order = sorted(range(n), key=lambda i: targets[i], reverse=True)[:k]
    idcg = sum(max(0.0, targets[idx]) / (r + 1) for r, idx in enumerate(ideal_order))
    return dcg / idcg if idcg > 0 else 0.0


SPLIT_SEED = 42
OUT_DIR = "report/output/images"
MODEL_DIR = "."


def seeded_split(n: int, val_frac: float = 0.1):
    rng = random.Random(SPLIT_SEED)
    idx = list(range(n))
    rng.shuffle(idx)
    cut = int(n * (1.0 - val_frac))
    return idx[:cut], idx[cut:]


def train_one(
    loss_name: str,
    all_embeddings: torch.Tensor,
    all_targets: torch.Tensor,
    texts: list[str],
    targets: list[int],
    train_idx: list[int],
    val_idx: list[int],
    epochs: int,
    batch_size: int,
    lr: float,
    weight_decay: float,
    dropout: float,
    patience: int,
) -> dict:
    """Train a single model; return checkpoint dict + histories."""
    train_idx_t = torch.tensor(train_idx, dtype=torch.long)
    val_idx_t = torch.tensor(val_idx, dtype=torch.long)
    train_embs = all_embeddings[train_idx_t]
    train_targets = all_targets[train_idx_t]
    val_embs = all_embeddings[val_idx_t]
    val_targets_list = [targets[i] for i in val_idx]

    model = SemanticRankingModel()
    loss_fn = list_mle_loss if loss_name == "listMLE" else approx_ndcg_loss
    optimizer = torch.optim.Adam(model.mlp.parameters(), lr=lr, weight_decay=weight_decay)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=epochs)

    best_tau = -2.0
    best_state = None
    no_improve = 0
    tau_hist, loss_hist = [], []

    for epoch in range(1, epochs + 1):
        model.mlp.train()
        perm = torch.randperm(len(train_idx))
        epoch_loss, n_batches = 0.0, 0
        for start in range(0, len(perm), batch_size):
            bp = perm[start:start + batch_size]
            scores = _mlp_forward_with_dropout(model.mlp, train_embs[bp], dropout)
            loss = loss_fn(scores, train_targets[bp])
            optimizer.zero_grad()
            loss.backward()
            optimizer.step()
            epoch_loss += loss.item()
            n_batches += 1
        scheduler.step()

        model.mlp.eval()
        with torch.no_grad():
            vscores = model.mlp(val_embs).squeeze(-1).tolist()
        tau = kendall_tau(vscores, val_targets_list)
        tau_hist.append(tau)
        loss_hist.append(epoch_loss / max(n_batches, 1))

        if tau > best_tau:
            best_tau = tau
            best_state = {k: v.clone() for k, v in model.mlp.state_dict().items()}
            no_improve = 0
        else:
            no_improve += 1

        if epoch % 5 == 0 or epoch == 1 or no_improve == 0:
            print(f"  [{loss_name}] epoch {epoch:3d}/{epochs}  "
                  f"loss={loss_hist[-1]:.4f}  val_tau={tau:.4f}  best={best_tau:.4f}",
                  flush=True)

        if no_improve >= patience:
            print(f"  [{loss_name}] early stop at epoch {epoch} (patience={patience})")
            break

    if best_state is not None:
        model.mlp.load_state_dict(best_state)

    return {
        "mlp_state": model.mlp.state_dict(),
        "loss": loss_name,
        "val_kendall_tau": best_tau,
        "tau_history": tau_hist,
        "loss_history": loss_hist,
        "epochs_run": len(tau_hist),
    }


def evaluate_on_val(model, val_embs, val_targets):
    """Compute tau + NDCG@5 on the held-out val set."""
    model.mlp.eval()
    with torch.no_grad():
        scores = model.mlp(val_embs).squeeze(-1).tolist()
    tau = kendall_tau(scores, val_targets)
    ndcg = ndcg_at_k(scores, val_targets, k=5)
    return tau, ndcg


def plot_curves(results: dict, out_dir: str):
    os.makedirs(out_dir, exist_ok=True)

    # ── Training curves: val tau vs epoch ────────────────────────────────
    fig, ax = plt.subplots(figsize=(8, 5))
    for label, res in results.items():
        ax.plot(range(1, len(res["tau_history"]) + 1),
                res["tau_history"], marker="o", label=label, linewidth=2)
    ax.axhline(0.7194, color="red", linestyle="--", alpha=0.6,
               label="old impl reported (tau=0.7194, different val set)")
    ax.axhline(0.93, color="green", linestyle=":", alpha=0.6,
               label="paper target (tau~0.93)")
    ax.set_xlabel("Epoch")
    ax.set_ylabel("Validation Kendall's tau")
    ax.set_title("LTR Training Curves on SAME disjoint val set (seed=42, no leakage)")
    ax.legend(fontsize=9)
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    fig.savefig(os.path.join(out_dir, "ltr_training_curves.png"), dpi=150)
    plt.close(fig)
    print(f"  -> {out_dir}/ltr_training_curves.png")

    # ── Loss curves ──────────────────────────────────────────────────────
    fig, ax = plt.subplots(figsize=(8, 5))
    for label, res in results.items():
        ax.plot(range(1, len(res["loss_history"]) + 1),
                res["loss_history"], marker="s", label=label, linewidth=2)
    ax.set_xlabel("Epoch")
    ax.set_ylabel("Training loss")
    ax.set_title("Training Loss Curves (listMLE vs NDCG differ in scale; compare trends)")
    ax.legend(fontsize=9)
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    fig.savefig(os.path.join(out_dir, "ltr_loss_curves.png"), dpi=150)
    plt.close(fig)
    print(f"  -> {out_dir}/ltr_loss_curves.png")

    # ── Final eval tau bar chart ─────────────────────────────────────────
    fig, ax = plt.subplots(figsize=(8, 5))
    labels = list(results.keys())
    taus = [results[k]["eval_tau"] for k in labels]
    colors = ["#9e9e9e", "#2196f3", "#ff9800"][:len(labels)]
    bars = ax.bar(labels, taus, color=colors, edgecolor="black", linewidth=0.8)
    for bar, tau in zip(bars, taus):
        ax.text(bar.get_x() + bar.get_width() / 2, bar.get_height() + 0.01,
                f"tau={tau:.4f}", ha="center", fontsize=11, fontweight="bold")
    ax.axhline(0.93, color="green", linestyle=":", alpha=0.6, label="paper target tau~0.93")
    ax.set_ylabel("Kendall's tau (held-out val set, no train leakage)")
    ax.set_title("LTR Ranking Quality: baseline vs new training params")
    ax.set_ylim(0, 1.05)
    ax.legend()
    ax.grid(True, axis="y", alpha=0.3)
    plt.xticks(rotation=15, ha="right")
    fig.tight_layout()
    fig.savefig(os.path.join(out_dir, "ltr_tau_comparison.png"), dpi=150)
    plt.close(fig)
    print(f"  -> {out_dir}/ltr_tau_comparison.png")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", default="sharegpt_train.jsonl")
    parser.add_argument("--epochs", type=int, default=30)
    parser.add_argument("--batch-size", type=int, default=32)
    parser.add_argument("--max-samples", type=int, default=0,
                        help="0 = all; otherwise subsample for speed")
    parser.add_argument("--lr", type=float, default=5e-4)
    parser.add_argument("--weight-decay", type=float, default=1e-4)
    parser.add_argument("--dropout", type=float, default=0.1)
    parser.add_argument("--patience", type=int, default=10)
    parser.add_argument("--out-dir", default=OUT_DIR)
    parser.add_argument("--include-baseline", action="store_true", default=True,
                        help="Also train baseline (old hyperparams) for fair comparison")
    args = parser.parse_args()

    print(f"Loading data: {args.data}", flush=True)
    texts, targets = load_data(args.data)
    if args.max_samples and len(texts) > args.max_samples:
        texts, targets = texts[:args.max_samples], targets[:args.max_samples]
    n = len(texts)
    print(f"  {n} samples", flush=True)

    train_idx, val_idx = seeded_split(n)
    print(f"  split (seed={SPLIT_SEED}): train={len(train_idx)} val={len(val_idx)}", flush=True)
    print(f"  overlap check: {len(set(train_idx) & set(val_idx))} samples in both (must be 0)", flush=True)

    print(f"Computing embeddings with {_ENCODER_NAME} ...", flush=True)
    encoder_model = SemanticRankingModel()
    emb_batches = []
    BS = 64
    for s in range(0, n, BS):
        emb_batches.append(encoder_model.encode(texts[s:s + BS]))
        pct = min(100, int((s + BS) / n * 100))
        if pct % 25 == 0:
            print(f"    {pct}%", flush=True)
    all_embeddings = torch.cat(emb_batches, dim=0)
    all_targets = torch.tensor(targets, dtype=torch.float32)
    val_idx_t = torch.tensor(val_idx, dtype=torch.long)
    val_embs = all_embeddings[val_idx_t]
    val_targets_list = [targets[i] for i in val_idx]

    # Build the training plan. The "baseline" variant reproduces the OLD
    # hyperparameters on the SAME seeded split — this is the only honest way
    # to attribute any tau change to the new params rather than to the split.
    plan = []
    if args.include_baseline:
        plan.append({
            "label": "baseline (old params)",
            "loss": "listMLE", "lr": 1e-3, "weight_decay": 0.0,
            "dropout": 0.0, "epochs": 20, "patience": 999,
        })
    plan.extend([
        {"label": "listMLE (new params)", "loss": "listMLE",
         "lr": args.lr, "weight_decay": args.weight_decay,
         "dropout": args.dropout, "epochs": args.epochs, "patience": args.patience},
        {"label": "approxNDCG (new params)", "loss": "approxNDCG",
         "lr": args.lr, "weight_decay": args.weight_decay,
         "dropout": args.dropout, "epochs": args.epochs, "patience": args.patience},
    ])

    results = {}
    for cfg in plan:
        print(f"\n{'='*50}\n  Training: {cfg['label']}\n{'='*50}", flush=True)
        ckpt = train_one(
            cfg["loss"], all_embeddings, all_targets, texts, targets,
            train_idx, val_idx,
            cfg["epochs"], args.batch_size, cfg["lr"], cfg["weight_decay"],
            cfg["dropout"], cfg["patience"],
        )

        model = SemanticRankingModel()
        model.mlp.load_state_dict(ckpt["mlp_state"])
        eval_tau, eval_ndcg = evaluate_on_val(model, val_embs, val_targets_list)
        ckpt["eval_tau"] = eval_tau
        ckpt["eval_ndcg5"] = eval_ndcg
        ckpt["label"] = cfg["label"]
        results[cfg["label"]] = ckpt
        print(f"  -> {cfg['label']}: train tau={ckpt['val_kendall_tau']:.4f}  "
              f"eval tau={eval_tau:.4f}  NDCG@5={eval_ndcg:.4f}", flush=True)

    # Save the new-param models with val_idx for eval_kendall.py reproducibility.
    for label, res in results.items():
        if "old params" in label:
            continue
        loss_slug = res["loss"].lower()
        out_path = os.path.join(MODEL_DIR, f"ltr_model_{loss_slug}.pt")
        torch.save({
            "architecture": "semantic",
            "encoder_name": _ENCODER_NAME,
            "mlp_state": res["mlp_state"],
            "loss": res["loss"],
            "val_kendall_tau": res["val_kendall_tau"],
            "val_idx": val_idx,
            "train_idx": train_idx,
            "split_seed": SPLIT_SEED,
            "tau_history": res["tau_history"],
            "loss_history": res["loss_history"],
            "epochs_run": res["epochs_run"],
            "dropout": args.dropout,
            "lr": args.lr,
        }, out_path)
        print(f"  saved -> {out_path}", flush=True)

    print(f"\n{'='*50}\n  Generating plots\n{'='*50}", flush=True)
    plot_curves(results, args.out_dir)

    summary = {
        "split_seed": SPLIT_SEED,
        "n_train": len(train_idx),
        "n_val": len(val_idx),
        "overlap": len(set(train_idx) & set(val_idx)),
        "results": {
            k: {
                "train_tau": round(v["val_kendall_tau"], 4),
                "eval_tau": round(v["eval_tau"], 4),
                "eval_ndcg5": round(v["eval_ndcg5"], 4),
                "epochs_run": v["epochs_run"],
            }
            for k, v in results.items()
        },
    }
    summary_path = os.path.join(args.out_dir, "ltr_comparison.json")
    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)
    print(f"  -> {summary_path}")
    print("\nDONE.")


if __name__ == "__main__":
    main()
