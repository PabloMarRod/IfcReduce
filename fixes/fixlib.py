"""Shared mechanics for the IfcReduce fixes (one fix per file in this folder).

Only mechanics live here: content hashing, re-pointing references, removing
entities that nothing refers to any more, and the fix-file command line.
Each fix decides what to change on its own.
"""
import hashlib, math, sys, time
import ifcopenshell
import ifcopenshell.util.element as ue

STRIP = {"id", "GlobalId", "OwnerHistory"}


def content_hash(entity, memo, strip=STRIP):
    """Merkle hash of an entity graph by content (no STEP ids, full depth).
    GlobalId and OwnerHistory are ignored by default."""
    eid = entity.id()
    key = (eid, frozenset(strip))
    if eid and key in memo:
        return memo[key]
    info = entity.get_info(include_identifier=False, recursive=False)
    parts = [info.pop("type", entity.is_a())]
    for k in sorted(info):
        if k in strip:
            continue
        parts.append(f"{k}={_val(info[k], memo, strip)}")
    h = hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()
    if eid:
        memo[key] = h
    return h


def _val(v, memo, strip):
    if isinstance(v, ifcopenshell.entity_instance):
        return content_hash(v, memo, strip) if v.id() else f"{v.is_a()}({v.wrappedValue!r})"
    if isinstance(v, (list, tuple)):
        return "[" + ",".join(_val(x, memo, strip) for x in v) + "]"
    if isinstance(v, float):
        return repr(round(v, 9))
    return repr(v)


_STYLE_INDEX = {}


def style_signature(f, root, memo):
    """Styles assigned (through IfcStyledItem) to any geometric item reachable from
    `root`, by content. Styled items point at the items they style, so they are not
    part of an item's own content and must be compared separately: two
    representations with identical shapes but different item styles look different."""
    key = id(f)
    if key not in _STYLE_INDEX:
        idx = {}
        for si in f.by_type("IfcStyledItem"):
            if si.Item is not None:
                idx.setdefault(si.Item.id(), []).append(content_hash(si, memo, strip=STRIP | {"Item"}))
        _STYLE_INDEX.clear()
        _STYLE_INDEX[key] = idx
    idx = _STYLE_INDEX[key]
    if not idx:
        return ()
    sig = []
    for e in f.traverse(root):
        if e.id() in idx:
            sig.append((e.is_a(), tuple(sorted(idx[e.id()]))))
    return tuple(sorted(sig))


def reset_style_index():
    _STYLE_INDEX.clear()


def repoint(f, old, new):
    """Make every entity that refers to `old` refer to `new` instead."""
    for inv in list(f.get_inverse(old)):
        ue.replace_attribute(inv, old, new)


def remove_if_unused(f, entity):
    """Remove `entity` and its subgraph where nothing else refers to it."""
    try:
        if entity is not None and entity.id() and not f.get_inverse(entity):
            ue.remove_deep2(f, entity)
    except RuntimeError:
        pass  # already gone


def remove_relation_member(f, rel, attr, obj):
    """Take `obj` out of rel.<attr>; delete the relationship if it becomes empty."""
    members = [o for o in (getattr(rel, attr) or ()) if o != obj]
    if members:
        setattr(rel, attr, members)
    else:
        target = [getattr(rel, a, None) for a in ("RelatingPropertyDefinition", "RelatingClassification",
                                                   "RelatingMaterial", "RelatingGroup")]
        f.remove(rel)
        for t in target:
            if t is not None:
                remove_if_unused(f, t)


def is_ifc4_or_later(f):
    return not (f.schema or "").upper().startswith("IFC2X3")


def unit_mm(f):
    try:
        import ifcopenshell.util.unit as uu
        return float(uu.calculate_unit_scale(f)) * 1000.0
    except Exception:
        return 1.0


def unit_dir(ratios):
    n = math.sqrt(sum(float(v) ** 2 for v in ratios)) or 1.0
    return tuple(round(float(v) / n, 4) + 0.0 for v in ratios)


def cli(apply_fn, code):
    """Command line shared by every fix file: python fix_x.py in.ifc out.ifc"""
    if len(sys.argv) != 3:
        sys.exit(f"usage: python {sys.argv[0]} input.ifc output.ifc")
    src, dst = sys.argv[1:3]
    t = time.time()
    f = ifcopenshell.open(src)
    stats = apply_fn(f)
    f.write(dst)
    print(f"{code}: {stats} ({time.time() - t:.1f} s) -> {dst}")


def remove_representation(f, rep):
    """Remove an IfcShapeRepresentation that nothing else uses, with the styles
    and layer assignments that point only at it or its items."""
    if rep is None or not rep.id():
        return
    items = set(rep.Items or ())
    for it in list(items):
        for inv in list(f.get_inverse(it)):
            if inv.is_a("IfcStyledItem"):
                f.remove(inv)
    for target in [rep] + list(items):
        for inv in list(f.get_inverse(target)):
            if inv.is_a("IfcPresentationLayerAssignment"):
                left = [a for a in inv.AssignedItems if a != target]
                if left:
                    inv.AssignedItems = left
                else:
                    f.remove(inv)
    remove_if_unused(f, rep)


def rels_of(f, obj, cls, attr):
    """Relationships of class `cls` that list `obj` in attribute `attr`."""
    return [r for r in f.get_inverse(obj) if r.is_a(cls) and obj in (getattr(r, attr) or ())]


def classification_system(ref):
    """Name of the IfcClassification a reference belongs to (or '' if none)."""
    seen, src = set(), getattr(ref, "ReferencedSource", None)
    while src is not None and src.id() not in seen:
        seen.add(src.id())
        if src.is_a("IfcClassification"):
            return src.Name or ""
        src = getattr(src, "ReferencedSource", None)
    return ""


def drop_repeats(f, rel_cls, relating_attr, related_attr, key_fn=None):
    """For each (relating key, related object) listed by more than one
    relationship of `rel_cls`, keep the first listing and remove the others.
    Returns the number of listings removed."""
    seen, removed = set(), 0
    for rel in sorted(f.by_type(rel_cls), key=lambda r: r.id()):
        relating = getattr(rel, relating_attr)
        k = key_fn(relating) if key_fn else (relating.id() if relating is not None else None)
        for obj in list(getattr(rel, related_attr) or ()):
            pair = (k, obj.id())
            if pair in seen:
                remove_relation_member(f, rel, related_attr, obj)
                removed += 1
            else:
                seen.add(pair)
    return removed
