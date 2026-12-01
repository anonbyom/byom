# BYOM: Bring Your Own Matrix Unit to a TPU-Style FPGA Accelerator

TPU-style accelerator for the AMD Alveo U55C with replaceable matrix units, PEs and arithmetic, and a compiler that runs PyTorch models on it.

## Getting started

Compile the same int4 GEMM for BYOM's DSP PE and for Ultra-DSP's multiplier:

```sh
pip install numpy pyslang
cd hw
python3 tools/byom/integrate.py tpu_1mxu_dsp_int4          # BYOM's DSP PE
python3 tools/byom/integrate.py tpu_2mxu_udsp_w4a4_2x4     # Ultra-DSP's multiplier
cd ../sw/compiler
python3 demo.py ../../hw/fpga/config/sidecars/tpu_1mxu_dsp_int4.json          # 5,196 cycles
python3 demo.py ../../hw/fpga/config/sidecars/tpu_2mxu_udsp_w4a4_2x4.json     # 2,124 cycles
```

- The compiler on its own: `sw/README.md`.
- PyTorch models on a U55C: `sw/runtime/README.md`.
- Building an image, or integrating your own unit: `hw/README.md`.
