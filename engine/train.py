"""Train the operator prior: python -m engine.train [--samples N] [--epochs N]"""
from __future__ import annotations

import argparse
import time
from concurrent.futures import ProcessPoolExecutor

import numpy as np

from engine.ops import OP_NAMES
from engine.policy import N_INPUT, WEIGHTS
from engine.tasks import training_samples


def main() -> None:
    import torch
    from torch import nn

    ap = argparse.ArgumentParser()
    ap.add_argument("--samples", type=int, default=1_200_000)
    ap.add_argument("--epochs", type=int, default=6)
    ap.add_argument("--hidden", type=int, default=384)
    args = ap.parse_args()
    torch.manual_seed(0)

    start, chunk = time.time(), 20_000
    n_chunks = max(2, args.samples // chunk)
    with ProcessPoolExecutor() as pool:
        parts = list(pool.map(training_samples, range(1000, 1000 + n_chunks), [chunk] * n_chunks))
    x = torch.from_numpy(np.concatenate([p[0] for p in parts]))
    y = torch.from_numpy(np.concatenate([p[1] for p in parts]))
    n_val = chunk  # the last chunk has its own seed
    print(f"{len(x)} samples in {time.time() - start:.0f}s", flush=True)

    emb = nn.EmbeddingBag(N_INPUT, args.hidden, mode="sum")
    nn.init.normal_(emb.weight, std=0.05)
    b1 = nn.Parameter(torch.zeros(args.hidden))
    l2, l3 = nn.Linear(args.hidden, args.hidden), nn.Linear(args.hidden, len(OP_NAMES))
    params = [*emb.parameters(), b1, *l2.parameters(), *l3.parameters()]
    opt = torch.optim.Adam(params, lr=1e-3)
    batch, train_n = 1024, len(x) - n_val
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, 3e-3, total_steps=args.epochs * (train_n // batch + 1))

    def net(xb):
        return l3(torch.relu(l2(torch.relu(emb(xb) + b1))))

    for epoch in range(args.epochs):
        order = torch.randperm(train_n)
        total = 0.0
        for i in range(0, train_n, batch):
            idx = order[i:i + batch]
            loss = nn.functional.cross_entropy(net(x[idx]), y[idx])
            opt.zero_grad()
            loss.backward()
            opt.step()
            sched.step()
            total += loss.item() * len(idx)
        with torch.no_grad():
            z = torch.cat([net(b) for b in x[train_n:].split(4096)])
            top = z.topk(5).indices == y[train_n:, None]
        print(f"epoch {epoch + 1} loss {total / train_n:.3f} val top1 {top[:, 0].float().mean():.3f} "
              f"top5 {top.any(1).float().mean():.3f} [{time.time() - start:.0f}s]", flush=True)

    def f16(t):
        return t.detach().numpy().astype(np.float16)
    np.savez_compressed(WEIGHTS, ops=np.array(OP_NAMES), emb=f16(emb.weight), b1=f16(b1),
                        w2=f16(l2.weight.T), b2=f16(l2.bias), w3=f16(l3.weight.T), b3=f16(l3.bias))
    print(f"saved {WEIGHTS} ({WEIGHTS.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
