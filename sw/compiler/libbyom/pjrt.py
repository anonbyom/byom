"""The Python side of libbyom.so's PJRT plugin."""
import atexit
import contextlib
import ctypes
import functools
import gc
import hashlib
import itertools
import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import ml_dtypes
import numpy as np
import torch

import byom as BYOM
from . import runtime, stablehlo

CARD = os.environ.get("BYOM_XCLBIN")
TYPES = [np.dtype(t) for t in (np.bool_, np.int8, np.int16, np.int32, np.int64, np.uint8, np.uint16, np.uint32,
    np.uint64, np.float16, np.float32, np.float64, ml_dtypes.bfloat16)]
LOCK = threading.RLock()
_GC = {"holds": 0, "off": False}


@contextlib.contextmanager
def gc_held():
    with LOCK:
        _GC["holds"] += 1
        if gc.isenabled():
            gc.disable()
            _GC["off"] = True
    try:
        yield
    finally:
        with LOCK:
            _GC["holds"] -= 1
            if not _GC["holds"] and _GC["off"] and threading.current_thread() is threading.main_thread():
                _GC["off"] = False
                gc.enable()

def shapes(shape):
    return [(np.dtype(s.element_type()), tuple(s.dimensions())) for s in (shape.tuple_shapes() if shape.is_tuple() else [shape])]

def arrays(args, nums):
    arrs = [np.ascontiguousarray(a) if a.dtype == np.int8 else np.ascontiguousarray(a, np.float32)
        for a in (np.asarray(args[n]) for n in nums)]
    i64, k = ctypes.c_int64, max(len(arrs), 1)
    dims = [d for a in arrs for d in a.shape]
    return ((i64 * k)(*nums), (ctypes.c_void_p * k)(*[a.ctypes.data for a in arrs]),
        (ctypes.c_int32 * k)(*[1 if a.dtype == np.int8 else 0 for a in arrs]),
        (i64 * k)(*[a.ndim for a in arrs]), (i64 * max(len(dims), 1))(*dims), arrs)

class Compiled:
    def __init__(self, h):
        self.h = h
        n = BYOM.L.byom_graph_params(h, None, 0)
        nums = (ctypes.c_int64 * max(n, 1))()
        BYOM.L.byom_graph_params(h, nums, n)
        self.nums = list(nums[:n])

    def build(self, args, overlay):
        numbers, data, dtypes, ranks, dims, keep = arrays(args, self.nums)
        return BYOM.check(BYOM.L.byom_build_typed(self.h, 0, 0, (ctypes.c_int64 * 1)(), 0, numbers, data, dtypes, ranks,
            dims, len(self.nums), overlay))

