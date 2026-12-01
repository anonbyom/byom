import ctypes
import json

import numpy as np

import byom as BYOM

L = BYOM.L
_i, _i64, _vp = ctypes.c_int, ctypes.c_int64, ctypes.c_void_p
PACK = ctypes.CFUNCTYPE(_i, _vp, _i, _i, ctypes.POINTER(_i), _i, ctypes.POINTER(ctypes.c_uint16), _i64, _i)
for _name, _args in (("byom_rt_encoding", [_i, _i, _vp]), ("byom_rt_image", [_i, _vp, _i64, _i64]),
    ("byom_rt_image_code", [_i, _i, _i64, _vp, _i64, _i]),
    ("byom_rt_image_write", [_i, _i, _i64, _vp, _i64, _i]), ("byom_rt_image_run", [_i, _i, _i64, _i64]),
    ("byom_rt_image_read", [_i, _i, _i64, _i64, _vp]), ("byom_rt_image_free", [_i, _i]),
    ("byom_rt_counters", [_i, _vp, _i]), ("byom_rt_stats", [_i, _vp]), ("byom_rt_close", [_i]),
    ("byom_rt_open_card", [ctypes.c_char_p] * 3 + [_i, _i64, _i64, _i64, _i64, _i, ctypes.c_char_p, PACK, _vp, _i])):
    getattr(L, _name).argtypes = _args
L.byom_rt_error.restype = ctypes.c_char_p
COUNTERS = ("total", "cycles", "issues", "bubble", "stall_scalar", "stall_dma_wait", "stall_pop", "stall_push",
    "stall_vex", "stall_mm_queue", "stall_mm_output", "stall_other", "refetch", "stall_xlu_order",
    "stall_xlu_tile", "stall_vmem_split")


def check(rc):
    if rc < 0:
        raise RuntimeError(L.byom_rt_error().decode())
    return rc

class Image:
    def __init__(self, dev, rows):
        rows = np.ascontiguousarray(rows, np.uint16)
        self.dev = dev
        self.id = check(L.byom_rt_image(dev.d, rows.ctypes.data, len(rows), 0))

    def code(self, word, enc, boot=False):
        c = np.frombuffer(self.dev.encoding(bytes(enc)), np.uint8)
        check(L.byom_rt_image_code(self.dev.d, self.id, word, c.ctypes.data, len(c), int(boot)))

    def write(self, row, rows):
        rows = np.ascontiguousarray(rows, np.uint16)
        check(L.byom_rt_image_write(self.dev.d, self.id, row, rows.ctypes.data, len(rows), rows.shape[1]))

    def run(self, boot_bytes):
        check(L.byom_rt_image_run(self.dev.d, self.id, 0, boot_bytes))

    def read(self, row, nrows):
        first = row - row % 16
        out = np.zeros((row - first + nrows, 32), np.uint16)
        check(L.byom_rt_image_read(self.dev.d, self.id, first, len(out), out.ctypes.data))
        return out[row - first:]

    def free(self):
        check(L.byom_rt_image_free(self.dev.d, self.id))

class Device:
    def __init__(self, info, card):
        self.info = info
        isa = L.byom_isa_open(json.dumps(info).encode())
        if not isa:
            raise ValueError(L.byom_isa_error().decode())
        out = np.zeros(8, np.int32)
        L.byom_isa_info(isa, out.ctypes.data)
        L.byom_isa_close(isa)
        bundle_bytes = int(out[0])
        mode = info.get("mxu_arith", {}).get("mode_reset")
        self.d = check(L.byom_rt_open_card(
            card.encode(), info["compute_unit"].encode(), info["vmem_layout"].encode(), info["lanes"],
            info["imem_bundles"] * bundle_bytes, 0, 1 << 20, -1 if mode is None else mode, 60000, None, PACK(), None,
            int(info["perf_counters"])))
        bits = np.zeros(20, np.int32)
        if L.byom_imm_bits(json.dumps(info).encode(), 1, bits.ctypes.data) != 0:
            raise ValueError(L.byom_error().decode())
        check(L.byom_rt_encoding(self.d, bundle_bytes, bits.ctypes.data))

    def encoding(self, enc):
        out = np.zeros(len(enc) * 2 + 64, np.uint8)
        n = L.byom_isa_card_encoding(json.dumps(self.info).encode(), enc, len(enc), out.ctypes.data)
        if n < 0:
            raise ValueError(L.byom_isa_error().decode())
        return out[:n].tobytes()

    def counters(self):
        v = np.zeros(len(COUNTERS), np.int64)
        n = check(L.byom_rt_counters(self.d, v.ctypes.data, len(v)))
        return dict(zip(COUNTERS[:n], v[:n].tolist()))

    def run_us(self):
        s = np.zeros(8, np.int64)
        L.byom_rt_stats(self.d, s.ctypes.data)
        return int(s[7])

    def close(self):
        if self.d is not None:
            L.byom_rt_close(self.d)
            self.d = None
