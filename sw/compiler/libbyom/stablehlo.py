"""StableHLO rewrites from torch-exported modules to the forms libbyom lowers (applied before hlo-opt)"""
import math

import ml_dtypes
import numpy as np

SMALL_PARAM = 4096

def split_variadic_reduces(module, ir, hlo):
    builders = {"stablehlo.add": hlo.AddOp, "stablehlo.maximum": hlo.MaxOp, "stablehlo.minimum": hlo.MinOp,
        "stablehlo.multiply": hlo.MulOp}
    found = []

    def walk(op):
        for region in op.regions:
            for block in region.blocks:
                for child in block.operations:
                    walk(child.operation)
        if op.name == "stablehlo.reduce" and len(op.results) > 1:
            found.append(op)

    walk(module.operation)
    for op in found:
        n = len(op.results)
        operands = list(op.operands)
        body = op.regions[0].blocks[0]
        args = list(body.arguments)
        ret = list(body.operations)[-1]
        kinds = []
        for i, v in enumerate(ret.operands):
            d = v.owner
            if d.name not in builders:
                break
            x, y = list(d.operands)
            if not ((x == args[i] and y == args[n + i]) or (x == args[n + i] and y == args[i])):
                break
            kinds.append(d.name)
        if len(kinds) != n:
            continue
        for i in range(n):
            init = operands[n + i]
            with ir.InsertionPoint(op), op.location:
                new = hlo.ReduceOp([op.results[i].type], [operands[i]], [init], op.attributes["dimensions"])
                blk = new.regions[0].blocks.append(init.type, init.type)
                with ir.InsertionPoint(blk):
                    r = builders[kinds[i]](blk.arguments[0], blk.arguments[1])
                    hlo.ReturnOp([r.result])
            op.results[i].replace_all_uses_with(new.results[0])
        op.erase()

def ops_named(module, *names):
    found = []

    def walk(op):
        for region in op.regions:
            for block in region.blocks:
                for child in block.operations:
                    walk(child.operation)
        if op.name in names:
            found.append(op)

    walk(module.operation)
    return found

def shape_of(ir, v):
    return list(ir.RankedTensorType(v.type).shape)

def producer(v, name):
    owner = v.owner
    return owner if getattr(owner, "name", None) == name else None

def leading_merge(src, dst):
    """Number of leading src dims merged into dst[0] when src[j:] == dst[1:], else None."""
    for j in range(2, len(src) + 1):
        if math.prod(src[:j]) == dst[0] and src[j:] == dst[1:]:
            return j
    return None

def dot_numbers(hlo, op):
    if op.name == "stablehlo.dot": return [], [], [1], [0]
    d = hlo.DotDimensionNumbers(op.attributes["dot_dimension_numbers"])
    return (list(d.lhs_batching_dimensions), list(d.rhs_batching_dimensions), list(d.lhs_contracting_dimensions),
        list(d.rhs_contracting_dimensions))

def new_dot(ir, hlo, op, lhs, rhs, shape, lb, rb, lc, rc):
    kw = {}
    if "precision_config" in op.attributes:
        kw["precision_config"] = op.attributes["precision_config"]
    numbers = hlo.DotDimensionNumbers.get(lhs_batching_dimensions=lb, rhs_batching_dimensions=rb,
        lhs_contracting_dimensions=lc, rhs_contracting_dimensions=rc)
    out = ir.RankedTensorType.get(shape, ir.RankedTensorType(op.results[0].type).element_type)
    return hlo.DotGeneralOp(out, lhs, rhs, numbers, **kw)

def fold_operand_layouts_into_dots(module, ir, hlo):
    while _fold_one_operand_layout(module, ir, hlo): pass

def _fold_one_operand_layout(module, ir, hlo):
    for op in ops_named(module, "stablehlo.dot_general"):
        lb, rb, lc, rc = dot_numbers(hlo, op)
        operands = list(op.operands)
        for side in (0, 1):
            v = operands[side]
            dims = list(range(len(shape_of(ir, v))))
            moved = False
            while True:
                t = producer(v, "stablehlo.transpose")
                r = producer(v, "stablehlo.reshape")
                if t is not None:
                    perm = list(ir.DenseI64ArrayAttr(t.attributes["permutation"]))
                    dims = [None if d is None else perm[d] for d in dims]
                    v, moved = t.operands[0], True
                elif r is not None:
                    src, cur = shape_of(ir, r.operands[0]), shape_of(ir, v)
                    if [e for e in src if e != 1] != [e for e in cur if e != 1]:
                        break
                    nz_src = [d for d in range(len(src)) if src[d] != 1]
                    nz_cur = [d for d in range(len(cur)) if cur[d] != 1]
                    to_src = dict(zip(nz_cur, nz_src))
                    dims = [None if d is None else to_src.get(d) for d in dims]
                    v = r.operands[0]
                else:
                    break
            xs = shape_of(ir, v)
            if not moved or not xs or xs[-1] == 1:
                continue
            nz = [d for d in range(len(xs)) if xs[d] != 1]
            if sorted(d for d in dims if d is not None) != nz:
                continue
            sq = {d: i for i, d in enumerate(nz)}
            opshape = shape_of(ir, operands[side])
            if any(dims[i] is None and opshape[i] != 1 for i in range(len(dims))):
                continue
            b, c = (lb, lc) if side == 0 else (rb, rc)
            if any(dims[i] is None for i in b + c):
                continue
            free = [i for i in range(len(dims)) if i not in b + c and dims[i] is not None]
            if [sq[dims[i]] for i in free] != sorted(sq[dims[i]] for i in free) or \
                    len(free) != len([i for i in range(len(dims)) if i not in b + c and opshape[i] != 1]) or \
                    any(opshape[i] == 1 for i in range(len(dims)) if i not in b + c):
                continue
            nb, nc = [sq[dims[i]] for i in b], [sq[dims[i]] for i in c]
            et = ir.RankedTensorType(v.type).element_type
            with ir.InsertionPoint(op), op.location:
                x = v if len(nz) == len(xs) else hlo.ReshapeOp(ir.RankedTensorType.get([xs[d] for d in nz], et), v).result
                ins = [x, operands[1]] if side == 0 else [operands[0], x]
                dims_new = (nb, rb, nc, rc) if side == 0 else (lb, nb, lc, nc)
                d = new_dot(ir, hlo, op, ins[0], ins[1], shape_of(ir, op.results[0]), *dims_new)
            op.results[0].replace_all_uses_with(d.result)
            op.erase()
            return True
    return False

def unmerge_batch_dots(module, ir, hlo):
    """dot_general(reshape([b0,b1,..] -> [b0*b1,..]) x2, batch 0) -> dot_general with batch dims (0, 1, ..)."""
    for op in ops_named(module, "stablehlo.dot_general"):
        lb, rb, lc, rc = dot_numbers(hlo, op)
        if lb != [0] or rb != [0]:
            continue
        lhs, rhs = list(op.operands)
        ld, rd = producer(lhs, "stablehlo.reshape"), producer(rhs, "stablehlo.reshape")
        if ld is None or rd is None:
            continue
        L, R = ld.operands[0], rd.operands[0]
        Ls, Rs = shape_of(ir, L), shape_of(ir, R)
        j = leading_merge(Ls, shape_of(ir, lhs))
        if j is None or j != leading_merge(Rs, shape_of(ir, rhs)) or Ls[:j] != Rs[:j]:
            continue
        shape = Ls[:j] + shape_of(ir, op.results[0])[1:]
        with ir.InsertionPoint(op), op.location:
            d = new_dot(ir, hlo, op, L, R, shape, list(range(j)), list(range(j)), [c + j - 1 for c in lc],
                        [c + j - 1 for c in rc])
            back = hlo.ReshapeOp(op.results[0].type, d.result)
        op.results[0].replace_all_uses_with(back.result)
        op.erase()

def unflatten_dots(module, ir, hlo):
    for op in ops_named(module, "stablehlo.dot", "stablehlo.dot_general"):
        lb, rb, lc, rc = dot_numbers(hlo, op)
        lhs, rhs = list(op.operands)
        if lb or rb or lc != [1] or len(shape_of(ir, lhs)) != 2 or len(shape_of(ir, rhs)) != 2:
            continue
        ld = producer(lhs, "stablehlo.reshape")
        if ld is None:
            continue
        X = ld.operands[0]
        Xs, ls = shape_of(ir, X), shape_of(ir, lhs)
        split = [p for p in range(2, len(Xs)) if math.prod(Xs[:p]) == ls[0] and math.prod(Xs[p:]) == ls[1]]
        if not split:
            continue
        lead = Xs[:split[0]]
        shape = lead + [shape_of(ir, op.results[0])[1]]
        with ir.InsertionPoint(op), op.location:
            if len(lead) + 1 != len(Xs):
                X = hlo.ReshapeOp(ir.RankedTensorType.get(lead + [ls[1]], ir.RankedTensorType(X.type).element_type),
                                  X).result
            d = new_dot(ir, hlo, op, X, rhs, shape, [], [], [len(lead)], rc)
            back = hlo.ReshapeOp(op.results[0].type, d.result)
        op.results[0].replace_all_uses_with(back.result)
        op.erase()

def fold_reshape_pairs(module, ir, hlo):
    for op in ops_named(module, "stablehlo.reshape"):
        inner = producer(op.operands[0], "stablehlo.reshape")
        src = inner.operands[0] if inner is not None else op.operands[0]
        if inner is None and shape_of(ir, src) != shape_of(ir, op.results[0]):
            continue
        with ir.InsertionPoint(op), op.location:
            new = src if shape_of(ir, src) == shape_of(ir, op.results[0]) else \
                hlo.ReshapeOp(op.results[0].type, src).result
        op.results[0].replace_all_uses_with(new)
        op.erase()
        if inner is not None and not list(inner.results[0].uses):
            inner.erase()

