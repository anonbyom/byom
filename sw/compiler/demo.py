#!/usr/bin/env python3
"""The BYOM compiler on its own takes an HLO program and target description and outputs program's kernels, VLIW code and perf
metrics based on it timing model.

    python3 demo.py [TARGET.json]

TARGET is a description the hardware's integration flow writes (hw/fpga/config/sidecars/).
"""
import sys
from pathlib import Path

import byom

DEFAULT = Path(__file__).resolve().parents[2] / "hw/fpga/config/sidecars/tpu_1mxu_dsp_int4.json"
TARGET = sys.argv[1] if len(sys.argv) > 1 else DEFAULT

# y = x @ w, int4 codes, int32 sums
HLO = """
HloModule gemm

ENTRY main (x: s4[128,256], w: s4[256,256]) -> s32[128,256] {
  x = s4[128,256] parameter(0)
  w = s4[256,256] parameter(1)
  ROOT y = s32[128,256] dot(x, w), lhs_contracting_dims={1}, rhs_contracting_dims={0}
}
"""

p = byom.compile(HLO, TARGET)
print(p)

out = p.save("demo-out")                # also each kernel's code, the schedule and the whole listing
print(f"\n{out}/summary.txt, the kernels:")
print((out / "summary.txt").read_text())

asm = p.asm().splitlines()
loop = next(i for i, line in enumerate(asm) if line.endswith(":") and "_body" in line)
print(f"{out}/program.asm, the matmul's loop:")
print("\n".join(asm[loop:loop + 16]))
