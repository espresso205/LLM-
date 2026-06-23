"""Train a Semantic Ranking model using ListMLE or ApproxNDCG loss.

Aligns with "Efficient LLM Scheduling by Learning to Rank" (NeurIPS 2024):
- Sentence-Transformer encodes prompt semantics → 384-dim embedding
- MLP head maps embeddings to ranking scores
- ListMLE loss (vectorized, matching paper) OR ApproxNDCG loss trains the ranking

Phase 3 enhancements over the baseline training script:
- Dropout (functional, applied between MLP layers during training only)
- Cosine LR schedule
- Weight decay
- Early stopping on validation Kendall's Tau (patience-based)
- ApproxNDCG loss as an alternative (directly optimizes the ranking metric)
- Best-checkpoint saving

Usage:
  python scripts/train_ltr_model.py --download-sharegpt       # download real data
  python scripts/train_ltr_model.py                            # train on ShareGPT
  python scripts/train_ltr_model.py --generate-synthetic       # synthetic test data
  python scripts/train_ltr_model.py --epochs 50 -n 32         # custom params
  python scripts/train_ltr_model.py --loss approxNDCG         # use ApproxNDCG loss
"""
import argparse
import json
import math
import random
import sys
from pathlib import Path

import torch
import torch.nn as nn
import torch.nn.functional as F

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gateway.app.predictor_ml import SemanticRankingModel, _ENCODER_NAME

_SHAREGPT_URL = "https://huggingface.co/datasets/anon8231489123/ShareGPT_Vicuna_unfiltered/resolve/main/ShareGPT_V3_unfiltered_cleaned_split.json"


# ── ListMLE loss (vectorized, matching paper) ──────────────────────────────


def list_mle_loss(scores: torch.Tensor, targets: torch.Tensor) -> torch.Tensor:
    """Vectorized ListMLE loss matching the paper's allRank implementation.

    1. Random shuffle for tie resolution (paper: torch.randperm)
    2. Sort by targets descending
    3. Compute log-sum-exp chain (vectorized cumsum)
    """
    n = scores.shape[0]
    if n < 2:
        return torch.tensor(0.0, requires_grad=True)

    # Random shuffle for tie resolution (paper does this)
    perm = torch.randperm(n)
    scores = scores[perm]
    targets = targets[perm]

    # Sort by targets descending
    sorted_indices = torch.argsort(targets, descending=True)
    sorted_scores = scores[sorted_indices]

    # Numerical stability: subtract max
    max_score = sorted_scores.max()
    stabilized = sorted_scores - max_score

    # Vectorized: cumsum of exp from right to left
    exp_scores = stabilized.exp()
    cumsum = torch.cumsum(exp_scores.flip(0), dim=0).flip(0)

    # ListMLE: -sum(log(cumsum + eps) - stabilized)
    loss = (torch.log(cumsum + 1e-10) - stabilized).sum()
    return loss


def approx_ndcg_loss(scores: torch.Tensor, targets: torch.Tensor, tau: float = 1.0) -> torch.Tensor:
    """Differentiable ApproxNDCG loss (Qin et al., JMLR 2010).

    Directly optimizes NDCG by replacing the non-differentiable rank function
    with a softmax-based soft rank. Unlike ListMLE (a likelihood surrogate),
    this aligns the training objective with the ranking quality metric itself.

    NDCG = DCG / IDCG, where DCG = sum(target_i / log2(rank_i + 1)).
    We minimize -NDCG.
    """
    n = scores.shape[0]
    if n < 2:
        return torch.tensor(0.0, requires_grad=True)

    # Pairwise difference matrix → soft rank via sigmoid sum.
    # soft_rank_i = 1 + sum_{j != i} sigmoid((s_j - s_i) / tau)
    diff = scores.unsqueeze(1) - scores.unsqueeze(0)  # (n, n): s_i - s_j
    # Mask out the diagonal (j == i) without an in-place op so autograd is happy.
    mask = 1.0 - torch.eye(n, device=scores.device, dtype=scores.dtype)
    soft_pairs = torch.sigmoid(-diff / tau) * mask
    soft_ranks = 1.0 + soft_pairs.sum(dim=1)  # (n,)

    # DCG weights: 1 / log2(rank + 1)
    discounts = 1.0 / torch.log2(soft_ranks + 1.0)

    # Gains from ground-truth targets (use 2^rel - 1 or just rel;
    # for token-count targets, linear gain is more appropriate).
    gains = targets.clamp(min=0.0)

    dcg = (gains * discounts).sum()

    # Ideal DCG: sort targets descending, compute with true ranks 1..n
    sorted_targets, _ = torch.sort(targets, descending=True)
    ideal_ranks = torch.arange(1, n + 1, dtype=torch.float32, device=scores.device)
    ideal_discounts = 1.0 / torch.log2(ideal_ranks + 1.0)
    idcg = (sorted_targets * ideal_discounts).sum()

    ndcg = dcg / (idcg + 1e-10)
    return -ndcg


