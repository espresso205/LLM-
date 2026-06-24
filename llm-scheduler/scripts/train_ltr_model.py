"""Train a Semantic Ranking model using ListMLE loss.

Aligns with "Efficient LLM Scheduling by Learning to Rank" (NeurIPS 2024):
- Sentence-Transformer encodes prompt semantics → 384-dim embedding
- MLP head maps embeddings to ranking scores
- ListMLE loss (vectorized, matching paper) trains the ranking

Usage:
  python scripts/train_ltr_model.py --download-sharegpt       # download real data
  python scripts/train_ltr_model.py                            # train on ShareGPT
  python scripts/train_ltr_model.py --generate-synthetic       # synthetic test data
  python scripts/train_ltr_model.py --epochs 20 -n 32         # custom params
"""
import argparse
import json
import random
import sys
from pathlib import Path

import torch
import torch.nn as nn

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


# ── Label transformation (matching vllm-ltr trainer.py __len2label__) ──────

def len2label(length: int, label_max_length: int = 8192, label_group_size: int = 10) -> int:
    """Convert output length to a ranking label.

    Paper's formula (vllm-ltr trainer.py __len2label__):
        label = label_max_length // group_size - min(label_max_length, length) // group_size

    Shorter output -> higher label -> ranked first by listMLE (descending sort).
    The group_size buckets adjacent lengths so 290 vs 310 tokens are in the
    same bucket (no spurious ranking signal from noise).
    """
    return label_max_length // label_group_size - min(label_max_length, length) // label_group_size


# ── Training ────────────────────────────────────────────────────────────────


def train(
    data_path: str,
    output_path: str,
    epochs: int,
    batch_size: int,
    lr: float = 1e-3,
    weight_decay: float = 0.01,
    label_group_size: int = 10,
    label_max_length: int = 8192,
    plot: bool = True,
) -> None:
    """Train following the paper's exact methodology (vllm-ltr trainer.py).

    Key differences from the naive approach:
    - REVERSED length-to-label transformation (shorter = higher label)
    - SEQUENTIAL 90/10 split (first 90% train, last 10% test — no shuffle,
      matching the paper's `dataset[:int(0.9*len)]`)
    - scipy.stats.kendalltau (tau-b with proper tie handling, matching paper)
    - Label bucketing via label_group_size (reduces near-equal-length noise)
    """
    from scipy.stats import kendalltau as scipy_kendalltau

    texts, targets = load_data(data_path)
    n = len(texts)
    print(f"Loaded {n} samples from {data_path}")

    if n < batch_size:
        batch_size = n

    print(f"Pre-computing embeddings with {_ENCODER_NAME}...")
    model = SemanticRankingModel()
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

    # Paper's label transformation: shorter -> higher label.
    all_labels = torch.tensor(
        [len2label(t, label_max_length, label_group_size) for t in targets],
        dtype=torch.float32,
    )

    # SEQUENTIAL 90/10 split — NO shuffle, matching the paper exactly.
    # The paper does: train = dataset[:int(0.9*len)], test = dataset[int(0.9*len):]
    split = int(n * 0.9)
    print(f"Sequential split: train=[0:{split}] test=[{split}:{n}] (no shuffle, matches paper)")
    train_embs = all_embeddings[:split]
    train_labels = all_labels[:split]
    val_embs = all_embeddings[split:]
    val_labels_list = all_labels[split:].tolist()

    optimizer = torch.optim.Adam(model.mlp.parameters(), lr=lr, weight_decay=weight_decay)

    tau_history: list[float] = []
    loss_history: list[float] = []

    for epoch in range(1, epochs + 1):
        model.mlp.train()
        perm = torch.randperm(split)
        epoch_loss = 0.0
        n_batches = 0

        for start in range(0, len(perm), batch_size):
            batch_perm = perm[start:start + batch_size]
            embs = train_embs[batch_perm]
            tgt = train_labels[batch_perm]

            scores = model.mlp(embs)
            loss = list_mle_loss(scores, tgt)
            optimizer.zero_grad()
            loss.backward()
            optimizer.step()

            epoch_loss += loss.item()
            n_batches += 1

        avg_loss = epoch_loss / max(n_batches, 1)
        loss_history.append(avg_loss)

        # Evaluate with scipy kendalltau (tau-b, matching the paper).
        model.mlp.eval()
        with torch.no_grad():
            val_scores = model.mlp(val_embs).squeeze(-1).tolist()
        tau_val, p_val = scipy_kendalltau(val_scores, val_labels_list)
        if tau_val != tau_val:  # NaN check
            tau_val = 0.0
        tau_history.append(tau_val)

        if epoch % 5 == 0 or epoch == 1:
            print(f"Epoch {epoch:3d}/{epochs}  loss={avg_loss:.4f}  "
                  f"val_tau={tau_val:.4f}  (paper ref: ShareGPT 350M=0.55, lmsys 350M=0.62)")

    best_tau = max(tau_history) if tau_history else 0.0
    best_epoch = (tau_history.index(best_tau) + 1) if tau_history else 0
    print(f"\nBest Kendall's tau: {best_tau:.4f} at epoch {best_epoch}")
    print(f"Paper reference: ShareGPT/LTR tau=0.55 (350M model), lmsys/LTR tau=0.62 (350M model)")
    print(f"Our model: frozen all-MiniLM-L6-v2 (22M) + MLP (~0.2M trainable params)")

    # Save model + metadata.
    torch.save({
        "architecture": "semantic",
        "encoder_name": _ENCODER_NAME,
        "mlp_state": model.mlp.state_dict(),
        "val_kendall_tau": best_tau,
        "tau_history": tau_history,
        "loss_history": loss_history,
        "label_group_size": label_group_size,
        "label_max_length": label_max_length,
        "split_method": "sequential_90_10",
        "eval_metric": "scipy_kendalltau_b",
    }, output_path)
    print(f"Model saved to {output_path}")

    # Plot training curve.
    if plot and tau_history:
        _plot_training_curve(tau_history, loss_history, best_tau, output_path)