class Jax:
    """jax's StableHLO bindings and its CPU backend"""
    def __init__(self):
        os.environ.update(JAX_PLATFORMS="cpu", JAX_ENABLE_X64="1")
        mine = os.environ.pop("TPU_LIBRARY_PATH")       # jax must not take this library for a TPU
        try:
            import jax
            from jax._src.interpreters import mlir
            from jax._src.lib import _jax, xla_client
            from jax._src.lib.mlir import ir, passmanager
            from jax._src.lib.mlir.dialects import hlo
            self.cpu = jax.devices("cpu")[0]
        finally:
            os.environ["TPU_LIBRARY_PATH"] = mine
        self.jax, self.mlir, self.ir, self.hlo = jax, mlir, ir, hlo
        self.pm, self.mm, self.xc = passmanager, _jax.mlir, xla_client
        self.zeros = {}

    def rewrite(self, code):
        """The program torch_tpu hands over (a StableHLO portable artifact) with stablehlo.py's rewrites"""
        with self.mlir.make_ir_context() as ctx:
            module = self.hlo.deserialize_portable_artifact(ctx, code)
            for rewrite in stablehlo.REWRITES:
                rewrite(module, self.ir, self.hlo)
            return str(module)

    def apply(self, fn, text, *args):
        """A stablehlo.py pass on a program's text -> (the text after it, the pass's result)."""
        with self.mlir.make_ir_context():
            module = self.ir.Module.parse(text)
            out = fn(module, self.ir, self.hlo, *args)
            return str(module), out

    def canonical_hlo(self, text):
        """The program as an XLA computation, after MLIR's CSE and canonicalization."""
        with self.mlir.make_ir_context():
            module = self.ir.Module.parse(text)
            self.pm.PassManager.parse("builtin.module(cse,canonicalize,cse)").run(module.operation)
            return self.mm.mlir_module_to_xla_computation(str(module), use_tuple_args=False, return_tuple=False)

    def hlo_text(self, computation):
        """The computation as the HLO text the compiler reads, simplified by hlo-opt to a fixed point."""
        options = self.xc._xla.HloPrintOptions.short_parsable()
        options.print_large_constants = True        # a quantized model's graphs carry its scale vectors
        text = computation.as_hlo_module().to_string(options)
        with tempfile.TemporaryDirectory(prefix="byom_") as d:
            src, dst = Path(d) / "in.hlo", Path(d) / "out.hlo"
            for _ in range(8):
                src.write_text(text)
                r = subprocess.run([os.environ["BYOM_HLO_OPT"], "--platform=transforms", "--format=hlo",
                    "--passes=algsimp,constant_folding,dce", "--xla_dump_large_constants=true", str(src), f"--o={dst}"],
                    capture_output=True, text=True, timeout=300)
                if r.returncode:
                    raise RuntimeError("hlo-opt: " + r.stderr[-2000:])
                prev, text = text, dst.read_text()
                if text.strip() == prev.strip():
                    break
        return text

    def compile_cpu(self, text):
        with self.mlir.make_ir_context():
            return self.cpu.client.compile_and_load(self.ir.Module.parse(text), executable_devices=self.xc._xla.DeviceList(
                (self.cpu,)), compile_options=self.xc.CompileOptions())

    def run_cpu(self, exe, args, used):
        bufs = []
        for i, a in enumerate(args):
            if i in used:
                bufs.append(self.jax.device_put(a, self.cpu))
            else:
                key = (a.shape, a.dtype.str)
                if key not in self.zeros:
                    self.zeros[key] = self.jax.device_put(np.zeros(a.shape, a.dtype), self.cpu)
                bufs.append(self.zeros[key])
        outs = [np.asarray(o[0]) for o in exe.execute_sharded(bufs).disassemble_into_single_device_arrays()]
        return [o.astype(np.int8) if o.dtype == np.float32 and o.size >= 4096 and -128 <= o.min() and o.max() <= 127
            and np.array_equal(o, np.rint(o)) else o for o in outs]

class Host:
    def __init__(self, exe, used, outputs):
        self.exe, self.used, self.outputs = exe, sorted(used), sorted(outputs)
        self.key, self.values, self.toks, self.version = None, None, None, 0

class Program:
    def __init__(self, pid, text, computation):
        self.id, self.text = pid, text
        ps = computation.program_shape()
        self.params = [shapes(p)[0] for p in ps.parameter_shapes()]
        self.outs = shapes(ps.result_shape())
        self.rank0 = [i for i, (_, dims) in enumerate(self.params) if dims == ()]
        self.device_text, self.hosts, self.scalars, self.device_inputs = text, [], self.rank0, None
        self.qdq_weights, self.int4_codes, self.w_int4 = {}, [], []
        self.byom, self.built, self.checked = {}, {}, {}
        self.timed, self.text0, self.text0_key = False, None, None
        self.inputs, self.model_codes, self.qdq = None, False, False

class Built:
    """A program in HBM"""
    def __init__(self, h, words, image, tokens, boot_bytes):
        self.h, self.program_words, self.image, self.tokens, self.boot_bytes = h, words, image, tokens, boot_bytes