def sink_reshapes_through_bias(module, ir, hlo):
    for op in ops_named(module, "stablehlo.add"):
        operands = list(op.operands)
        for i in (0, 1):
            r = producer(operands[i], "stablehlo.reshape")
            bc = producer(operands[1 - i], "stablehlo.broadcast_in_dim")
            if r is None or bc is None:
                continue
            Y, b = r.operands[0], bc.operands[0]
            Ys, rs = shape_of(ir, Y), shape_of(ir, op.results[0])
            dims = list(ir.DenseI64ArrayAttr(bc.attributes["broadcast_dimensions"]))
            if dims != [len(rs) - 1] or len(shape_of(ir, b)) != 1 or Ys[-1] != rs[-1] or len(Ys) == len(rs) == 1:
                continue        # (a reshape keeping the minor dim either way: torch's patchify grid [1, 14, 14, D])
            with ir.InsertionPoint(op), op.location:
                wide = hlo.BroadcastInDimOp(Y.type, b, [len(Ys) - 1])
                pair = [Y, wide.result] if i == 0 else [wide.result, Y]
                s = hlo.AddOp(*pair)
                back = hlo.ReshapeOp(op.results[0].type, s.result)
            op.results[0].replace_all_uses_with(back.result)
            op.erase()
            break

def splat_value(ir, v):
    c = producer(v, "stablehlo.constant")
    if c is None:
        return None
    attr = ir.DenseElementsAttr(c.attributes["value"])
    return attr.get_splat_value() if attr.is_splat else None

def sink_unit_reshapes(module, ir, hlo):
    unary = ("stablehlo.convert", "stablehlo.negate", "stablehlo.exponential", "stablehlo.rsqrt", "stablehlo.tanh")
    binary = ("stablehlo.multiply", "stablehlo.divide", "stablehlo.add", "stablehlo.subtract", "stablehlo.maximum",
        "stablehlo.minimum")
    squeeze = lambda shape: [d for d in shape if d != 1]
    changed = True
    while changed:
        changed = False
        for op in ops_named(module, *unary, *binary):
            r = [v for v in op.operands if producer(v, "stablehlo.reshape") is not None]
            if len(r) != 1:
                continue
            x = r[0].owner.operands[0]
            xs, rs = shape_of(ir, x), shape_of(ir, r[0])
            if len(rs) <= len(xs) or squeeze(rs) != squeeze(xs):
                continue
            others = [v for v in op.operands if v != r[0]]
            if any(splat_value(ir, v) is None for v in others):
                continue
            et = ir.RankedTensorType(op.results[0].type).element_type
            with ir.InsertionPoint(op), op.location:
                ins = [x if v == r[0] else hlo.ConstantOp(ir.DenseElementsAttr.get_splat(
                    ir.RankedTensorType.get(xs, ir.RankedTensorType(v.type).element_type), splat_value(ir, v))).result
                    for v in op.operands]
                new = ir.Operation.create(op.name, operands=ins, results=[ir.RankedTensorType.get(xs, et)],
                                          attributes={k: op.attributes[k] for k in op.attributes})
                out = hlo.ReshapeOp(op.results[0].type, new.results[0])
            op.results[0].replace_all_uses_with(out.result)
            op.erase()
            changed = True
            break

def merge_groups(src, dst):
    groups, i = [], 0
    for d in dst:
        g, p = [], 1
        while i < len(src) and (not g or p < d):
            p *= src[i]
            g.append(i)
            i += 1
        if p != d:
            return None
        groups.append(g)
    while groups and i < len(src) and src[i] == 1:
        groups[-1].append(i)
        i += 1
    return groups if i == len(src) else None

