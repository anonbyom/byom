"""Compile a PyTorch model for a BYOM image and time it.

  run_model.py compile|time FILE.py:CLASS [--batch B] [--calls N] [--warmup W] [--dtype bf16|fp32]

BYOM_XCLBIN=IMAGE.xclbin runs it on the card
BYOM_TARGET=IMAGE.xclbin.json compiles it and prints its cycles on the timing model.
"""
import argparse, importlib.util, json, os, statistics, time
from pathlib import Path

import torch

import byom_torch  # noqa: F401

ap = argparse.ArgumentParser()
ap.add_argument("task", choices=["compile", "time"])
ap.add_argument("model")
ap.add_argument("--batch", type=int, default=8)
ap.add_argument("--calls", type=int, default=11)
ap.add_argument("--warmup", type=int, default=1)
ap.add_argument("--dtype", default="bf16")
a = ap.parse_args()

path, _, cls = a.model.rpartition(":")
sp = importlib.util.spec_from_file_location(Path(path).stem, path)
mod = importlib.util.module_from_spec(sp)
sp.loader.exec_module(mod)
dt = torch.bfloat16 if a.dtype == "bf16" else torch.float32
x = torch.randn(a.batch, 3, 224, 224, generator=torch.Generator().manual_seed(0)).to(dt)
out = {
    "task": a.task, "model": a.model, "batch": a.batch, "image": os.environ.get("BYOM_XCLBIN") or os.environ.get("BYOM_TARGET")}
with torch.no_grad():
    cm = torch.compile(getattr(mod, cls)().eval().to(dt).to("tpu"), backend="tpu")
    t0 = time.time()
    for _ in range(a.warmup):
        cm(x.to("tpu")).cpu()
    out["warmup_s"] = round(time.time() - t0, 1)
    if a.task == "time":
        times = []
        for _ in range(a.calls):
            t1 = time.time()
            cm(x.to("tpu")).cpu()
            times.append(time.time() - t1)
        out.update(calls=a.calls, call_s_median=round(statistics.median(times), 4))
print(json.dumps(out), flush=True)

