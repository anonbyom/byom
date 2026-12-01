# BYOM runtime

Compiles a PyTorch model for a BYOM image (an AMD Alveo U55C XCLBIN) and runs it on the card.

## Setup

A U55C with XRT 2.19 (its `setup.sh` sourced) and Python 3.12. From `sw/runtime/`:

```sh
pip install -r ../requirements.txt
U=https://github.com/anonbyom/byom/releases/latest/download
curl -fL -o hlo-opt $U/hlo-opt && chmod +x hlo-opt
for j in images/*.xclbin.json; do x=${j%.json}; curl -fL -o $x $U/${x#images/}; done
source env.sh
```

## Run

```sh
BYOM_XCLBIN=images/4d11aa61ab0f-a8e0.xclbin BYOM_QUANT=mxfp4 python torchtpu/examples/timm_model.py deit_small_patch16_224
BYOM_TARGET=images/4d11aa61ab0f-a8e0.xclbin.json BYOM_QUANT=mxfp4 python torchtpu/run_model.py compile MODEL.py:CLASS
```

The first runs an unmodified timm model on the card against the host. The second compiles an nn.Module and prints
the timing model's cycles, with no card. `images/images.toml` says which XCLBIN is which unit.

| Variable | |
|---|---|
| `BYOM_XCLBIN` | the image to run on the card |
| `BYOM_TARGET` | an image's description, to compile without the card (prints the cycles) |
| `BYOM_QUANT` | the matmuls' format, e.g. `mxfp4`, `w4a4`, `w8a8` |
| `BYOM_PERF` | a file each card run appends its time and counters to |

`BYOM_QUANT` is needed unless the image's unit runs BF16: without it the compile fails.
