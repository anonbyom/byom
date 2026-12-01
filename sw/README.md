# BYOM software

The compiler's source will be published as soon as possible. For now, `compiler/libbyom.so` ships compiled (Linux
x86-64, glibc 2.34+), with `compiler/byom.py` as its Python interface, and a small independent demo compiles an int4
GEMM:

```sh
pip install numpy pyslang
(cd ../hw && python3 tools/byom/integrate.py tpu_1mxu_dsp_int4)
cd compiler && python3 demo.py
```

Running models on the card: `runtime/README.md`.