# ── Data loading ────────────────────────────────────────────────────────────


def download_sharegpt(output_path: str, max_samples: int = 20000) -> None:
    """Download ShareGPT dataset and extract prompt + completion token counts."""
    print(f"Downloading ShareGPT dataset...")
    try:
        from datasets import load_dataset
        ds = load_dataset(
            "anon8231489123/ShareGPT_Vicuna_unfiltered",
            data_files="ShareGPT_V3_unfiltered_cleaned_split.json",
            split="train",
        )
    except Exception:
        # Fallback: direct download
        import urllib.request
        import json as _json
        print("Using direct download fallback...")
        tmp = "sharegpt_raw.json"
        urllib.request.urlretrieve(_SHAREGPT_URL, tmp)
        with open(tmp, encoding="utf-8") as f:
            raw = _json.load(f)
        records = []
        for conv in raw[:max_samples * 2]:
            if "conversations" not in conv:
                continue
            human_msgs = [t["value"] for t in conv["conversations"] if t.get("from") == "human"]
            gpt_msgs = [t["value"] for t in conv["conversations"] if t.get("from") == "gpt"]
            if human_msgs and gpt_msgs:
                prompt = human_msgs[-1]
                completion = gpt_msgs[-1]
                # Simple token count approximation (words * 1.3)
                comp_tokens = max(1, int(len(completion.split()) * 1.3))
                records.append({
                    "prompt": prompt,
                    "completion_tokens": comp_tokens,
                })
            if len(records) >= max_samples:
                break
        with open(output_path, "w", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        print(f"Saved {len(records)} samples → {output_path}")
        return

    records = []
    for item in ds:
        conversations = item.get("conversations", [])
        human_msgs = [t["value"] for t in conversations if t.get("from") == "human"]
        gpt_msgs = [t["value"] for t in conversations if t.get("from") == "gpt"]
        if human_msgs and gpt_msgs:
            prompt = human_msgs[-1]
            completion = gpt_msgs[-1]
            comp_tokens = max(1, int(len(completion.split()) * 1.3))
            records.append({"prompt": prompt, "completion_tokens": comp_tokens})
        if len(records) >= max_samples:
            break

    with open(output_path, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"Saved {len(records)} samples → {output_path}")


def generate_synthetic(path: str, n: int = 2000) -> None:
    """Generate synthetic data with realistic prompt texts."""
    rng = random.Random(42)
    short_prompts = [
        "Hi", "What is 2+2?", "Say hello", "Yes or no?", "Tell me a joke",
        "Define algorithm in one sentence", "What's the capital of France?",
        "Translate hello to French", "Give me three colors", "1+1=?",
    ]
    long_prompts = [
        "Write a comprehensive essay on the impact of artificial intelligence on modern society, covering economic, social, and ethical implications",
        "Provide a detailed comparison of Python, JavaScript, and Go as backend programming languages, including performance benchmarks and ecosystem",
        "Explain the complete lifecycle of a web request from browser to server and back, including DNS, TCP, TLS, HTTP, and response rendering",
        "Discuss the philosophical implications of consciousness in artificial systems and what it means for the future of AI",
    ]
    medium_prompts = [
        "Explain how neural networks work in a few paragraphs",
        "Compare REST and GraphQL APIs",
        "Describe the water cycle in detail",
        "What are the pros and cons of microservices?",
        "Summarize containerization in 200 words",
    ]
    records = []
    for i in range(n):
        r = rng.random()
        if r < 0.3:
            prompt = rng.choice(short_prompts)
            tokens = rng.randint(5, 50)
        elif r < 0.7:
            prompt = rng.choice(medium_prompts)
            tokens = rng.randint(50, 250)
        else:
            prompt = rng.choice(long_prompts)
            tokens = rng.randint(250, 800)
        records.append({"prompt": prompt, "completion_tokens": tokens})
    with open(path, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"Generated {n} synthetic samples → {path}")


def load_data(path: str) -> tuple[list[str], list[int]]:
    """Load JSONL → (prompt_texts, completion_token_counts)."""
    texts: list[str] = []
    tokens: list[int] = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            rec = json.loads(line.strip())
            prompt = rec.get("prompt", "")
            if not prompt:
                continue
            texts.append(prompt)
            tokens.append(int(rec.get("completion_tokens", 100)))
    return texts, tokens


# ── Kendall's tau ──────────────────────────────────────────────────────────


def kendall_tau(predicted: list[float], actual: list[float]) -> float:
    """Compute Kendall's tau (O(n^2) pairwise)."""
    n = len(predicted)
    if n < 2:
        return 0.0
    concordant = 0
    total = 0
    for i in range(n):
        for j in range(i + 1, n):
            total += 1
            p = (predicted[i] > predicted[j]) - (predicted[i] < predicted[j])
            a = (actual[i] > actual[j]) - (actual[i] < actual[j])
            if p == a:
                concordant += 1
    return (2.0 * concordant / total) - 1.0


# ── Training ────────────────────────────────────────────────────────────────


def _mlp_forward_with_dropout(mlp: nn.Sequential, embs: torch.Tensor, dropout_p: float) -> torch.Tensor:
    """Apply the MLP with functional dropout between layers.

    We use functional dropout instead of ``nn.Dropout`` modules so the
    ``Sequential`` state_dict keys stay identical to the dropout-free model.
    This keeps old checkpoints loadable without migration.
    """
    x = F.relu(mlp[0](embs))
    if dropout_p > 0:
        x = F.dropout(x, p=dropout_p, training=True)
    x = F.relu(mlp[2](x))
    if dropout_p > 0:
        x = F.dropout(x, p=dropout_p, training=True)
    return mlp[4](x).squeeze(-1)


def train(
    data_path: str,
    output_path: str,
    epochs: int,
    batch_size: int,
    loss_name: str = "listMLE",
    dropout: float = 0.1,
    lr: float = 5e-4,
    weight_decay: float = 1e-4,
    patience: int = 10,
) -> None:
    texts, targets = load_data(data_path)
    n = len(texts)
    print(f"Loaded {n} samples from {data_path}")
    print(f"Loss: {loss_name}  dropout: {dropout}  lr: {lr}  wd: {weight_decay}")

    if n < batch_size:
        batch_size = n

    print(f"Pre-computing embeddings with {_ENCODER_NAME}...")
    model = SemanticRankingModel()
    # Pre-compute all embeddings in batches to avoid OOM
    emb_batches: list[torch.Tensor] = []
    encode_batch = 64
    for start in range(0, n, encode_batch):
        batch_texts = texts[start:start + encode_batch]
        emb_batches.append(model.encode(batch_texts))
        pct = min(100, int((start + encode_batch) / n * 100))
        if pct % 25 == 0:
            print(f"  Encoding: {pct}%")
    all_embeddings = torch.cat(emb_batches, dim=0)
    print(f"Embeddings shape: {all_embeddings.shape}")

    all_targets = torch.tensor(targets, dtype=torch.float32)

    # Split 90/10 — SEEDED split so eval_kendall.py can reproduce the exact
    # same val_idx and guarantee zero overlap with the train set.
    # Without a fixed seed, eval_kendall.py's independent shuffle would sample
    # a different 10% that leaks training samples into the eval set.
    split_seed = 42
    rng = random.Random(split_seed)
    indices = list(range(n))
    rng.shuffle(indices)
    split = int(n * 0.9)
    train_idx = indices[:split]
    val_idx = indices[split:]

    train_idx_t = torch.tensor(train_idx, dtype=torch.long)
    val_idx_t = torch.tensor(val_idx, dtype=torch.long)
    train_embs = all_embeddings[train_idx_t]
    train_targets = all_targets[train_idx_t]
    val_embs = all_embeddings[val_idx_t]
    val_targets_list = [targets[i] for i in val_idx]

    loss_fn = list_mle_loss if loss_name == "listMLE" else approx_ndcg_loss

    optimizer = torch.optim.Adam(
        model.mlp.parameters(), lr=lr, weight_decay=weight_decay
    )
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=epochs)

    best_tau = -2.0
    best_state = None
    epochs_without_improvement = 0
    tau_history: list[float] = []      # per-epoch val tau (for plotting)
    loss_history: list[float] = []     # per-epoch avg train loss (for plotting)

    for epoch in range(1, epochs + 1):
        model.mlp.train()
        perm = torch.randperm(len(train_idx))
        epoch_loss = 0.0
        n_batches = 0

        for start in range(0, len(perm), batch_size):
            batch_perm = perm[start:start + batch_size]
            embs = train_embs[batch_perm]
            tgt = train_targets[batch_perm]

            scores = _mlp_forward_with_dropout(model.mlp, embs, dropout)
            loss = loss_fn(scores, tgt)
            optimizer.zero_grad()
            loss.backward()
            optimizer.step()

            epoch_loss += loss.item()
            n_batches += 1

        scheduler.step()
        avg_loss = epoch_loss / max(n_batches, 1)

        # Validate every epoch (cheap — embeddings are precomputed).
        model.mlp.eval()
        with torch.no_grad():
            val_scores = model.mlp(val_embs).squeeze(-1).tolist()
        tau = kendall_tau(val_scores, val_targets_list)
        tau_history.append(tau)
        loss_history.append(avg_loss)

        improved = tau > best_tau
        if improved:
            best_tau = tau
            best_state = {k: v.clone() for k, v in model.mlp.state_dict().items()}
            epochs_without_improvement = 0
        else:
            epochs_without_improvement += 1

        if epoch % 5 == 0 or epoch == 1 or improved:
            print(
                f"Epoch {epoch:3d}/{epochs}  loss={avg_loss:.4f}  "
                f"val_tau={tau:.4f}  best={best_tau:.4f}  "
                f"lr={scheduler.get_last_lr()[0]:.6f}"
            )

        if epochs_without_improvement >= patience:
            print(f"Early stopping at epoch {epoch} (patience={patience})")
            break

    # Restore best checkpoint.
    if best_state is not None:
        model.mlp.load_state_dict(best_state)
    print(f"\nBest validation Kendall's tau: {best_tau:.4f}")

    # Save (only MLP weights — encoder is re-loaded from HF at inference time).
    # val_idx is persisted so eval_kendall.py can reproduce the exact same
    # held-out set and guarantee zero train/eval overlap.
    torch.save({
        "architecture": "semantic",
        "encoder_name": _ENCODER_NAME,
        "mlp_state": model.mlp.state_dict(),
        "loss": loss_name,
        "val_kendall_tau": best_tau,
        "val_idx": val_idx,
        "train_idx": train_idx,
        "split_seed": split_seed,
        "tau_history": tau_history,
        "loss_history": loss_history,
        "epochs_run": len(tau_history),
        "dropout": dropout,
        "lr": lr,
    }, output_path)
    print(f"Model saved to {output_path}")