class Session:
    def __init__(self):
        self.jx = Jax()
        self.info = BYOM.sidecar(os.environ.get("BYOM_TARGET") or CARD)
        c = (ctypes.c_int64 * 6)()
        BYOM.check(BYOM.L.byom_mxu_codes(json.dumps(self.info).encode(), c), -1)
        self.mxu = ((c[5], c[1]), (c[3], c[4]) if c[2] else None) if c[0] else None
        self.int4 = "int4" in self.info.get("tile_modes", {}).values()
        self.quant = os.environ.get("BYOM_QUANT", "")
        self.programs, self.ids, self.dev, self.summarized = {}, itertools.count(), None, set()

    def device(self):
        if self.dev is None:
            self.dev = runtime.Device(self.info, CARD)
            atexit.register(self.dev.close)
        return self.dev

    def compile(self, code):
        text = self.jx.rewrite(code)
        prog = Program(next(self.ids), text, self.jx.canonical_hlo(text))
        prog.inputs = argument_roles(prog.params)
        prog.model_codes = self.jx.apply(stablehlo.has_qdq, text)[1]
        prog.qdq = self.mxu is not None and prog.model_codes
        if prog.qdq and prog.rank0:
            prog.text0 = text
        else:
            self.prepare(prog)
        self.programs[prog.id] = prog
        return prog

    def prepare(self, prog):
        text, host_args = prog.text, ()
        if prog.qdq:
            text, prog.qdq_weights = self.jx.apply(stablehlo.qdq_dots, text, *self.mxu)
            host_args = tuple(n for n in prog.qdq_weights if prog.inputs is None or n not in prog.inputs)
        elif self.int4 and prog.model_codes:
            text, qw = self.jx.apply(stablehlo.qdq_dots, text, None, (-8, 7), True)
            prog.int4_codes = sorted(n for n in qw if prog.inputs is None or n not in prog.inputs)
        ir, mlir = self.jx.ir, self.jx.mlir
        n_text = len(self.jx.canonical_hlo(text).program_shape().parameter_shapes())
        split = stablehlo.host_prologue(text, ir, mlir, host_args, inputs=prog.inputs)
        prog.device_inputs = None if prog.inputs is None else set(prog.inputs)
        prog.device_text, prog.hosts = text, []
        if split is not None:
            host_text, prog.device_text, nf, of_weights = split
            if prog.device_inputs is not None:
                prog.device_inputs |= {n_text + k for k in range(nf) if not of_weights[k]}
            if self.int4:
                prog.w_int4 = prog.int4_codes
            once = {k for k in range(nf) if of_weights[k]}
            for keep in (once, set(range(nf)) - once):
                if keep:
                    part = host_text if len(keep) == nf else stablehlo.host_subset(host_text, ir, mlir, keep)
                    prog.hosts.append(Host(self.jx.compile_cpu(part), stablehlo.used_args(part, ir, mlir)[0], keep))
            dps = self.jx.canonical_hlo(prog.device_text).program_shape()
            prog.scalars = [i for i, p in enumerate(dps.parameter_shapes()) if shapes(p)[0][1] == ()]
        if not prog.scalars:
            self.byom_for(prog, [])

    def byom_for(self, prog, args):
        key = tuple(np.asarray(args[i]).tobytes() for i in prog.scalars)
        if key not in prog.byom:
            text = prog.device_text
            if key:
                text = self.jx.apply(stablehlo.specialize_scalars, text, {i: args[i] for i in prog.scalars})[0]
            options = {"w_int4": prog.w_int4, "quant": self.quant, "model_codes": prog.model_codes}
            if prog.device_inputs is not None: # never fold inputs into what the host computes
                options.update(inputs=sorted(prog.device_inputs), input_copies=0)
            hlo = self.jx.hlo_text(self.jx.canonical_hlo(text))
            prog.byom[key] = Compiled(BYOM.check(BYOM.L.byom_compile(hlo.encode(), json.dumps(self.info).encode(),
                                                                     json.dumps(options).encode())))
        return prog.byom[key]

    def execute(self, pid, args, ids):
        prog = self.programs[pid]
        for n, rng in prog.qdq_weights.items():
            if rng is not None and prog.checked.get(n) != ids[n]:
                a = np.asarray(args[n])
                if a.min() < rng[0] or a.max() > rng[1]:
                    raise ValueError(f"argument {n}: int8 weights outside [{rng[0]}, {rng[1]}]")
                prog.checked[n] = ids[n]
        if prog.text0 is not None:
            key = tuple(np.asarray(args[i]).tobytes() for i in prog.rank0)
            if key != prog.text0_key:
                prog.text = self.jx.apply(stablehlo.specialize_scalars, prog.text0, {i: args[i] for i in prog.rank0})[0]
                prog.byom, prog.built, prog.scalars = {}, {}, prog.rank0
                self.prepare(prog)
                prog.text0_key = key
        dargs, tokens = self.host_part(prog, list(args), list(ids))
        comp = self.byom_for(prog, dargs)
        if CARD:
            return self.run(prog, comp, dargs, tokens)
        if not prog.timed:
            self.timing(prog, comp, dargs)
            prog.timed = True
        return [np.zeros(dims, dt) for dt, dims in prog.outs]

    def host_part(self, prog, pargs, tokens):
        n = sum(len(h.outputs) for h in prog.hosts)
        values, toks = [None] * n, [None] * n
        for h in prog.hosts:
            key = tuple(tokens[i] for i in h.used)
            if h.key != key:
                new = self.jx.run_cpu(h.exe, pargs, set(h.used))
                h.version += 1
                h.toks = [h.toks[j] if h.values is not None and np.array_equal(v, h.values[j])
                  else ("host", k, h.version) for j, (k, v) in enumerate(zip(h.outputs, new))]
                h.values, h.key = new, key
            for k, v, t in zip(h.outputs, h.values, h.toks):
                values[k], toks[k] = v, t
        return pargs + values, tokens + toks

    def run(self, prog, comp, args, tokens):
        L, i64 = BYOM.L, ctypes.c_int64
        built = prog.built.get(id(comp))
        if built is None:
            h = comp.build(args, overlay=1)
            dev = self.device()
            pr, words = ctypes.POINTER(ctypes.c_uint16)(), i64()
            n = BYOM.check(L.byom_built_image(h, ctypes.byref(pr), ctypes.byref(words)), -1)
            image = runtime.Image(dev, np.ctypeslib.as_array(pr, (n, 32)))
            boot = None
            for k in range(L.byom_built_chunks(h)):
                pc, word = ctypes.POINTER(ctypes.c_uint8)(), i64()
                size = BYOM.check(L.byom_built_chunk(h, k, ctypes.byref(word), ctypes.byref(pc)), -1)
                image.code(word.value, ctypes.string_at(pc, size), boot=k == 0)
                boot = size if boot is None else boot
            BYOM.check(L.byom_built_release_image(h), -1)
            built = prog.built[id(comp)] = Built(h, words.value, image, {n: tokens[n] for n in comp.nums}, boot)
        else:
            self.refresh(comp, built, args, tokens)
        for _ in range(int(os.environ.get("BYOM_REPEAT", 1))):
            built.image.run(built.boot_bytes)
            self.perf(prog, comp, args)
        w = i64()
        n = BYOM.check(L.byom_built_named(built.h, b"out", ctypes.byref(w)), -1)
        out = np.ascontiguousarray(built.image.read((built.program_words + w.value) * 16, n), np.uint16)
        results = []
        for oi, (dt, dims) in enumerate(prog.outs):
            pf = ctypes.POINTER(ctypes.c_float)()
            cnt = BYOM.check(L.byom_built_values(built.h, oi, out.ctypes.data_as(ctypes.POINTER(ctypes.c_uint16)),
                                                 len(out), ctypes.byref(pf)), -1)
            vals = np.ctypeslib.as_array(pf, (cnt,))
            if dt == ml_dtypes.bfloat16:
                results.append((vals.view(np.uint32) >> 16).astype(np.uint16).view(dt).reshape(dims))
            else:
                results.append(vals.copy().reshape(dims).astype(dt))
        return results

    def refresh(self, comp, built, args, tokens):
        changed = sorted(n for n in comp.nums if tokens[n] != built.tokens.get(n))
        if not changed:
            return
        L, i64 = BYOM.L, ctypes.c_int64
        ch = (i64 * len(changed))(*changed)
        need = (i64 * max(len(comp.nums), 1))()
        k = BYOM.check(L.byom_built_refresh_needs(built.h, ch, len(changed), need, len(comp.nums)), -1)
        if k:
            numbers, data, dtypes, ranks, dims, keep = arrays(args, list(need[:k]))

            def write(user, row, rows, nrows, cols):
                try:
                    built.image.write(row, np.ctypeslib.as_array(rows, (nrows, cols)))
                    return 0
                except Exception:
                    return -1
            BYOM.check(L.byom_built_refresh_typed(built.h, ch, len(changed), numbers, data, dtypes, ranks, dims, k,
                BYOM.WRITE(write), None), -1)
        built.tokens = {n: tokens[n] for n in comp.nums}

    def perf(self, prog, comp, args):
        path = os.environ.get("BYOM_PERF")
        if not path: return
        rows = []
        if prog.id not in self.summarized:
            h = comp.build(args, overlay=2)
            rows.append({"program": prog.id, "compile": json.loads(BYOM.check(BYOM.L.byom_built_summary(h)))})
            BYOM.L.byom_built_free(h)
            self.summarized.add(prog.id)
        rows.append({"program": prog.id, "milliseconds": self.dev.run_us() / 1e3, "counters": self.dev.counters()})
        with open(path, "a") as f:
            f.writelines(json.dumps(r) + "\n" for r in rows)

    def timing(self, prog, comp, args):
        h = comp.build(args, overlay=2)
        with tempfile.TemporaryDirectory() as d:
            cycles = BYOM.check(BYOM.L.byom_built_report(h, d.encode(), 1), -1)
        size = BYOM.L.byom_built_code(h, ctypes.byref(ctypes.POINTER(ctypes.c_uint8)()))
        BYOM.L.byom_built_free(h)
        bundles = size // json.loads(BYOM.L.byom_info(comp.h))["bundle_bytes"]
        print(f"[byom] program {prog.id}: timing model {cycles} cycles, {bundles} bundles, batch {prog.outs[0][1][0]}",
              file=sys.stderr, flush=True)

    def release(self, pid):
        prog = self.programs.pop(pid, None)
        if prog is not None and self.dev is not None and self.dev.d is not None:
            for built in prog.built.values():
                built.image.free()

