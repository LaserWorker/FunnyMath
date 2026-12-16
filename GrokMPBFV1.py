#!/usr/bin/env python3
"""
Minimal Parallel Blank-Filler (MPBF)
Synthesizes: NCM-style hierarchical codes, Skeleton-of-Thought,
Jacobi / CLLM parallel refinement, Blank LMs + Masked Diffusion.
"""

import json
import math
import random
from pathlib import Path
from typing import List, Tuple, Optional

import torch
import torch.nn as nn
import torch.nn.functional as F
from torch.utils.data import Dataset, DataLoader

# ---------------------------------------------------------------
# 1. Tiny vocabulary & tokenizer (character-level for simplicity)
# ---------------------------------------------------------------
SPECIAL = ["[PAD]", "[MASK]", "[BLANK]", "[BOS]", "[EOS]"]
class CharTokenizer:
    def __init__(self, texts: List[str] = None):
        chars = set()
        if texts:
            for t in texts:
                chars.update(t)
        self.itos = SPECIAL + sorted(list(chars))
        self.stoi = {c: i for i, c in enumerate(self.itos)}
        self.pad_id = self.stoi["[PAD]"]
        self.mask_id = self.stoi["[MASK]"]
        self.blank_id = self.stoi["[BLANK]"]
        self.bos_id = self.stoi["[BOS]"]
        self.eos_id = self.stoi["[EOS]"]
        self.vocab_size = len(self.itos)

    def encode(self, text: str, add_special=True) -> List[int]:
        ids = [self.stoi.get(c, self.pad_id) for c in text]
        if add_special:
            ids = [self.bos_id] + ids + [self.eos_id]
        return ids

    def decode(self, ids: List[int]) -> str:
        return "".join(self.itos[i] for i in ids if i not in
                       (self.pad_id, self.bos_id, self.eos_id, self.mask_id))

    def save(self, path: Path):
        with open(path, "w") as f:
            json.dump({"itos": self.itos}, f)

    @classmethod
    def load(cls, path: Path):
        with open(path) as f:
            data = json.load(f)
        tok = cls()
        tok.itos = data["itos"]
        tok.stoi = {c: i for i, c in enumerate(tok.itos)}
        tok.pad_id = tok.stoi["[PAD]"]
        tok.mask_id = tok.stoi["[MASK]"]
        tok.blank_id = tok.stoi["[BLANK]"]
        tok.bos_id = tok.stoi["[BOS]"]
        tok.eos_id = tok.stoi["[EOS]"]
        tok.vocab_size = len(tok.itos)
        return tok


# ---------------------------------------------------------------
# 2. Tiny bidirectional Transformer (parallel by design)
# ---------------------------------------------------------------
class TinyTransformer(nn.Module):
    def __init__(self, vocab_size: int, d_model=128, nhead=4, nlayers=3, max_len=512):
        super().__init__()
        self.embed = nn.Embedding(vocab_size, d_model)
        self.pos = nn.Embedding(max_len, d_model)
        encoder_layer = nn.TransformerEncoderLayer(
            d_model=d_model, nhead=nhead, dim_feedforward=d_model*4,
            batch_first=True, activation="gelu", norm_first=True
        )
        self.encoder = nn.TransformerEncoder(encoder_layer, num_layers=nlayers)
        self.head = nn.Linear(d_model, vocab_size)
        self.max_len = max_len

    def forward(self, x: torch.Tensor, mask: Optional[torch.Tensor] = None):
        # x: [B, T]
        B, T = x.shape
        pos = torch.arange(T, device=x.device).unsqueeze(0)
        h = self.embed(x) + self.pos(pos)
        # causal mask is NOT used – we want full bidirectional context (diffusion / blank style)
        h = self.encoder(h, src_key_padding_mask=mask)
        return self.head(h)  # [B, T, V]


# ---------------------------------------------------------------
# 3. Masked diffusion / blank training objective
# ---------------------------------------------------------------
def random_mask(ids: torch.Tensor, mask_id: int, min_mask_ratio=0.15, max_mask_ratio=0.8):
    """Random contiguous or independent masks (masked-diffusion style)."""
    B, T = ids.shape
    masked = ids.clone()
    target = ids.clone()
    for b in range(B):
        ratio = random.uniform(min_mask_ratio, max_mask_ratio)
        n_mask = max(1, int(T * ratio))
        # simple independent masking (easy to parallelize); can be replaced by span masking
        positions = torch.randperm(T)[:n_mask]
        masked[b, positions] = mask_id
    return masked, target