# ── CLI ────────────────────────────────────────────────────────────────────


def main() -> None:
    parser = argparse.ArgumentParser(description="Train Semantic LTR Model")
    parser.add_argument("--data", default="sharegpt_train.jsonl", help="JSONL training data")
    parser.add_argument("--output", default="ltr_model.pt", help="Output model path")
    parser.add_argument("--epochs", type=int, default=50)
    parser.add_argument("-n", "--batch-size", type=int, default=32)
    parser.add_argument("--loss", choices=["listMLE", "approxNDCG"], default="listMLE",
                        help="Loss function (default: listMLE)")
    parser.add_argument("--dropout", type=float, default=0.1,
                        help="Functional dropout between MLP layers (default: 0.1)")
    parser.add_argument("--lr", type=float, default=5e-4,
                        help="Adam learning rate (default: 5e-4)")
    parser.add_argument("--weight-decay", type=float, default=1e-4,
                        help="Adam weight decay (default: 1e-4)")
    parser.add_argument("--patience", type=int, default=10,
                        help="Early-stopping patience on val Kendall's Tau (default: 10)")
    parser.add_argument("--download-sharegpt", action="store_true",
                        help="Download ShareGPT dataset")
    parser.add_argument("--generate-synthetic", action="store_true",
                        help="Generate synthetic data for testing")
    parser.add_argument("--max-samples", type=int, default=50000,
                        help="Max samples to download from ShareGPT")
    args = parser.parse_args()

    if args.download_sharegpt:
        download_sharegpt(args.data, args.max_samples)
        return

    if args.generate_synthetic:
        generate_synthetic(args.data)
        return

    train(
        args.data,
        args.output,
        args.epochs,
        args.batch_size,
        loss_name=args.loss,
        dropout=args.dropout,
        lr=args.lr,
        weight_decay=args.weight_decay,
        patience=args.patience,
    )


if __name__ == "__main__":
    main()
