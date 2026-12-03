"""Fix 8.1 DUP_GEOMETRY (AUTO): elements of the same class with identical
representations, identical styles and identical materials share one geometry: the first
element's representations become IfcRepresentationMaps and every element in
the group refers to them through an IfcMappedItem. Groups where the mapping
would cost more bytes than it saves are left as they are."""
from collections import defaultdict
import fixlib
import ifcopenshell.util.element as ue

CODE, CHECK = "DUP_GEOMETRY", "8.1"
WRAPPER_BYTES = 300          # approx. size of the mapped-item wrapper per representation


def _style_key(f, rep, memo):
    return fixlib.style_signature(f, rep, memo)        # styles on any item inside the representation


def _material_key(p, memo):
    """Products share geometry only if their materials are identical: viewers
    derive the colour of a shared representation from the material of the
    product that uses it, so sharing across materials can change how it looks."""
    m = ue.get_material(p, should_skip_usage=True)
    return fixlib.content_hash(m, memo, strip={"id"}) if m is not None else None


_LOOK_SETTINGS = None


def _look(p):
    """Face count and colours of an element as IfcOpenShell builds it; None if it cannot."""
    global _LOOK_SETTINGS
    try:
        import ifcopenshell.geom
        if _LOOK_SETTINGS is None:
            _LOOK_SETTINGS = ifcopenshell.geom.settings()
        g = ifcopenshell.geom.create_shape(_LOOK_SETTINGS, p).geometry
        return len(g.faces), tuple(sorted(str(tuple(round(c, 3) for c in m.diffuse.components)) if hasattr(m, "diffuse")
                                          else str(m) for m in g.materials))
    except Exception:
        return None


def _exclusive_bytes(f, pds):
    total, seen = 0, set()
    stack = list(pds.Representations or ())
    while stack:
        e = stack.pop()
        if e.id() in seen:
            continue
        seen.add(e.id())
        total += len(str(e))
        for v in e:
            vals = v if isinstance(v, (list, tuple)) else [v]
            for x in vals:
                if hasattr(x, "id") and x.id() and len(f.get_inverse(x)) <= 1:
                    stack.append(x)
    return total


def _map_for(f, rep, origin):
    """The IfcRepresentationMap of `rep`: reuse an existing one (a representation
    can be mapped by one map only, RepresentationMap SET [0:1]), else create it."""
    for inv in f.get_inverse(rep):
        if inv.is_a("IfcRepresentationMap"):
            return inv
    return f.createIfcRepresentationMap(f.createIfcAxis2Placement3D(origin, None, None), rep)


def apply(f, force=False):
    """force=True maps every group, even where it does not save bytes (used by the bench)."""
    fixlib.reset_style_index()
    memo, groups = {}, defaultdict(list)
    for p in f.by_type("IfcProduct"):
        pds = getattr(p, "Representation", None)
        if pds is None or not pds.Representations:
            continue
        if any(r.RepresentationType == "MappedRepresentation" for r in pds.Representations):
            continue                                       # already reused
        if len(f.get_inverse(pds)) != 1 or getattr(pds, "HasShapeAspects", None):
            continue                                       # shared or with shape aspects: leave
        if any(sum(1 for x in f.get_inverse(it) if x.is_a("IfcShapeRepresentation")) > 1
               for r in pds.Representations for it in r.Items):
            continue                                       # items already shared with other representations: leave
        key = (p.is_a(), tuple(fixlib.content_hash(r, memo) for r in pds.Representations),
               tuple(_style_key(f, r, memo) for r in pds.Representations), _material_key(p, memo))
        groups[key].append(p)
    origin = operator = None
    made, skipped, appearance = 0, 0, 0
    for products in groups.values():
        if len(products) < 2:
            continue
        keep = products[0]
        reps = list(keep.Representation.Representations)
        saving = sum(_exclusive_bytes(f, p.Representation) for p in products[1:])
        cost = WRAPPER_BYTES * len(reps) * len(products)
        if saving <= cost and not force:
            skipped += 1
            continue
        if operator is None:                               # created only when something is mapped
            origin = f.createIfcCartesianPoint((0.0, 0.0, 0.0))
            operator = f.createIfcCartesianTransformationOperator3D(None, None, origin, None, None)
        existing = {r.id() for r in reps if any(i.is_a("IfcRepresentationMap") for i in f.get_inverse(r))}
        maps = [_map_for(f, r, origin) for r in reps]

        def mapped():
            return [f.createIfcShapeRepresentation(r.ContextOfItems, r.RepresentationIdentifier, "MappedRepresentation",
                                                   [f.createIfcMappedItem(m, operator)]) for r, m in zip(reps, maps)]
        # Appearance guard: map the first two elements and compare how they are
        # built before and after. Some exports (for example breps with item
        # styles) are drawn differently once their geometry is shared; such
        # groups are left as they are.
        probe = products[:2]
        looks = [_look(p) for p in probe]
        olds = [list(p.Representation.Representations) for p in probe]
        for p in probe:
            p.Representation.Representations = mapped()
        if any(l is None for l in looks) or [_look(p) for p in probe] != looks:
            for p, old in zip(probe, olds):
                new = list(p.Representation.Representations)
                p.Representation.Representations = old
                for r in new:
                    for it in list(r.Items):
                        f.remove(it)
                    f.remove(r)
            for r, m in zip(reps, maps):
                if r.id() not in existing and not any(i.is_a("IfcMappedItem") for i in f.get_inverse(m)):
                    origin_pl = m.MappingOrigin
                    f.remove(m)
                    if not f.get_inverse(origin_pl):
                        f.remove(origin_pl)
            appearance += 1
            continue
        for r in olds[1]:
            fixlib.remove_representation(f, r)
        for p in products[2:]:
            old = list(p.Representation.Representations)
            p.Representation.Representations = mapped()
            for r in old:
                fixlib.remove_representation(f, r)
        made += 1
    return {"groups_mapped": made, "groups_left_unchanged": skipped, "groups_left_for_appearance": appearance}


if __name__ == "__main__":
    fixlib.cli(apply, CODE)