# ---------------------------------------------------------------
# 4. Dataset from plain text documents
# ---------------------------------------------------------------
class TextDataset(Dataset):
    def __init__(self, texts: List[str], tokenizer: CharTokenizer, max_len=256):
        self.samples = []
        for t in texts:
            ids = tokenizer.encode(t)
            if len(ids) > max_len:
                # simple chunking
                for i in range(0, len(ids) - max_len + 1, max_len // 2):
                    self.samples.append(ids[i:i+max_len])
            else:
                self.samples.append(ids + [tokenizer.pad_id] * (max_len - len(ids)))
        self.max_len = max_len
        self.pad_id = tokenizer.pad_id

    def __len__(self):
        return len(self.samples)

    def __getitem__(self, idx):
        return torch.tensor(self.samples[idx], dtype=torch.long)


# ---------------------------------------------------------------
# 5. Training loop (parallel by nature)
# ---------------------------------------------------------------
def train(model, tokenizer, texts, epochs=5, batch_size=32, lr=3e-4, device="cpu"):
    ds = TextDataset(texts, tokenizer)
    loader = DataLoader(ds, batch_size=batch_size, shuffle=True)
    opt = torch.optim.AdamW(model.parameters(), lr=lr)
    model.train()
    for ep in range(epochs):
        total = 0.0
        for batch in loader:
            batch = batch.to(device)
            masked, target = random_mask(batch, tokenizer.mask_id)
            logits = model(masked)
            # only compute loss on masked positions (classic MLM / diffusion)
            loss_mask = (masked == tokenizer.mask_id)
            loss = F.cross_entropy(
                logits[loss_mask], target[loss_mask],
                ignore_index=tokenizer.pad_id
            )
            opt.zero_grad()
            loss.backward()
            opt.step()
            total += loss.item()
        print(f"Epoch {ep+1}/{epochs}  loss={total/len(loader):.4f}")
    return model


# ---------------------------------------------------------------
# 6. Jacobi / CLLM-style parallel refinement + skeleton expansion
# ---------------------------------------------------------------
@torch.no_grad()
def fill_blanks(model, tokenizer, text_with_blanks: str,
                steps: int = 8, confidence_threshold: float = 0.7,
                device="cpu") -> str:
    """
    1. Replace every '___' or '[BLANK]' with a short run of [MASK]s (skeleton idea).
    2. Iteratively refine all masks in parallel (Jacobi / CLLM / masked diffusion).
    """
    # Very simple blank detection
    parts = text_with_blanks.replace("[BLANK]", "___").split("___")
    # Build sequence with mask blocks of fixed width (can be made adaptive)
    mask_width = 8
    ids = [tokenizer.bos_id]
    blank_spans = []  # list of (start, end) in the final sequence
    for i, part in enumerate(parts):
        ids.extend(tokenizer.encode(part, add_special=False))
        if i < len(parts) - 1:
            start = len(ids)
            ids.extend([tokenizer.mask_id] * mask_width)
            blank_spans.append((start, start + mask_width))
    ids.append(tokenizer.eos_id)
    x = torch.tensor([ids], device=device)

    model.eval()
    for step in range(steps):
        logits = model(x)  # [1, T, V]
        probs = F.softmax(logits, dim=-1)
        conf, pred = probs.max(dim=-1)  # [1, T]

        # Jacobi-style: only update currently masked positions that are confident enough
        mask_pos = (x == tokenizer.mask_id)
        update = mask_pos & (conf > confidence_threshold)
        x = torch.where(update, pred, x)

        # Optional: re-mask the least confident remaining masks (diffusion remasking)
        still_mask = (x == tokenizer.mask_id)
        if still_mask.any() and step < steps - 1:
            # keep a fraction of the lowest-confidence masks
            pass  # already only updating high-conf; remaining stay masked

    # Final hard decode of any leftover masks
    logits = model(x)
    pred = logits.argmax(dim=-1)
    x = torch.where(x == tokenizer.mask_id, pred, x)

    return tokenizer.decode(x[0].tolist())


# ---------------------------------------------------------------
# 7. Save / load own simple tensor format (.mpbf)
# ---------------------------------------------------------------
def save_mpbf(model: TinyTransformer, tokenizer: CharTokenizer, path: str):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    torch.save(model.state_dict(), path / "model.pt")
    tokenizer.save(path / "tokenizer.json")
    meta = {
        "d_model": model.embed.embedding_dim,
        "nhead": model.encoder.layers[0].self_attn.num_heads,
        "nlayers": len(model.encoder.layers),
        "max_len": model.max_len,
        "vocab_size": tokenizer.vocab_size,
    }
    with open(path / "config.json", "w") as f:
        json.dump(meta, f, indent=2)
    print(f"Saved MPBF model to {path}")


def load_mpbf(path: str, device="cpu") -> Tuple[TinyTransformer, CharTokenizer]:
    path = Path(path)
    with open(path / "config.json") as f:
        meta = json.load(f)
    tokenizer = CharTokenizer.load(path / "tokenizer.json")
    model = TinyTransformer(
        vocab_size=meta["vocab_size"],
        d_model=meta["d_model"],
        nhead=meta["nhead"],
        nlayers=meta["nlayers"],
        max_len=meta["max_len"],
    )
    model.load_state_dict(torch.load(path / "model.pt", map_location=device))
    model.to(device)
    return model, tokenizer


# ---------------------------------------------------------------
# 8. Example usage
# ---------------------------------------------------------------
if __name__ == "__main__":
    device = "cuda" if torch.cuda.is_available() else "cpu"
    print("Device:", device)

    # --- toy training documents ---
    docs = [
        "The quick brown fox jumps over the lazy dog.",
        "Parallel decoding lets us fill many blanks at once.",
        "Skeleton of thought first writes the outline then expands.",
        "Masked diffusion models learn by iteratively unmasking tokens.",
        "Next concept modeling predicts coarse codes then finer details.",
        "Jacobi iteration updates a whole block until convergence.",
        "Consistency models map any noisy state to the clean fixed point.",
        "Blank language models are trained to fill arbitrary spans.",
    ] * 20  # repeat for a tiny bit more data

    tokenizer = CharTokenizer(docs)
    model = TinyTransformer(tokenizer.vocab_size, d_model=64, nhead=4, nlayers=2, max_len=128).to(device)

    print("Training...")
    train(model, tokenizer, docs, epochs=8, batch_size=16, lr=5e-4, device=device)

    save_mpbf(model, tokenizer, "my_mpbf_model")

    # --- inference ---
    model, tokenizer = load_mpbf("my_mpbf_model", device)
    prompt = "The quick brown ___ jumps over the ___ dog."
    filled = fill_blanks(model, tokenizer, prompt, steps=6, device=device)
    print("\nInput :", prompt)
    print("Output:", filled)
