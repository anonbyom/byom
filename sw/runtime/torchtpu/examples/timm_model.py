import sys

import timm
import torch

import byom_torch  # noqa: F401

m = timm.create_model(sys.argv[1] if len(sys.argv) > 1 else "deit_small_patch16_224", pretrained=True).eval()
x = torch.randn(1, 3, 224, 224)
with torch.no_grad():
    host = m(x)
    y = torch.compile(m.to(torch.bfloat16).to("tpu"), backend="tpu")(x.to(torch.bfloat16).to("tpu")).cpu().float()
print(f"top-1 class {y.argmax(-1).item()} (host {host.argmax(-1).item()}), "
      f"logits rel. L2 vs host {((y - host).norm() / host.norm()).item():.4f}")
