#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Standalone evaluator for trained LTR models.

Loads a model checkpoint, runs it on a held-out split of a JSONL dataset, and
prints Kendall's Tau + NDCG@5. Used for the thesis ablation table comparing
listMLE vs approxNDCG losses.

Usage:
    python scripts/eval_kendall.py --model ltr_model.pt
    python scripts/eval_kendall.py --model ltr_model_ndcg.pt --data sharegpt_train.jsonl
    python scripts/eval_kendall.py --model ltr_model.pt --split 0.1  # last 10% as held-out
"""
import argparse
import json
import random
import sys
from pathlib import Path

import torch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gateway.app.predictor_ml import LTRPredictor, _ENCODER_NAME, SemanticRankingModel
from train_ltr_model import kendall_tau, load_data


def ndcg_at_k(predicted_scores: list[float], targets: list[float], k: int = 5) -> float:
    """NDCG@k: normalized discounted cumulative gain."""
    n = len(predicted_scores)
    if n == 0:
        return 0.0

    # Rank by predicted scores descending.
    pred_order = sorted(range(n), key=lambda i: predicted_scores[i], reverse=True)
    top_k_pred = pred_order[:k]

    dcg = 0.0
    for rank_pos, idx in enumerate(top_k_pred):
        gain = max(0.0, targets[idx])
        dcg += gain / (rank_pos + 1)  # simplified: 1/log2(rank+2) ≈ 1/(rank+1) for small ranks

    # Ideal: rank by targets descending.
    ideal_order = sorted(range(n), key=lambda i: targets[i], reverse=True)
    top_k_ideal = ideal_order[:k]
    idcg = 0.0
    for rank_pos, idx in enumerate(top_k_ideal):
        gain = max(0.0, targets[idx])
        idcg += gain / (rank_pos + 1)

    return dcg / idcg if idcg > 0 else 0.0


def evaluate(model_path: str, data_path: str, split: float, seed: int) -> None:
    print(f"Loading model: {model_path}")
    predictor = LTRPredictor(model_path)

    print(f"Loading data: {data_path}")
    texts, targets = load_data(data_path)
    n = len(texts)
    print(f"  {n} samples loaded")

    # Reproducible held-out split: take the LAST fraction after shuffling.
    rng = random.Random(seed)
    indices = list(range(n))
    rng.shuffle(indices)
    held_out_start = int(n * (1.0 - split))
    held_out_idx = indices[held_out_start:]
    print(f"  Evaluating on {len(held_out_idx)} held-out samples ({split*100:.0f}%)")

    # Run inference.
    predicted_scores: list[float] = []
    actual_targets: list[float] = []
    for i in held_out_idx:
        body = {"messages": [{"role": "user", "content": texts[i]}]}
        score = predictor.predict(body)
        predicted_scores.append(score)
        actual_targets.append(float(targets[i]))

    tau = kendall_tau(predicted_scores, actual_targets)
    ndcg5 = ndcg_at_k(predicted_scores, actual_targets, k=5)

    # Read training metadata from checkpoint.
    ckpt = torch.load(model_path, map_location="cpu", weights_only=False)
    loss_name = ckpt.get("loss", "unknown")
    train_tau = ckpt.get("val_kendall_tau", None)

    print(f"\n{'='*50}")
    print(f"  Model:    {model_path}")
    print(f"  Loss:     {loss_name}")
    print(f"  Train τ:  {train_tau if train_tau is not None else 'N/A'}")
    print(f"  Eval τ:   {tau:.4f}")
    print(f"  NDCG@5:   {ndcg5:.4f}")
    print(f"{'='*50}")

    # JSON line for scripted aggregation.
    print(json.dumps({
        "model": model_path,
        "loss": loss_name,
        "eval_kendall_tau": round(tau, 4),
        "eval_ndcg_at_5": round(ndcg5, 4),
        "n_samples": len(held_out_idx),
    }))


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate LTR model ranking quality")
    parser.add_argument("--model", required=True, help="Path to .pt checkpoint")
    parser.add_argument("--data", default="sharegpt_train.jsonl", help="JSONL dataset")
    parser.add_argument("--split", type=float, default=0.1,
                        help="Fraction of data to use as held-out (default: 0.1)")
    parser.add_argument("--seed", type=int, default=42, help="Random seed for split")
    args = parser.parse_args()
    evaluate(args.model, args.data, args.split, args.seed)


if __name__ == "__main__":
    main()