def unflatten_slices(module, ir, hlo):
    for op in ops_named(module, "stablehlo.slice"):
        r = producer(op.operands[0], "stablehlo.reshape")
        if r is None:
            continue
        X = r.operands[0]
        Xs, rs = shape_of(ir, X), shape_of(ir, op.operands[0])
        groups = merge_groups(Xs, rs)
        start = list(ir.DenseI64ArrayAttr(op.attributes["start_indices"]))
        limit = list(ir.DenseI64ArrayAttr(op.attributes["limit_indices"]))
        strides = list(ir.DenseI64ArrayAttr(op.attributes["strides"]))
        if groups is None or any(s != 1 for s in strides) or all(len(g) == 1 for g in groups):
            continue
        new_start, new_limit, ok = [], [], True
        for g, s, l in zip(groups, start, limit):
            inner = math.prod(Xs[k] for k in g[1:])
            if s % inner or l % inner:
                ok = False
                break
            new_start += [s // inner] + [0] * (len(g) - 1)
            new_limit += [l // inner] + [Xs[k] for k in g[1:]]
        if not ok:
            continue
        with ir.InsertionPoint(op), op.location:
            sl = hlo.SliceOp(X, new_start, new_limit, [1] * len(Xs))
            back = hlo.ReshapeOp(op.results[0].type, sl.result)
        op.results[0].replace_all_uses_with(back.result)
        op.erase()

def scalar_factor(ir, v):
    m = producer(v, "stablehlo.multiply")
    if m is None:
        return None
    a, b = list(m.operands)
    for x, y in ((a, b), (b, a)):
        c = splat_value(ir, y)
        if c is None:
            bc = producer(y, "stablehlo.broadcast_in_dim")
            c = splat_value(ir, bc.operands[0]) if bc is not None else None
        if c is not None:
            return x, c
    return None

def hoist_dot_operand_scale(module, ir, hlo):
    for op in ops_named(module, "stablehlo.dot_general", "stablehlo.dot"):
        operands = list(op.operands)
        for i in (0, 1):
            sf = scalar_factor(ir, operands[i])
            if sf is None or len(list(operands[i].uses)) != 1 or float_value(ir, sf[1]) is None:
                continue
            x, c = sf
            new_operands = [x, operands[1]] if i == 0 else [operands[0], x]
            out_t = op.results[0].type
            with ir.InsertionPoint(op), op.location:
                attrs = {n: op.attributes[n] for n in op.attributes} if all(
                    isinstance(n, str) for n in op.attributes) else {n.name: n.attr for n in op.attributes}
                d = ir.Operation.create(op.name, results=[out_t], operands=new_operands, attributes=attrs)
                const = hlo.ConstantOp(ir.DenseElementsAttr.get_splat(out_t, ir.FloatAttr.get(
                    ir.RankedTensorType(out_t).element_type, ir.FloatAttr(c).value)))
                m = hlo.MulOp(d.results[0], const.result)
            op.results[0].replace_all_uses_with(m.result)
            op.erase()
            break

def clamp_to_min_max(module, ir, hlo):
    for op in ops_named(module, "stablehlo.clamp"):
        lo, x, hi = list(op.operands)
        xs = shape_of(ir, x)
        if any(shape_of(ir, v) not in (xs, []) for v in (lo, hi)): continue
        with ir.InsertionPoint(op), op.location:
            lo, hi = (v if shape_of(ir, v) == xs else hlo.BroadcastInDimOp(x.type, v, []).result for v in (lo, hi))
            r = hlo.MinOp(hlo.MaxOp(x, lo).result, hi)
        op.results[0].replace_all_uses_with(r.result)
        op.erase()

def is_integer(ir, t):
    try:
        ir.IntegerType(ir.RankedTensorType(t).element_type)
        return True
    except Exception:
        return False

def is_index(ir, t):
    return is_integer(ir, t) and ir.IntegerType(ir.RankedTensorType(t).element_type).width not in (4, 8)

def float_value(ir, a):
    try:
        return ir.FloatAttr(a).value
    except Exception:
        return None

def index_values(ir, entry):
    out = {a for a in entry.arguments if is_index(ir, a.type)}
    consts = set()
    for op in entry.operations:
        op = op.operation
        names = list(op.operands)
        if op.name == "stablehlo.constant":
            consts.update(op.results)
        elif op.name == "stablehlo.iota" or names and all(n in out or n in consts for n in names) and \
                any(n in out for n in names):
            out.update(op.results)
    return out

def _erase_unused(entry):
    changed = True
    while changed:
        changed = False
        for op in reversed(list(entry.operations)):
            op = op.operation
            if op.name != "func.return" and all(len(list(r.uses)) == 0 for r in op.results):
                op.erase()
                changed = True

def host_prologue(text, ir, mlir, host_args=(), inputs=None):
    """Split main into (host, device) programs"""
    oid = lambda o: id(o.operation) if hasattr(o, "operation") else id(o)

    def entry_of(m):
        main = [op for op in ops_named(m, "func.func") if str(op.attributes["sym_name"]) == '"main"'][0]
        return main, main.regions[0].blocks[0]

    with mlir.make_ir_context():
        module = ir.Module.parse(text)
        main, entry = entry_of(module)
        host, taint, index = set(), set(), index_values(ir, entry)
        wonly = set()
        from_in = set()
        for a in entry.arguments:
            t = ir.RankedTensorType(a.type)
            if inputs is not None and a.arg_number in inputs:
                from_in.add(a)
            if is_integer(ir, a.type) or a.arg_number in host_args:
                host.add(a)
                taint.add(a)
                if a.arg_number in host_args:
                    wonly.add(a)
            elif math.prod(t.shape) <= SMALL_PARAM and (inputs is None or a.arg_number not in inputs):
                host.add(a)
                wonly.add(a)
        args_of = {a: frozenset() if is_integer(ir, a.type) else frozenset([a.arg_number]) for a in entry.arguments}
        ints = {a for a in entry.arguments if is_index(ir, a.type)} | set(index)       # (values of integer inputs)
        weight_args = frozenset(host_args) | (frozenset() if inputs is None else frozenset(a.arg_number 
            for a in entry.arguments) - set(inputs))
        moved, keep = set(), []
        layout_ops = ("stablehlo.reshape", "stablehlo.transpose", "stablehlo.pad", "stablehlo.slice", "stablehlo.concatenate")

        def layout_chain(v):
            ops = []
            for u in v.uses:
                o = u.owner
                o = o.operation if hasattr(o, "operation") else o
                if o.name not in layout_ops:
                    return None
                ops.append(o)
                for r in o.results:
                    sub = layout_chain(r)
                    if sub is not None:
                        ops += sub
            return ops
        views = set()
        for a in entry.arguments:
            if a in taint:
                continue
            chain = layout_chain(a)
            if chain is None:
                lay = [u.owner.operation if hasattr(u.owner, "operation") else u.owner for u in a.uses]
                lay = [o for o in lay if o.name in layout_ops]
                chain = lay + [s for o in lay for r in o.results for s in (layout_chain(r) or [])] if lay else None
                if chain and any(o.name == "stablehlo.transpose" and len(shape_of(ir, o.results[0])) >= 4 for o in chain):
                    views.add(a)
            if chain and any(o.name == "stablehlo.transpose" and len(shape_of(ir, o.results[0])) >= 4 for o in chain):
                host.add(a)
                taint.add(a)
        number = {}
        for at, op in enumerate(entry.operations):
            op = op.operation
            number[oid(op)] = at
            if op.name == "func.return":
                continue
            names = list(op.operands)
            if any(n in from_in for n in names):
                from_in.update(op.results)
            if op.name in ("stablehlo.constant", "stablehlo.iota"):
                ok, tainted = True, op.name == "stablehlo.iota"
            elif op.name in DOTS + ("stablehlo.convolution",):
                ok = tainted = all(n in index or n in host and n not in taint for n in names) and \
                    any(n in index for n in names) or bool(names) and all(n in wonly for n in names)
            elif op.name == "stablehlo.gather":
                ok, tainted = names[1] in taint, True
            else:
                ok = bool(names) and all(n in host for n in names)
                tainted = any(n in taint for n in names)
            if any(n in views for n in names):
                if op.name in layout_ops and ok:
                    views.update(op.results)
                else:
                    ok = False
            if op.name == "stablehlo.constant" or names and all(n in wonly for n in names):
                wonly.update(op.results)
            of = frozenset().union(*(args_of.get(n, frozenset()) for n in names))
            for r in op.results:
                args_of[r] = of
            via_ints = op.name == "stablehlo.iota" or any(n in ints for n in names)
            if via_ints:
                ints.update(op.results)
            if ok and len(of) > 1 and not via_ints and not of <= weight_args:
                ok = False
            if ok:
                host.update(op.results)
            if ok and tainted:
                taint.update(op.results)
                moved.add(oid(op))
                keep.append(op)
        layout = ("stablehlo.broadcast_in_dim",)
        changed = True
        while changed:
            changed = False
            for op in keep:
                if oid(op) in moved and op.name in layout and \
                        all(oid(u.owner) not in moved for r in op.results for u in r.uses):
                    moved.discard(oid(op))
                    changed = True
        keep = [op for op in keep if oid(op) in moved]
        frontier = [(number[oid(op)], k) for op in keep if op.name != "stablehlo.constant"
                    for k, r in enumerate(op.results) if any(oid(u.owner) not in moved for u in r.uses)]
        wflags = [r not in from_in if inputs is not None else r in wonly for op in keep
                  if op.name != "stablehlo.constant"
                  for k, r in enumerate(op.results) if any(oid(u.owner) not in moved for u in r.uses)]
    if not frontier: return None
    with mlir.make_ir_context():
        m = ir.Module.parse(text)
        main, entry = entry_of(m)
        values = {(at, k): r for at, op in enumerate(entry.operations) for k, r in enumerate(op.operation.results)}
        ret = list(entry.operations)[-1]
        outs = [values[n] for n in frontier]
        with ir.InsertionPoint(ret), ret.location:
            ir.Operation.create("func.return", operands=outs)
        ret.erase()
        _erase_unused(entry)        # (what the device computes: the host program then reads only what it needs)
        ftype = ir.FunctionType(ir.TypeAttr(main.attributes["function_type"]).value)
        main.attributes["function_type"] = ir.TypeAttr.get(ir.FunctionType.get(ftype.inputs, [v.type for v in outs]))
        if "res_attrs" in main.attributes:
            del main.attributes["res_attrs"]
        host_text = str(m)
    with mlir.make_ir_context():
        m = ir.Module.parse(text)
        main, entry = entry_of(m)
        values = {(at, k): r for at, op in enumerate(entry.operations) for k, r in enumerate(op.operation.results)}
        added = []
        for n in frontier:
            arg = entry.add_argument(values[n].type, ir.Location.unknown())
            values[n].replace_all_uses_with(arg)
            added.append(arg)
        _erase_unused(entry)
        ftype = ir.FunctionType(ir.TypeAttr(main.attributes["function_type"]).value)
        inputs = list(ftype.inputs) + [a.type for a in added]
        main.attributes["function_type"] = ir.TypeAttr.get(ir.FunctionType.get(inputs, ftype.results))
        if "arg_attrs" in main.attributes:
            del main.attributes["arg_attrs"]
        device_text = str(m)
    return host_text, device_text, len(frontier), wflags

def host_subset(text, ir, mlir, keep):
    with mlir.make_ir_context():
        m = ir.Module.parse(text)
        main = [op for op in ops_named(m, "func.func") if str(op.attributes["sym_name"]) == '"main"'][0]
        entry = main.regions[0].blocks[0]
        ret = list(entry.operations)[-1]
        outs = [v for k, v in enumerate(ret.operands) if k in keep]
        with ir.InsertionPoint(ret), ret.location:
            ir.Operation.create("func.return", operands=outs)
        ret.erase()
        _erase_unused(entry)
        ftype = ir.FunctionType(ir.TypeAttr(main.attributes["function_type"]).value)
        main.attributes["function_type"] = ir.TypeAttr.get(ir.FunctionType.get(ftype.inputs, [v.type for v in outs]))
        return str(m)

def used_args(text, ir, mlir):
    with mlir.make_ir_context():
        m = ir.Module.parse(text)
        main = [op for op in ops_named(m, "func.func") if str(op.attributes["sym_name"]) == '"main"'][0]
        entry = main.regions[0].blocks[0]
        args = list(entry.arguments)
        return {k for k, a in enumerate(args) if any(True for _ in a.uses)}, len(args)

def reduce_add_of(ir, v):
    r = producer(v, "stablehlo.reduce")
    if r is None or len(r.results) != 1:
        return None
    body = list(r.regions[0].blocks[0].operations)
    if body[0].name != "stablehlo.add" or splat_value(ir, r.operands[1]) is None:
        return None
    return r

def scaled(ir, v):
    m = producer(v, "stablehlo.multiply")
    if m is None:
        return None
    a, b = list(m.operands)
    for x, y in ((a, b), (b, a)):
        c = splat_value(ir, y)
        if c is not None and float_value(ir, c) is not None:
            return x, float_value(ir, c)
    return None

def two_pass_variance(module, ir, hlo):
    """max(E[x^2] - E[x]^2, 0) with E = reduce_add * (1/n) -> E[(x - E[x])^2]."""
    for op in ops_named(module, "stablehlo.subtract"):
        e2, m2 = list(op.operands)
        sq = producer(m2, "stablehlo.multiply")
        s2 = scaled(ir, e2)
        if sq is None or s2 is None or sq.operands[0] != sq.operands[1]:
            continue
        mean = sq.operands[0]
        s1 = scaled(ir, mean)
        if s1 is None or s1[1] != s2[1]:
            continue
        r1, r2 = reduce_add_of(ir, s1[0]), reduce_add_of(ir, s2[0])
        if r1 is None or r2 is None:
            continue
        xx = producer(r2.operands[0], "stablehlo.multiply")
        x = r1.operands[0]
        if xx is None or xx.operands[0] != x or xx.operands[1] != x:
            continue
        dims = list(ir.DenseI64ArrayAttr(r1.attributes["dimensions"]))
        if dims != list(ir.DenseI64ArrayAttr(r2.attributes["dimensions"])):
            continue
        keep = [d for d in range(len(shape_of(ir, x))) if d not in dims]
        users = [u.owner for u in op.results[0].uses]
        target = op
        if len(users) == 1 and getattr(users[0], "name", None) == "stablehlo.maximum":
            mx = users[0]
            other = [v for v in mx.operands if v != op.results[0]]
            if other and splat_value(ir, other[0]) is not None and float_value(ir, splat_value(ir, other[0])) == 0:
                target = mx
        with ir.InsertionPoint(op), op.location:
            wide = hlo.BroadcastInDimOp(x.type, mean, keep)
            d = hlo.SubtractOp(x, wide.result)
            dd = hlo.MulOp(d.result, d.result)
            red = hlo.ReduceOp([op.results[0].type], [dd.result], [r2.operands[1]], r2.attributes["dimensions"])
            init_t = r2.operands[1].type
            blk = red.regions[0].blocks.append(init_t, init_t)
            with ir.InsertionPoint(blk):
                hlo.ReturnOp([hlo.AddOp(blk.arguments[0], blk.arguments[1]).result])
            scale = producer(e2, "stablehlo.multiply")
            c = [v for v in scale.operands if splat_value(ir, v) is not None][0]
            var = hlo.MulOp(red.results[0], c)
        target.results[0].replace_all_uses_with(var.result)

ERF_TANH = (1.1296, 0.09985)

def erf_as_tanh(module, ir, hlo):
    """chlo.erf in 1 + erf(z) or GELU -> tanh(u), u = z (a + b z^2), a, b > 0"""
    a, b = ERF_TANH
    for op in ops_named(module, "stablehlo.composite"):
        if ir.StringAttr(op.attributes["name"]).value != "chlo.erf":
            continue
        z = op.operands[0]
        et = ir.RankedTensorType(z.type).element_type
        c = lambda v: hlo.ConstantOp(ir.DenseElementsAttr.get_splat(z.type, ir.FloatAttr.get(et, v))).result
        res = op.results[0]
        plus_one = [u.owner for u in res.uses if _name_of(u.owner) == "stablehlo.add" and
                    any(x != res and splat_value(ir, x) is not None and
                        float(ir.FloatAttr(splat_value(ir, x)).value) == 1.0 for x in u.owner.operands)]
        gelu = _exact_gelu(ir, z, plus_one)
        if gelu is not None:
            x, k, h, final = gelu
            add = plus_one[0]
            with ir.InsertionPoint(final), final.location:
                cx = lambda v: hlo.ConstantOp(ir.DenseElementsAttr.get_splat(x.type, ir.FloatAttr.get(et, v))).result
                x2 = hlo.MulOp(x, x).result
                sg = hlo.LogisticOp(hlo.MulOp(x, hlo.AddOp(hlo.MulOp(x2, cx(2 * b * k ** 3)).result,
                                                         cx(2 * a * k)).result).result).result
                y = hlo.MulOp(x, sg).result
                if abs(2 * h - 1) > 1e-12:
                    y = hlo.MulOp(y, cx(2 * h)).result
            final.results[0].replace_all_uses_with(y)
            final.erase()
            add.erase()
            op.erase()
            continue
        if not plus_one or len(plus_one) != len(list(res.uses)):
            continue
        with ir.InsertionPoint(op), op.location:
            z2 = hlo.MulOp(z, z).result
            s2 = hlo.LogisticOp(hlo.MulOp(z, hlo.AddOp(hlo.MulOp(z2, c(2 * b)).result, c(2 * a)).result).result)
            two_s = hlo.MulOp(s2.result, c(2.0)).result
            for add in plus_one:
                add.results[0].replace_all_uses_with(two_s)
                add.erase()
        op.erase()

def _name_of(o):
    return o.operation.name if hasattr(o, "operation") else getattr(o, "name", None)

def _exact_gelu(ir, z, plus_one):
    def splat_of(v):
        sv = splat_value(ir, v)
        return None if sv is None else float(ir.FloatAttr(sv).value)
    if len(plus_one) != 1 or _name(z) != "stablehlo.multiply":
        return None
    zx = [(x, splat_of(c)) for x, c in (z.owner.operands, z.owner.operands[::-1]) if splat_of(c) is not None]
    if not zx:
        return None
    x, k = zx[0]
    add = plus_one[0]
    us = list(add.results[0].uses)
    if len(us) != 1 or _name_of(us[0].owner) != "stablehlo.multiply":
        return None
    final = us[0].owner
    other = [v for v in final.operands if v != add.results[0]]
    if len(other) != 1 or _name(other[0]) != "stablehlo.multiply":
        return None
    hx = [(v, splat_of(c)) for v, c in (other[0].owner.operands, other[0].owner.operands[::-1])
          if splat_of(c) is not None]
    if not hx or hx[0][0] != x:
        return None
    return x, k, hx[0][1], final

def conv_patchify_to_dot(module, ir, hlo):
    """A convolution whose stride equals its 2-D window (no padding, dilation or groups)"""
    for op in ops_named(module, "stablehlo.convolution"):
        x, w = list(op.operands)
        dn = hlo.ConvDimensionNumbers(op.attributes["dimension_numbers"])
        isp, ksp, osp = (list(dn.input_spatial_dimensions), list(dn.kernel_spatial_dimensions),
                         list(dn.output_spatial_dimensions))
        xs, ws = shape_of(ir, x), shape_of(ir, w)
        k = [ws[d] for d in ksp]
        ints = lambda name: list(ir.DenseI64ArrayAttr(op.attributes[name])) if name in op.attributes else None
        pads = [int(v) for v in ir.DenseIntElementsAttr(op.attributes["padding"])] if "padding" in op.attributes else []
        groups = [ir.IntegerAttr(op.attributes[n]).value for n in ("feature_group_count", "batch_group_count")]
        if len(k) != 2 or ints("window_strides") != k or any(pads) or groups != [1, 1] or \
                (ints("lhs_dilation") or [1, 1]) != [1, 1] or (ints("rhs_dilation") or [1, 1]) != [1, 1]:
            continue
        (h, wd), (p, q) = [xs[d] for d in isp], k
        if h % p or wd % q or k == [2, 2]: continue
        B, C, O = xs[dn.input_batch_dimension], xs[dn.input_feature_dimension], ws[dn.kernel_output_feature_dimension]
        et = ir.RankedTensorType(x.type).element_type
        with ir.InsertionPoint(op), op.location:
            T = lambda shape: ir.RankedTensorType.get(shape, et)
            xt = hlo.TransposeOp(x, [dn.input_batch_dimension, isp[0], isp[1], dn.input_feature_dimension]).result
            x6 = hlo.ReshapeOp(T([B, h // p, p, wd // q, q, C]), xt).result
            x6 = hlo.TransposeOp(x6, [0, 1, 3, 2, 4, 5]).result
            x3 = hlo.ReshapeOp(T([B, (h // p) * (wd // q), p * q * C]), x6).result
            wt = hlo.TransposeOp(w, [ksp[0], ksp[1], dn.kernel_input_feature_dimension,
                                     dn.kernel_output_feature_dimension]).result
            w2 = hlo.ReshapeOp(ir.RankedTensorType.get([p * q * C, O], ir.RankedTensorType(w.type).element_type),
                               wt).result
            d = new_dot(ir, hlo, op, x3, w2, [B, (h // p) * (wd // q), O], [], [], [2], [0])
            d4 = hlo.ReshapeOp(T([B, h // p, wd // q, O]), d.result).result
            src = {dn.output_batch_dimension: 0, osp[0]: 1, osp[1]: 2, dn.output_feature_dimension: 3}
            r = hlo.TransposeOp(d4, [src[i] for i in range(4)])
        op.results[0].replace_all_uses_with(r.result)
        op.erase()

def conv_to_nhwc(module, ir, hlo):
    """A 2D convolution in any other layout (torch: NCHW / OIHW) -> transposes around one in NHWC / HWIO"""
    for op in ops_named(module, "stablehlo.convolution"):
        x, w = list(op.operands)
        dn = hlo.ConvDimensionNumbers(op.attributes["dimension_numbers"])
        isp, ksp, osp = (list(dn.input_spatial_dimensions), list(dn.kernel_spatial_dimensions),
                         list(dn.output_spatial_dimensions))
        if len(isp) != 2:
            continue
        xp = [dn.input_batch_dimension, *isp, dn.input_feature_dimension]
        wp = [*ksp, dn.kernel_input_feature_dimension, dn.kernel_output_feature_dimension]
        yp = [dn.output_batch_dimension, *osp, dn.output_feature_dimension]
        if xp == [0, 1, 2, 3] and wp == [0, 1, 2, 3] and yp == [0, 1, 2, 3]:
            continue
        ys = shape_of(ir, op.results[0])
        et = ir.RankedTensorType(op.results[0].type).element_type
        with ir.InsertionPoint(op), op.location:
            xt = hlo.TransposeOp(x, xp).result
            wt = hlo.TransposeOp(w, wp).result
            attrs = {k: op.attributes[k] for k in op.attributes}
            attrs["dimension_numbers"] = hlo.ConvDimensionNumbers.get(
                input_batch_dimension=0, input_feature_dimension=3, input_spatial_dimensions=[1, 2],
                kernel_input_feature_dimension=2, kernel_output_feature_dimension=3, kernel_spatial_dimensions=[0, 1],
                output_batch_dimension=0, output_feature_dimension=3, output_spatial_dimensions=[1, 2])
            conv = ir.Operation.create("stablehlo.convolution", operands=[xt, wt], attributes=attrs,
                                       results=[ir.RankedTensorType.get([ys[d] for d in yp], et)])
            r = hlo.TransposeOp(conv.results[0], [yp.index(i) for i in range(4)])
        op.results[0].replace_all_uses_with(r.result)
        op.erase()

_STEM_BINARY = {"stablehlo.multiply": "MulOp", "stablehlo.divide": "DivOp", "stablehlo.add": "AddOp",
    "stablehlo.subtract": "SubtractOp", "stablehlo.maximum": "MaxOp", "stablehlo.minimum": "MinOp"}
_STEM_UNARY = {"stablehlo.round_nearest_even": "RoundNearestEvenOp", "stablehlo.negate": "NegOp",
    "stablehlo.abs": "AbsOp"}

def _image_scalar(ir, v):
    bo = producer(v, "stablehlo.broadcast_in_dim")
    if bo is None:
        return None
    src = bo.operands[0]
    dims = list(ir.DenseI64ArrayAttr(bo.attributes["broadcast_dimensions"]))
    return src if all(dims[k] == 0 for k, e in enumerate(shape_of(ir, src)) if e != 1) else None

def _image_codes(ir, x):
    found = {}

    def walk(v, layout, depth):
        if depth > 64:
            return False
        o = v.owner
        name = o.name if hasattr(o, "name") else None
        if name is None:
            if is_integer(ir, v.type):
                return False
            key = (ir.BlockArgument(v).arg_number, tuple(op.results[0] for op in layout))
            found.setdefault("image", (v, list(layout), key))
            return found["image"][2] == key
        ops = list(o.operands)
        if name == "stablehlo.transpose":
            return list(ir.DenseI64ArrayAttr(o.attributes["permutation"]))[0] == 0 and walk(ops[0], [o] + layout, depth + 1)
        if name in _STEM_UNARY: return walk(ops[0], layout, depth + 1)
        if name not in _STEM_BINARY: return False
        image = [None, None]
        for k, u in enumerate(ops):
            c = _splat_const(ir, u)
            if c is not None:
                image[k] = ("const", c)
            elif _image_scalar(ir, u) is not None:
                image[k] = ("scalar", None)
            elif walk(u, layout, depth + 1):
                image[k] = ("image", None)
            else:
                return False
        kinds = [i[0] for i in image]
        if kinds.count("image") == 2: return name != "stablehlo.divide"
        if kinds.count("image") == 0: return False
        other = image[1 - kinds.index("image")]
        if name == "stablehlo.multiply": return True
        if name == "stablehlo.divide": return kinds[0] == "image"
        if other[0] != "const": return False

        return {"stablehlo.add": other[1] == 0, "stablehlo.subtract": other[1] == 0, "stablehlo.maximum": other[1] <= 0,
            "stablehlo.minimum": other[1] >= 0}[name]

    if not walk(x, [], 0) or "image" not in found: return None
    return found["image"][0], found["image"][1]

def _replay(ir, hlo, x, patches, memo):
    t = patches.type
    et = ir.RankedTensorType(t).element_type

    def rep(v):
        if v in memo:
            return memo[v]
        o = v.owner
        name = o.name if hasattr(o, "name") else None
        if name is None:
            out = patches
        else:
            ops = list(o.operands)
            if name == "stablehlo.transpose":
                out = rep(ops[0])
            elif name in _STEM_UNARY:
                out = getattr(hlo, _STEM_UNARY[name])(rep(ops[0])).result
            else:
                args = []
                for u in ops:
                    c = _splat_const(ir, u)
                    src = _image_scalar(ir, u) if c is None else None
                    args.append(splat(c) if c is not None else scalar(src) if src is not None else rep(u))
                out = getattr(hlo, _STEM_BINARY[name])(*args).result
        memo[v] = out
        return out

    def splat(c):
        return hlo.ConstantOp(ir.DenseElementsAttr.get_splat(t, ir.FloatAttr.get(et, float(c)))).result

    def scalar(src):
        n = math.prod(shape_of(ir, src))
        s1 = hlo.ReshapeOp(ir.RankedTensorType.get([n], ir.RankedTensorType(src.type).element_type), src).result
        if ir.RankedTensorType(s1.type).element_type != et:
            s1 = hlo.ConvertOp(ir.RankedTensorType.get([n], et), s1).result
        return hlo.BroadcastInDimOp(t, s1, [0]).result

    return rep(x)

def _stem_weights(ir, hlo, w):
    perm, v = list(range(4)), w
    while _name(v) == "stablehlo.transpose":
        p = list(ir.DenseI64ArrayAttr(v.owner.attributes["permutation"]))
        perm = [p[k] for k in perm]
        v = v.owner.operands[0]
    m = producer(v, "stablehlo.multiply")
    if m is None:
        return None
    for q, b in ((m.operands[0], m.operands[1]), (m.operands[1], m.operands[0])):
        bo = producer(b, "stablehlo.broadcast_in_dim")
        if _name(q) == "stablehlo.convert" and is_integer(ir, q.owner.operands[0].type) and bo is not None:
            ws = bo.operands[0]
            dims = list(ir.DenseI64ArrayAttr(bo.attributes["broadcast_dimensions"]))
            if any(perm.index(dims[k]) != 3 for k, e in enumerate(shape_of(ir, ws)) if e != 1):
                return None
            wi = q.owner.operands[0]
            if perm != [0, 1, 2, 3]:
                wi = hlo.TransposeOp(wi, perm).result
            return wi, ws
    return None

def _patches(ir, hlo, x, pads, k, s, out, K):
    """The patches of an NHWC image x for a k-window, s-stride convolution padded by pads (pad)"""
    (B, _, _, C), (kh, kw), (sh, sw), (Ho, Wo) = shape_of(ir, x), k, s, out
    et = ir.RankedTensorType(x.type).element_type
    zero = hlo.ConstantOp(ir.DenseElementsAttr.get_splat(ir.RankedTensorType.get([], et), ir.FloatAttr.get(et, 0.0))).result
    xp = hlo.PadOp(x, zero, ir.DenseI64ArrayAttr.get([0, pads[0], pads[2], 0]),
        ir.DenseI64ArrayAttr.get([0, pads[1], pads[3], 0]), ir.DenseI64ArrayAttr.get([0] * 4)).result
    taps = [hlo.SliceOp(xp, ir.DenseI64ArrayAttr.get([0, i, j, 0]),
        ir.DenseI64ArrayAttr.get([B, i + sh * (Ho - 1) + 1, j + sw * (Wo - 1) + 1, C]),
        ir.DenseI64ArrayAttr.get([1, sh, sw, 1])).result for i in range(kh) for j in range(kw)]
    p = hlo.ConcatenateOp(taps, 3).result
    return hlo.ReshapeOp(ir.RankedTensorType.get([B, Ho * Wo, K], et), p).result

def input_conv_patches(module, ir, hlo):
    patches = {}
    for op in ops_named(module, "stablehlo.convolution"):
        x, w = list(op.operands)
        q = None
        if _weight_arg(ir, x) is None:
            img = _image_codes(ir, x)
            if img is None:
                continue
            with ir.InsertionPoint(op), op.location:
                ws = _stem_weights(ir, hlo, w)
            if ws is None:
                continue
            q = (img, ws)
        dn = hlo.ConvDimensionNumbers(op.attributes["dimension_numbers"])
        if (dn.input_batch_dimension, list(dn.input_spatial_dimensions), dn.input_feature_dimension) != (0, [1, 2], 3) \
                or list(dn.kernel_spatial_dimensions) != [0, 1] or dn.kernel_input_feature_dimension != 2:
            continue
        ints = lambda name: list(ir.DenseI64ArrayAttr(op.attributes[name])) if name in op.attributes else [1, 1]
        groups = [ir.IntegerAttr(op.attributes[n]).value for n in ("feature_group_count", "batch_group_count")]
        if groups != [1, 1] or ints("lhs_dilation") != [1, 1] or ints("rhs_dilation") != [1, 1]:
            continue
        pads = [int(v) for v in ir.DenseIntElementsAttr(op.attributes["padding"])] if "padding" in op.attributes \
            else [0] * 4
        (B, _, _, C), (kh, kw, _, O) = shape_of(ir, x), shape_of(ir, w)
        (sh, sw), ys = ints("window_strides"), shape_of(ir, op.results[0])
        Ho, Wo = ys[1], ys[2]
        et, wt = ir.RankedTensorType(x.type).element_type, ir.RankedTensorType(w.type).element_type
        K = kh * kw * C
        with ir.InsertionPoint(op), op.location:
            if q is None:
                p3 = _patches(ir, hlo, x, pads, (kh, kw), (sh, sw), (Ho, Wo), K)
                w2 = hlo.ReshapeOp(ir.RankedTensorType.get([K, O], wt), w).result
            else:
                (arg, lops), (wi, ws) = q
                Kp = -(-K // 32) * 32
                key = (arg, tuple(l.results[0] for l in lops), tuple(pads), kh, kw, sh, sw, Kp)
                if key not in patches:
                    xi = arg
                    for lop in lops:
                        xi = hlo.TransposeOp(xi, lop.attributes["permutation"]).result
                    pp = _patches(ir, hlo, xi, pads, (kh, kw), (sh, sw), (Ho, Wo), K)
                    if Kp != K:
                        fz = hlo.ConstantOp(ir.DenseElementsAttr.get_splat(ir.RankedTensorType.get([], et),
                            ir.FloatAttr.get(et, 0.0))).result
                        pp = hlo.PadOp(pp, fz, ir.DenseI64ArrayAttr.get([0, 0, 0]), ir.DenseI64ArrayAttr.get([0, 0, Kp - K]),
                            ir.DenseI64ArrayAttr.get([0, 0, 0])).result
                    patches[key] = (pp, {})
                pp, rmemo = patches[key]
                p3 = _replay(ir, hlo, x, pp, rmemo)
                w2 = hlo.ReshapeOp(ir.RankedTensorType.get([K, O], ir.RankedTensorType(wi.type).element_type), wi).result
                if Kp != K:
                    it8 = ir.RankedTensorType(w2.type).element_type
                    iz = hlo.ConstantOp(ir.DenseElementsAttr.get_splat(ir.RankedTensorType.get([], it8),
                        ir.IntegerAttr.get(it8, 0))).result
                    w2 = hlo.PadOp(w2, iz, ir.DenseI64ArrayAttr.get([0, 0]), ir.DenseI64ArrayAttr.get([Kp - K, 0]),
                        ir.DenseI64ArrayAttr.get([0, 0])).result
                K = Kp
                w2 = hlo.ConvertOp(ir.RankedTensorType.get([K, O], wt), w2).result
                n = math.prod(shape_of(ir, ws))
                s1 = hlo.ReshapeOp(ir.RankedTensorType.get([n], ir.RankedTensorType(ws.type).element_type), ws).result
                if ir.RankedTensorType(s1.type).element_type != wt:
                    s1 = hlo.ConvertOp(ir.RankedTensorType.get([n], wt), s1).result
                w2 = hlo.MulOp(w2, hlo.BroadcastInDimOp(w2.type, s1, [1]).result).result
            d = new_dot(ir, hlo, op, p3, w2, [B, Ho * Wo, O], [], [], [2], [0])
            r = hlo.ReshapeOp(op.results[0].type, d.result)
        op.results[0].replace_all_uses_with(r.result)
        op.erase()

def pool_to_nhwc(module, ir, hlo):
    for op in ops_named(module, "stablehlo.reduce_window"):
        if len(op.operands) != 2:
            continue
        x, init = list(op.operands)
        ints = lambda name, d: list(ir.DenseI64ArrayAttr(op.attributes[name])) if name in op.attributes else [d] * 4
        win = ints("window_dimensions", 1)
        if len(win) != 4 or win[0] != 1 or win[1] != 1:
            continue
        body = list(op.regions[0].blocks[0].operations)[0].operation.name
        build = {"stablehlo.maximum": hlo.MaxOp, "stablehlo.add": hlo.AddOp}.get(body)
        if build is None:
            continue
        perm = [0, 2, 3, 1]
        pad = [int(v) for v in ir.DenseIntElementsAttr(op.attributes["padding"])] if "padding" in op.attributes else [0] * 8
        pad = [pad[2 * d:2 * d + 2] for d in range(4)]
        ys = shape_of(ir, op.results[0])
        et = ir.RankedTensorType(op.results[0].type).element_type
        with ir.InsertionPoint(op), op.location:
            xt = hlo.TransposeOp(x, perm).result
            arr = lambda v: ir.DenseI64ArrayAttr.get([v[d] for d in perm])
            padt = ir.DenseIntElementsAttr.get(np.asarray([pad[d] for d in perm], np.int64))
            new = hlo.ReduceWindowOp([ir.RankedTensorType.get([ys[d] for d in perm], et)], [xt], [init], arr(win),
                window_strides=arr(ints("window_strides", 1)), base_dilations=arr(ints("base_dilations", 1)),
                window_dilations=arr(ints("window_dilations", 1)), padding=padt)
            blk = new.regions[0].blocks.append(init.type, init.type)
            with ir.InsertionPoint(blk):
                hlo.ReturnOp([build(blk.arguments[0], blk.arguments[1]).result])
            r = hlo.TransposeOp(new.results[0], [0, 3, 1, 2])
        op.results[0].replace_all_uses_with(r.result)
        op.erase()

def sink_transpose_through_bias(module, ir, hlo):
    """add(transpose(d, perm), broadcast(b, dims)) -> transpose(add(d, broadcast(b, perm[dims])), perm)"""
    for op in ops_named(module, "stablehlo.add"):
        operands = list(op.operands)
        for i in (0, 1):
            t = producer(operands[i], "stablehlo.transpose")
            bc = producer(operands[1 - i], "stablehlo.broadcast_in_dim")
            if t is None or bc is None or len(list(operands[i].uses)) != 1:
                continue
            perm = list(ir.DenseI64ArrayAttr(t.attributes["permutation"]))
            dims = list(ir.DenseI64ArrayAttr(bc.attributes["broadcast_dimensions"]))
            d = t.operands[0]
            with ir.InsertionPoint(op), op.location:
                wide = hlo.BroadcastInDimOp(d.type, bc.operands[0], [perm[k] for k in dims])
                s_ = hlo.AddOp(*((d, wide.result) if i == 0 else (wide.result, d)))
                r = hlo.TransposeOp(s_.result, perm)
            op.results[0].replace_all_uses_with(r.result)
            op.erase()
            break

def sink_nchw_transposes(module, ir, hlo):
    """f(transpose(x, NHWC -> NCHW), ...) for an elementwise f whose other operands are the same transpose"""
    names = ("stablehlo.add", "stablehlo.multiply", "stablehlo.subtract", "stablehlo.divide", "stablehlo.maximum",
        "stablehlo.minimum", "stablehlo.convert", "stablehlo.negate", "stablehlo.clamp", "stablehlo.logistic",
        "stablehlo.exponential", "stablehlo.tanh", "stablehlo.rsqrt", "stablehlo.sqrt", "stablehlo.log",
        "stablehlo.abs", "stablehlo.round_nearest_even", "stablehlo.round_nearest_afz", "stablehlo.floor")
    nchw = [0, 3, 1, 2]
    perm_of = lambda t: list(ir.DenseI64ArrayAttr(t.attributes["permutation"]))
    changed = True
    while changed:
        changed = False
        for op in ops_named(module, *names):
            ts = [producer(v, "stablehlo.transpose") for v in op.operands]
            if not any(t is not None and perm_of(t) == nchw for t in ts):
                continue
            src = None
            for v, t in zip(op.operands, ts):
                if t is not None and perm_of(t) == nchw:
                    src = shape_of(ir, t.operands[0])
                elif producer(v, "stablehlo.broadcast_in_dim") is None and splat_value(ir, v) is None:
                    src = None
                    break
            if src is None:
                continue
            et = ir.RankedTensorType(op.results[0].type).element_type
            with ir.InsertionPoint(op), op.location:
                ins = []
                for v, t in zip(op.operands, ts):
                    vt = ir.RankedTensorType(v.type).element_type
                    if t is not None and perm_of(t) == nchw:
                        ins.append(t.operands[0])
                    elif producer(v, "stablehlo.broadcast_in_dim") is not None:
                        bc = v.owner
                        dims = list(ir.DenseI64ArrayAttr(bc.attributes["broadcast_dimensions"]))
                        ins.append(hlo.BroadcastInDimOp(ir.RankedTensorType.get(src, vt), bc.operands[0], 
                            [nchw[k] for k in dims]).result)
                    else:
                        ins.append(hlo.ConstantOp(ir.DenseElementsAttr.get_splat(ir.RankedTensorType.get(src, vt),
                            splat_value(ir, v))).result)
                new = ir.Operation.create(op.name, operands=ins, results=[ir.RankedTensorType.get(src, et)],
                    attributes={k: op.attributes[k] for k in op.attributes})
                r = hlo.TransposeOp(new.results[0], nchw)
            op.results[0].replace_all_uses_with(r.result)
            op.erase()
            changed = True
            break

def sink_transposes_into_reduces(module, ir, hlo):
    """reduce(transpose(x, perm), dims) -> reduce(x, perm[dims]) when the dims it keeps stay in order"""
    changed = True
    while changed:
        changed = False
        for op in ops_named(module, "stablehlo.reduce"):
            if len(op.operands) != 2:
                continue
            t = producer(op.operands[0], "stablehlo.transpose")
            if t is None:
                continue
            perm = list(ir.DenseI64ArrayAttr(t.attributes["permutation"]))
            dims = list(ir.DenseI64ArrayAttr(op.attributes["dimensions"]))
            kept = [perm[d] for d in range(len(perm)) if d not in dims]
            if kept != sorted(kept):
                continue
            op.operands[0] = t.operands[0]
            op.attributes["dimensions"] = ir.DenseI64ArrayAttr.get(sorted(perm[d] for d in dims))
            changed = True

def reshape_groups(src, dst):
    a = [i for i, d in enumerate(src) if d != 1]
    b = [j for j, d in enumerate(dst) if d != 1]
    groups, i, j = [], 0, 0
    while i < len(a) and j < len(b):
        gi, gj, pi, pj = [a[i]], [b[j]], src[a[i]], dst[b[j]]
        i, j = i + 1, j + 1
        while pi != pj:
            if pi < pj:
                if i == len(a):
                    return None
                gi.append(a[i])
                pi, i = pi * src[a[i]], i + 1
            else:
                if j == len(b):
                    return None
                gj.append(b[j])
                pj, j = pj * dst[b[j]], j + 1
        groups.append((gi, gj))
    return groups if i == len(a) and j == len(b) else None

def erase_dead(op):
    operands = [v.owner for v in op.operands]
    op.erase()
    for p in operands:
        if getattr(p, "name", None) in ("stablehlo.reshape", "stablehlo.transpose", "stablehlo.slice") and \
            not any(list(r.uses) for r in p.results): erase_dead(p.operation if hasattr(p, "operation") else p)

def drop_dead_layout_ops(module, ir, hlo):
    names = ("stablehlo.reshape", "stablehlo.transpose", "stablehlo.slice", "stablehlo.broadcast_in_dim")
    for op in reversed(ops_named(module, *names)):
        if not any(list(r.uses) for r in op.results):
            op.erase()

def sink_layout_transposes(module, ir, hlo):
    """Move transposes below the reshapes of a view chain and compose them"""
    perm_of = lambda t: list(ir.DenseI64ArrayAttr(t.attributes["permutation"]))
    for _ in range(64):
        changed = False
        for op in ops_named(module, "stablehlo.reshape", "stablehlo.transpose"):
            t = producer(op.operands[0], "stablehlo.transpose")
            if t is None:
                continue
            x, p = t.operands[0], perm_of(t)
            et = ir.RankedTensorType(x.type).element_type
            with ir.InsertionPoint(op), op.location:
                if op.name == "stablehlo.transpose":
                    q = [p[k] for k in perm_of(op)]
                    new = x if q == list(range(len(q))) else hlo.TransposeOp(x, q).result
                else:
                    T, V, X = shape_of(ir, t.results[0]), shape_of(ir, op.results[0]), shape_of(ir, x)
                    groups = reshape_groups(T, V)
                    if groups is None or [d for d in T if d != 1] == [d for d in V if d != 1]:
                        continue
                    starts = []
                    for gi, _ in groups:
                        xs = [p[k] for k in gi]
                        if xs != list(range(xs[0], xs[0] + len(xs))):
                            break
                        starts.append(xs[0])
                    else:
                        xorder = sorted(range(len(groups)), key=lambda g: starts[g])
                        shape, at = [], {}
                        for g in xorder:
                            at[g] = list(range(len(shape), len(shape) + len(groups[g][1])))
                            shape += [V[j] for j in groups[g][1]]
                        q = [d for g in range(len(groups)) for d in at[g]]
                        new = hlo.ReshapeOp(ir.RankedTensorType.get(shape, et), x).result
                        if q != list(range(len(q))):
                            new = hlo.TransposeOp(new, q).result
                        if shape_of(ir, new) != V:
                            new = hlo.ReshapeOp(op.results[0].type, new).result
                    if not starts or len(starts) != len(groups):
                        continue
            op.results[0].replace_all_uses_with(new)
            erase_dead(op)
            changed = True
        if not changed:
            return

def fold_layout_chains(module, ir, hlo):
    """A chain of reshapes / transposes that only reshapes its source in row-major order -> one reshape"""
    layout = ("stablehlo.reshape", "stablehlo.transpose")

    def source(op):
        chain = [op]
        while True:
            p = chain[-1].operands[0].owner
            if getattr(p, "name", None) not in layout or len(list(p.results[0].uses)) != 1:
                return chain
            chain.append(p.operation if hasattr(p, "operation") else p)

    for op in ops_named(module, "stablehlo.transpose"):
        chain = source(op)
        if len(chain) < 2 or not any(c.name == "stablehlo.transpose" for c in chain[1:]):
            continue
        src = chain[-1].operands[0]
        idx = np.arange(math.prod(shape_of(ir, src))).reshape(shape_of(ir, src))
        for c in reversed(chain):
            idx = idx.reshape(shape_of(ir, c.results[0])) if c.name == "stablehlo.reshape" else \
                idx.transpose(list(ir.DenseI64ArrayAttr(c.attributes["permutation"])))
        if not (idx.reshape(-1) == np.arange(idx.size)).all():
            continue
        with ir.InsertionPoint(op), op.location:
            r = hlo.ReshapeOp(op.results[0].type, src)
        op.results[0].replace_all_uses_with(r.result)
        op.erase()

REWRITES = [split_variadic_reduces, fold_operand_layouts_into_dots, unmerge_batch_dots, unflatten_dots, sink_unit_reshapes,
    fold_reshape_pairs, sink_reshapes_through_bias, two_pass_variance, unflatten_slices, hoist_dot_operand_scale,
    clamp_to_min_max, erf_as_tanh, conv_patchify_to_dot, conv_to_nhwc, input_conv_patches, pool_to_nhwc, drop_dead_layout_ops,
    sink_transpose_through_bias, sink_nchw_transposes, sink_transposes_into_reduces, sink_layout_transposes,
    fold_layout_chains, sink_reshapes_through_bias, fold_reshape_pairs]

# model quantized in PyTorch (the quantize / dequantize form)

class QuantizationError(ValueError):
    """A matmul operand the image's MXU cannot take."""

def _code_operand(ir, v, contracting):
    def codes_of(q):
        i8 = q.owner.operands[0]
        if not is_integer(ir, i8.type):
            return None
        src = i8
        while _name(src) in ("stablehlo.reshape", "stablehlo.transpose", "stablehlo.broadcast_in_dim", "stablehlo.slice",
            "stablehlo.pad"):
            src = src.owner.operands[0]
        if _name(src) == "stablehlo.convert":
            c = src.owner.operands[0]
            bounds, x = {}, c
            while _name(x) in ("stablehlo.maximum", "stablehlo.minimum") and _name(x) not in bounds:
                a, b = x.owner.operands
                k = splat_value(ir, b) if splat_value(ir, b) is not None else splat_value(ir, a)
                bounds[_name(x)] = k
                x = a if splat_value(ir, b) is not None else b
            lo, hi = bounds.get("stablehlo.maximum"), bounds.get("stablehlo.minimum")
            if lo is None or hi is None:
                return None
            return c if src is i8 else q, (float(ir.FloatAttr(lo).value), float(ir.FloatAttr(hi).value))
        if isinstance(src.owner, ir.Block):
            return q, None
        return None
    if _name(v) == "stablehlo.convert":
        f = codes_of(v)
        return None if f is None else (f[0], f[1], None, [])
    m = producer(v, "stablehlo.multiply")
    if m is None:
        return None
    for q, b in ((m.operands[0], m.operands[1]), (m.operands[1], m.operands[0])):
        bo = producer(b, "stablehlo.broadcast_in_dim")
        if _name(q) != "stablehlo.convert":
            continue
        if bo is None:
            if splat_value(ir, b) is None:
                continue
            f = codes_of(q)
            if f is not None:
                return f[0], f[1], float(ir.FloatAttr(splat_value(ir, b)).value), None
            continue
        dims = list(ir.DenseI64ArrayAttr(bo.attributes["broadcast_dimensions"]))
        src = shape_of(ir, bo.operands[0])
        if any(d in contracting and src[k] != 1 for k, d in enumerate(dims)):
            continue
        f = codes_of(q)
        if f is not None:
            return f[0], f[1], bo.operands[0], dims
    return None

def _dce(module, ir):
    """Erase main's stablehlo ops nothing reads, from the block's end"""
    for op in reversed(list(_main(module).regions[0].blocks[0].operations)):
        o = op.operation
        if o.name.startswith("stablehlo.") and o.results and all(not list(r.uses) for r in o.results): o.erase()

def _num(ir, a):
    try:
        return ir.FloatAttr(a).value
    except Exception:
        try:
            return float(ir.IntegerAttr(a).value)
        except Exception:
            return None

def _splat_const(ir, v):
    while True:
        sv = splat_value(ir, v)
        if sv is not None:
            return _num(ir, sv)
        if _name(v) in ("stablehlo.broadcast_in_dim", "stablehlo.reshape", "stablehlo.convert"):
            v = v.owner.operands[0]
            continue
        return None

_LAYOUT = ("stablehlo.reshape", "stablehlo.transpose", "stablehlo.slice", "stablehlo.broadcast_in_dim")

def _fq_side(ir, v):
    """A dot operand in the float fake-quant form (round(x) clamped to integer bounds, times a scale)"""
    if _name(v) in _LAYOUT:
        return None
    m = producer(v, "stablehlo.multiply")
    pairs = ((m.operands[0], m.operands[1]), (m.operands[1], m.operands[0])) if m is not None else ()
    if m is None or not any(_name(q) in ("stablehlo.minimum", "stablehlo.maximum") for q, _ in pairs):
        pairs = ((v, None),)
    for q, sb in pairs:
        bounds, r = {}, q
        while _name(r) in ("stablehlo.maximum", "stablehlo.minimum"):
            k = "max" if _name(r) == "stablehlo.maximum" else "min"
            if k in bounds:
                break
            o0, o1 = r.owner.operands
            c = _splat_const(ir, o1)
            if c is None:
                break
            bounds[k], r = c, o0
        lo, hi = bounds.get("max"), bounds.get("min")
        if lo is None or hi is None or lo != int(lo) or hi != int(hi) or _name(r) != "stablehlo.round_nearest_even":
            continue
        if sb is not None and _splat_const(ir, sb) is None and _name(sb) != "stablehlo.broadcast_in_dim":
            continue
        return dict(C=q, pre=r.owner.operands[0], lo=int(lo), hi=int(hi), sb=sb)
    return None

def float_qdq_to_codes(module, ir, hlo, a_codes, w_codes):
    _dce(module, ir)
    for op in list(ops_named(module, "stablehlo.dot_general")):
        lb, rb, lc, rc = dot_numbers(hlo, op)
        sides = [_fq_side(ir, x) for x in op.operands]
        if all(f is None for f in sides):
            continue
        out = op.results[0]
        new = list(op.operands)
        with ir.InsertionPoint(op), op.location:
            for sd, (f, need) in enumerate(zip(sides, (a_codes, w_codes))):
                if f is None:
                    continue
                lo, hi = f["lo"], f["hi"]
                if lo < need[0] or hi > need[1]:
                    raise QuantizationError(f"matmul: codes [{lo}, {hi}] outside [{need[0]}, {need[1]}]")
                splat = lambda value, like: hlo.ConstantOp(ir.DenseElementsAttr.get_splat(
                    like.type, ir.FloatAttr.get(ir.RankedTensorType(like.type).element_type, float(value)))).result
                x = hlo.RoundNearestEvenOp(f["pre"]).result
                x = hlo.MinOp(hlo.MaxOp(x, splat(lo, x)).result, splat(hi, x)).result
                xs = shape_of(ir, x)
                i8 = hlo.ConvertOp(ir.RankedTensorType.get(xs, ir.IntegerType.get_signless(8)), x).result
                xf = hlo.ConvertOp(ir.RankedTensorType.get(xs, ir.RankedTensorType(new[sd].type).element_type), i8).result
                new[sd] = hlo.MulOp(xf, f["sb"]).result
            y = new_dot(ir, hlo, op, new[0], new[1], shape_of(ir, out), lb, rb, lc, rc).result
        out.replace_all_uses_with(y)
        op.erase()
        _dce(module, ir)

def dots_as_dot_general(module, ir, hlo):
    """stablehlo.dot ([M, K] x [K, N], or vectors) -> dot_general"""
    for op in list(ops_named(module, "stablehlo.dot")):
        lhs, rhs = op.operands
        lr = len(shape_of(ir, lhs))
        with ir.InsertionPoint(op), op.location:
            y = new_dot(ir, hlo, op, lhs, rhs, shape_of(ir, op.result), [], [], [lr - 1], [0]).result
        op.result.replace_all_uses_with(y)
        op.erase()

def has_qdq(module, ir, hlo):
    dots_as_dot_general(module, ir, hlo)
    for op in ops_named(module, "stablehlo.dot_general"):
        lb, rb, lc, rc = dot_numbers(hlo, op)
        if _code_operand(ir, op.operands[0], lc) is not None or _code_operand(ir, op.operands[1], rc) is not None:
            return True
    return False

def _np_dtype(et):
    s = str(et)
    return {"f32": np.float32, "f64": np.float64, "f16": np.float16, "bf16": ml_dtypes.bfloat16, "i1": np.bool_,
        "i8": np.int8, "i16": np.int16, "i32": np.int32, "i64": np.int64, "ui8": np.uint8, "ui32": np.uint32}.get(s)

def fold_scalar_constants(module, ir, hlo):
    for op in list(_main(module).regions[0].blocks[0].operations):
        if op.operation.name not in ("stablehlo.convert", "stablehlo.broadcast_in_dim", "stablehlo.reshape"):
            continue
        res, x = op.results[0], op.operands[0]
        rt = ir.RankedTensorType(res.type)
        dt, xd, sv = _np_dtype(rt.element_type), _np_dtype(ir.RankedTensorType(x.type).element_type), splat_value(ir, x)
        if dt is None or xd is None or sv is None or _num(ir, sv) is None:
            continue
        v = np.asarray(_num(ir, sv)).astype(xd)
        wide = np.bool_ if xd is np.bool_ else np.int64 if np.issubdtype(xd, np.integer) else np.float64
        y = v.astype(wide).astype(dt)
        with ir.InsertionPoint(op), op.location:
            attr = ir.IntegerAttr.get(rt.element_type, int(y)) if np.issubdtype(y.dtype, np.integer) or dt is np.bool_ \
                else ir.FloatAttr.get(rt.element_type, float(y))
            c = hlo.ConstantOp(ir.DenseElementsAttr.get_splat(rt, attr)).result
        res.replace_all_uses_with(c)
        op.erase()

def specialize_scalars(module, ir, hlo, values):
    entry = _main(module).regions[0].blocks[0]
    with ir.InsertionPoint.at_block_begin(entry), ir.Location.unknown():
        for i, v in values.items():
            arg = entry.arguments[i]
            attr = ir.DenseElementsAttr.get(np.asarray(v).reshape(1), type=arg.type)
            arg.replace_all_uses_with(hlo.ConstantOp(attr).result)
    fold_scalar_constants(module, ir, hlo)

def _conv_codes(ir, hlo, v, keep_dim):
    et = ir.RankedTensorType(v.type).element_type
    f = _fq_side(ir, v)
    if f is not None:
        sb, src, dim = f["sb"], None, None
        if sb is not None:
            bo = producer(sb, "stablehlo.broadcast_in_dim")
            if bo is None:
                return None
            src = bo.operands[0]
            dims = list(ir.DenseI64ArrayAttr(bo.attributes["broadcast_dimensions"]))
            big = [dims[k] for k, e in enumerate(shape_of(ir, src)) if e != 1]
            if any(d != keep_dim for d in big):
                return None
            dim = keep_dim if big else None
        x = hlo.ConvertOp(ir.RankedTensorType.get(shape_of(ir, f["C"]), ir.IntegerType.get_signless(8)), f["C"]).result
        codes = hlo.ConvertOp(ir.RankedTensorType.get(shape_of(ir, x), et), x).result
        return codes, src, dim, (f["lo"], f["hi"]), None
    perm, x = list(range(len(shape_of(ir, v)))), v
    while _name(x) == "stablehlo.transpose":
        p = list(ir.DenseI64ArrayAttr(x.owner.attributes["permutation"]))
        perm = [p[k] for k in perm]
        x = x.owner.operands[0]
    m = producer(x, "stablehlo.multiply")
    q, sb = (x, None) if m is None else (None, None)
    if m is not None:
        for a, b in ((m.operands[0], m.operands[1]), (m.operands[1], m.operands[0])):
            if _name(a) == "stablehlo.convert" and producer(b, "stablehlo.broadcast_in_dim") is not None:
                q, sb = a, b
                break
    if q is None or _name(q) != "stablehlo.convert" or not is_integer(ir, q.owner.operands[0].type):
        return None
    arg = q.owner.operands[0]
    number = ir.BlockArgument(arg).arg_number if isinstance(arg.owner, ir.Block) else None
    src, dim = None, None
    if sb is not None:
        bo = sb.owner
        src = bo.operands[0]
        dims = list(ir.DenseI64ArrayAttr(bo.attributes["broadcast_dimensions"]))
        big = [dims[k] for k, e in enumerate(shape_of(ir, src)) if e != 1]
        moved = [perm.index(d) for d in big]
        if any(d != keep_dim for d in moved):
            return None
        dim = keep_dim if moved else None
    codes = q
    if perm != list(range(len(perm))):
        codes = hlo.TransposeOp(q, perm).result
    return codes, src, dim, None, number

def qdq_convs(module, ir, hlo, a_codes, w_codes):
    """The integer convolutions of a model quantized in PyTorch"""
    weights = {}
    for op in list(ops_named(module, "stablehlo.convolution")):
        dn = hlo.ConvDimensionNumbers(op.attributes["dimension_numbers"])
        lhs, rhs = op.operands
        with ir.InsertionPoint(op), op.location:
            a = _conv_codes(ir, hlo, lhs, dn.input_batch_dimension) if a_codes is not None else None
            w = _conv_codes(ir, hlo, rhs, dn.kernel_output_feature_dimension) if w_codes is not None else None
        if a is None and w is None:
            continue
        for side, f, need in (("input", a, a_codes), ("weights", w, w_codes)):
            if need is None:
                continue
            if f is None:
                raise QuantizationError(f"convolution {side}: not integer codes")
            rng = f[3]
            if rng is not None and (rng[0] < need[0] or rng[1] > need[1]):
                raise QuantizationError(f"convolution {side}: codes [{rng[0]}, {rng[1]}] outside [{need[0]}, {need[1]}]")
            if f[4] is not None and rng is None:
                weights[f[4]] = need
        out = op.results[0]
        oet = ir.RankedTensorType(out.type).element_type
        with ir.InsertionPoint(op), op.location:
            new = ir.Operation.create("stablehlo.convolution", operands=[a[0] if a else lhs, w[0] if w else rhs],
                                      results=[out.type], attributes={k: op.attributes[k] for k in op.attributes})
            y = new.results[0]
            for f, odim in ((a, dn.output_batch_dimension), (w, dn.output_feature_dimension)):
                if f is None or f[1] is None:
                    continue
                s = f[1]
                n = math.prod(shape_of(ir, s))
                s1 = hlo.ReshapeOp(ir.RankedTensorType.get([n], ir.RankedTensorType(s.type).element_type), s).result
                if ir.RankedTensorType(s1.type).element_type != oet:
                    s1 = hlo.ConvertOp(ir.RankedTensorType.get([n], oet), s1).result
                if n > 1:
                    bs = hlo.BroadcastInDimOp(out.type, s1, [odim]).result
                else:
                    bs = hlo.BroadcastInDimOp(out.type, hlo.ReshapeOp(ir.RankedTensorType.get([], oet), s1).result, []).result
                y = hlo.MulOp(y, bs).result
        out.replace_all_uses_with(y)
        op.erase()
    return weights

def qdq_dots(module, ir, hlo, a_codes, w_codes, w_optional=False):
    """The integer matmuls of a model quantized in PyTorch"""
    dots_as_dot_general(module, ir, hlo)
    float_qdq_to_codes(module, ir, hlo, a_codes, w_codes)
    weights = {}
    for op in list(ops_named(module, "stablehlo.dot_general")):
        lb, rb, lc, rc = dot_numbers(hlo, op)
        lhs, rhs = op.operands
        found = [_code_operand(ir, lhs, lc), _code_operand(ir, rhs, rc)]
        for side, (f, need) in enumerate(zip(found, (a_codes, w_codes))):
            if need is None or f is None and side == 1 and w_optional:
                continue
            codes, rng = f[0], f[1]
            if rng is not None and (rng[0] < need[0] or rng[1] > need[1]):
                raise QuantizationError(f"matmul: codes [{rng[0]:g}, {rng[1]:g}] outside [{need[0]}, {need[1]}]")
            if rng is None:
                src = codes.owner.operands[0]
                while _name(src) in ("stablehlo.reshape", "stablehlo.transpose", "stablehlo.broadcast_in_dim", "stablehlo.slice",
                    "stablehlo.pad"):
                    src = src.owner.operands[0]
                weights[ir.BlockArgument(src).arg_number] = need
        if all(f is None for f in found):
            continue
        out = op.results[0]
        nb, lshape, rshape = len(lb), shape_of(ir, lhs), shape_of(ir, rhs)
        lfree = [d for d in range(len(lshape)) if d not in lb + lc]
        rfree = [d for d in range(len(rshape)) if d not in rb + rc]
        to_out = [{**{d: k for k, d in enumerate(lb)}, **{d: nb + j for j, d in enumerate(lfree)}},
            {**{d: k for k, d in enumerate(rb)}, **{d: nb + len(lfree) + j for j, d in enumerate(rfree)}}]
        with ir.InsertionPoint(op), op.location:
            new = [f[0] if f is not None else x for f, x in zip(found, (lhs, rhs))]
            y = new_dot(ir, hlo, op, new[0], new[1], shape_of(ir, out), lb, rb, lc, rc).result
            for side, f in enumerate(found):
                if f is not None and isinstance(f[2], float):
                    oet = ir.RankedTensorType(out.type).element_type
                    y = hlo.MulOp(y, hlo.ConstantOp(ir.DenseElementsAttr.get_splat(
                        out.type, ir.FloatAttr.get(oet, f[2]))).result).result
                elif f is not None and f[2] is not None:
                    scale, kept = f[2], [(k_, d) for k_, d in enumerate(f[3]) if d in to_out[side]]
                    if len(kept) < len(f[3]):       # (its size-1 dims along the contraction dropped)
                        shape = [shape_of(ir, scale)[k_] for k_, _ in kept]
                        scale = hlo.ReshapeOp(ir.RankedTensorType.get(shape, ir.RankedTensorType(scale.type).element_type),
                                              scale).result
                    y = hlo.MulOp(y, hlo.BroadcastInDimOp(out.type, scale, [to_out[side][d] for _, d in kept]).result).result
        out.replace_all_uses_with(y)
        op.erase()
    weights.update(qdq_convs(module, ir, hlo, a_codes, w_codes))
    _dce(module, ir)
    return weights

# Shared helpers of the codes passes

DOTS = ("stablehlo.dot_general", "stablehlo.dot")

def _main(module):
    return [op for op in ops_named(module, "func.func") if str(op.attributes["sym_name"]) == '"main"'][0]

def _weight_arg(ir, v):
    """Number of the main parameter v is a layout view of, else None."""
    while not isinstance(v.owner, ir.Block):
        o = v.owner
        if getattr(o, "name", None) not in ("stablehlo.reshape", "stablehlo.transpose", "stablehlo.convert"):
            return None
        v = o.operands[0]
    a = ir.BlockArgument(v)
    fn = a.owner.owner.operation
    return a.arg_number if fn.name == "func.func" and str(fn.attributes["sym_name"]) == '"main"' else None

def _name(v):
    o = v.owner
    return o.operation.name if hasattr(o, "operation") else None