def _plot_training_curve(tau_history, loss_history, best_tau, model_path):
    """Generate a training-curve plot comparing against paper baselines."""
    import os
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    out_dir = os.path.join(os.path.dirname(os.path.dirname(model_path)), "report", "output", "images")
    os.makedirs(out_dir, exist_ok=True)

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(14, 5))

    epochs = range(1, len(tau_history) + 1)

    # Tau curve with paper reference lines.
    ax1.plot(epochs, tau_history, "b-o", linewidth=2, ms=4, label="our model (frozen MiniLM + MLP)")
    ax1.axhline(0.62, color="green", linestyle=":", alpha=0.7, label="paper lmsys 350M (tau=0.62)")
    ax1.axhline(0.55, color="orange", linestyle=":", alpha=0.7, label="paper ShareGPT 350M (tau=0.55)")
    ax1.axhline(best_tau, color="blue", linestyle="--", alpha=0.4, label=f"our best ({best_tau:.4f})")
    ax1.set_xlabel("Epoch")
    ax1.set_ylabel("Kendall's tau-b (scipy, val set)")
    ax1.set_title("LTR Kendall's Tau Training Curve\n(reversed label, sequential split, label_group_size=10)")
    ax1.legend(fontsize=8)
    ax1.grid(True, alpha=0.3)

    # Loss curve.
    ax2.plot(epochs, loss_history, "r-s", linewidth=2, ms=4)
    ax2.set_xlabel("Epoch")
    ax2.set_ylabel("ListMLE loss")
    ax2.set_title("Training Loss")
    ax2.grid(True, alpha=0.3)

    fig.tight_layout()
    plot_path = os.path.join(out_dir, "ltr_paper_faithful.png")
    fig.savefig(plot_path, dpi=150)
    plt.close(fig)
    print(f"Training plot saved to {plot_path}")


# ── CLI ────────────────────────────────────────────────────────────────────


def main() -> None:
    parser = argparse.ArgumentParser(description="Train Semantic LTR Model (paper-faithful)")
    parser.add_argument("--data", default="sharegpt_train.jsonl", help="JSONL training data")
    parser.add_argument("--output", default="ltr_model.pt", help="Output model path")
    parser.add_argument("--epochs", type=int, default=20)
    parser.add_argument("-n", "--batch-size", type=int, default=32)
    parser.add_argument("--lr", type=float, default=1e-3, help="Learning rate (paper: 2e-5 for 350M)")
    parser.add_argument("--weight-decay", type=float, default=0.01, help="Weight decay (paper default)")
    parser.add_argument("--label-group-size", type=int, default=10,
                        help="Label bucket size (paper: 10; groups adjacent lengths)")
    parser.add_argument("--label-max-length", type=int, default=8192,
                        help="Max output length for label computation (paper: 8192 for Llama3)")
    parser.add_argument("--no-plot", action="store_true", help="Skip plot generation")
    parser.add_argument("--download-sharegpt", action="store_true",
                        help="Download ShareGPT dataset")
    parser.add_argument("--generate-synthetic", action="store_true",
                        help="Generate synthetic data for testing")
    parser.add_argument("--max-samples", type=int, default=20000,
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
        lr=args.lr,
        weight_decay=args.weight_decay,
        label_group_size=args.label_group_size,
        label_max_length=args.label_max_length,
        plot=not args.no_plot,
    )


if __name__ == "__main__":
    main()