ROLES = None

def argument_roles(params):
    if not ROLES or len(ROLES) > len(params) or not any(w for w, _ in ROLES):
        return None
    if all(tuple(dims) == shape for (_, dims), (_, shape) in zip(params, ROLES)):
        return {i for i in range(len(params)) if i >= len(ROLES) or not ROLES[i][0]}
    by_shape = {}
    for w, shape in ROLES:
        by_shape.setdefault(shape, set()).add(w)
    if sorted(tuple(d) for _, d in params[:len(ROLES)]) != sorted(shape for _, shape in ROLES):
        return None
    return {i for i, (_, dims) in enumerate(params) if by_shape.get(tuple(dims)) != {True}}

# the entry points libbyom.so's PJRT plugin calls, registered on import
COMPILE = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_int64, ctypes.c_void_p)
EXECUTE = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_uint64),
   ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int64),
   ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p)
RELEASE = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int)

@functools.cache
def session():
    return Session()

def callback(fn):
    @functools.wraps(fn)
    def call(*args):
        try:
            with LOCK, gc_held():
                return fn(*args)
        except Exception as e:
            BYOM.L.byom_pjrt_fail(f"{type(e).__name__}: {e}".encode())
            return -1
    return call

@callback
def _compile(fmt, code, size, exe):
    blob = ctypes.string_at(code, size)
    prog = session().compile(blob)
    text = prog.text.encode()
    BYOM.L.byom_pjrt_exe(exe, f"byom_{prog.id}".encode(), hashlib.sha256(blob).hexdigest()[:32].encode(),
                         len(prog.params), text, len(text))
    for dt, dims in prog.outs:
        BYOM.L.byom_pjrt_exe_out(exe, TYPES.index(dt) + 1, len(dims), (ctypes.c_int64 * max(len(dims), 1))(*dims))
    return prog.id

@callback
def _execute(pid, nargs, ids, types, ranks, dims, data, call):
    s = session()
    args, at = [], 0
    for k in range(nargs):
        dtype = TYPES[types[k] - 1]
        shape = tuple(dims[at + j] for j in range(ranks[k]))
        at += ranks[k]
        n = int(np.prod(shape, dtype=np.int64)) * dtype.itemsize
        a = np.frombuffer((ctypes.c_char * n).from_address(data[k]), dtype) if n else np.zeros(0, dtype)
        args.append(a.reshape(shape))
    outs = s.execute(pid, args, [int(ids[k]) for k in range(nargs)])
    for (dt, dims_), o in zip(s.programs[pid].outs, outs):
        o = np.ascontiguousarray(np.asarray(o, dt).reshape(dims_))
        d = (ctypes.c_int64 * max(o.ndim, 1))(*o.shape)
        if BYOM.L.byom_pjrt_out(call, TYPES.index(dt) + 1, o.ndim, d, o.ctypes.data, o.nbytes) != 0:
            raise ValueError(f"output {dt}{list(o.shape)}: size mismatch")
    return 0

@callback
def _release(pid):
    session().release(pid)
    return 0

L = BYOM.L
L.byom_pjrt_register.argtypes = [COMPILE, EXECUTE, RELEASE]
L.byom_pjrt_register.restype = None
L.byom_pjrt_fail.argtypes = [ctypes.c_char_p]
L.byom_pjrt_exe.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p,
                            ctypes.c_int64]
L.byom_pjrt_exe_out.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int64)]
L.byom_pjrt_out.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int64),
                            ctypes.c_void_p, ctypes.c_int64]
CALLBACKS = (COMPILE(_compile), EXECUTE(_execute), RELEASE(_release))

torch.backends.cuda.enable_flash_sdp(False)
TPU_BACKEND = sys.modules["torch_tpu._internal.compile._backend"].TpuBackend
TPU_CALL = TPU_BACKEND.__call__

def backend_call(self, graph_module, example_inputs, **kwargs):
    global ROLES
    ROLES = []
    for node, value in zip([p for p in graph_module.graph.nodes if p.op == "placeholder"], example_inputs):
        if isinstance(value, torch.Tensor):
            name = node._dynamo_source.name
            ROLES.append(("_parameters" in name or "_buffers" in name, tuple(value.shape)))
    try:
        with gc_held():
            fn = TPU_CALL(self, graph_module, example_inputs, **kwargs)
    finally:
        ROLES = None

    @functools.wraps(fn)
    def run(*args, **kw):
        with gc_held():
            return fn(*args, **kw)
    return run

TPU_BACKEND.__call__ = backend_call
L.byom_pjrt_register(*CALLBACKS)
atexit.register(L.byom_pjrt_closing)
