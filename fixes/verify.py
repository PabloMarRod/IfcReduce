"""Equivalence checks for IfcReduce fixes: the reduced model must carry the same
information and show the same geometry as the original.

information_digest(f): per product (by GlobalId) class, attributes, property
sets including those inherited from the type, type, material, classification
references, container, aggregate, nesting parent, groups and world placement.
geometry_digest(f): per product, the tessellated shape in world coordinates
(vertices to 0.1 mm) and its surface styles.
"""
import hashlib, json
import ifcopenshell, ifcopenshell.geom
import ifcopenshell.util.element as ue
import ifcopenshell.util.placement as up
import fixlib


def _key(k):
    return "" if k is None else str(k)        # IfcRoot.Name is optional: property sets may have no name


def _clean(o):
    if isinstance(o, dict):
        return {_key(k): _clean(v) for k, v in sorted(o.items(), key=lambda kv: _key(kv[0])) if k != "id"}
    if isinstance(o, (list, tuple)):
        return [_clean(x) for x in o]
    if isinstance(o, float):
        return round(o, 9)
    return o


def _mat(m, memo):
    return fixlib.content_hash(m, memo, strip={"id"}) if m is not None else None


def _unnamed(defs, memo):
    """Property set definitions without a name, by content. get_psets keys sets by
    name, so several unnamed sets (such as predefined door and window properties)
    would collapse into one entry; they are compared here as a multiset instead."""
    return sorted(fixlib.content_hash(d, memo) for d in defs if d is not None and getattr(d, "Name", "") is None)


def _type_digest(t, memo):
    """Type by content: attributes, property sets, and the SET of its
    representation maps (a repeated identical map is the duplication 8.3 removes)."""
    attrs = {k: v for k, v in t.get_info(include_identifier=False, recursive=False).items()
             if k not in ("GlobalId", "OwnerHistory", "HasPropertySets", "RepresentationMaps", "type")
             and not hasattr(v, "is_a")}
    maps = sorted({fixlib.content_hash(m, memo) for m in (getattr(t, "RepresentationMaps", None) or ())})
    return [t.is_a(), json.dumps(attrs, sort_keys=True, default=str), _clean(ue.get_psets(t)), maps,
            _unnamed(getattr(t, "HasPropertySets", None) or (), memo)]


def information_digest(f):
    memo, mm, out = {}, fixlib.unit_mm(f), {}
    for p in f.by_type("IfcProduct"):
        d = {"class": p.is_a()}
        for a in ("Name", "Description", "ObjectType", "Tag", "PredefinedType", "LongName", "Elevation"):
            if hasattr(p, a):
                d[a] = getattr(p, a)
        d["psets"] = _clean(ue.get_psets(p))
        occ_defs = []
        for r in getattr(p, "IsDefinedBy", None) or ():
            if r.is_a("IfcRelDefinesByProperties"):
                rpd = r.RelatingPropertyDefinition
                occ_defs.extend(rpd if isinstance(rpd, (list, tuple)) else [rpd])
        d["unnamed_psets"] = _unnamed(occ_defs, memo)
        t = ue.get_type(p)
        d["type"] = _type_digest(t, memo) if t is not None else None
        d["material"] = _mat(ue.get_material(p, should_skip_usage=True), memo)
        refs = []
        for r in p.HasAssociations or ():
            if r.is_a("IfcRelAssociatesClassification") and r.RelatingClassification is not None:
                ref = r.RelatingClassification
                refs.append((fixlib.classification_system(ref),
                             getattr(ref, "Identification", None) or getattr(ref, "ItemReference", None)))
        d["classification"] = sorted(set(map(str, refs)))
        for k, fn in (("container", ue.get_container), ("aggregate", ue.get_aggregate), ("nest", ue.get_nest)):
            x = fn(p)
            d[k] = x.GlobalId if x is not None and hasattr(x, "GlobalId") else None
        d["groups"] = sorted({r.RelatingGroup.GlobalId for r in (p.HasAssignments or ())
                              if r.is_a("IfcRelAssignsToGroup") and r.RelatingGroup is not None})
        lp = getattr(p, "ObjectPlacement", None)
        if lp is not None:
            m = up.get_local_placement(lp)
            d["placement"] = [round(float(m[i][j]) * (mm if (j == 3 and i < 3) else 1.0), 1 if j == 3 else 4) + 0.0
                              for i in range(3) for j in range(4)]
        out[p.GlobalId] = hashlib.sha1(json.dumps(d, sort_keys=True, default=str).encode()).hexdigest()
    return out


def geometry_digest(f):
    s = ifcopenshell.geom.settings()
    s.set("use-world-coords", True)
    mm, out = fixlib.unit_mm(f), {}
    it = ifcopenshell.geom.iterator(s, f)
    if it.initialize():
        while True:
            sh = it.get()
            g = sh.geometry
            v = g.verts
            pts = sorted({(round(v[i] * 1000.0, 1), round(v[i + 1] * 1000.0, 1), round(v[i + 2] * 1000.0, 1))
                          for i in range(0, len(v), 3)})
            styles = sorted(str(tuple(round(c, 3) for c in m.diffuse.components)) if hasattr(m, "diffuse") else str(m)
                            for m in g.materials)
            key = json.dumps([pts, len(g.faces) // 3, styles])
            out[sh.guid] = hashlib.sha1(key.encode()).hexdigest()
            if not it.next():
                break
    return out


def compare(before, after):
    """Return (missing, added, changed) GlobalIds."""
    b, a = set(before), set(after)
    return sorted(b - a), sorted(a - b), sorted(g for g in b & a if before[g] != after[g])


def shared_material_conflicts(f):
    """Representation maps used by products or types with different materials.
    Viewers can render shared geometry with the material of one of its users, so
    the fixes must not create such sharing; the count must not grow."""
    memo, n = {}, 0
    def mat(x):
        m = ue.get_material(x, should_skip_usage=True)
        return fixlib.content_hash(m, memo, strip={"id"}) if m is not None else None
    for rm in f.by_type("IfcRepresentationMap"):
        keys = set()
        for inv in f.get_inverse(rm):
            if inv.is_a("IfcTypeProduct"):
                keys.add(mat(inv))
            elif inv.is_a("IfcMappedItem"):
                for rep in f.get_inverse(inv):
                    for pds in f.get_inverse(rep):
                        for prod in f.get_inverse(pds):
                            if prod.is_a("IfcProduct"):
                                keys.add(mat(prod))
        n += len(keys) > 1
    return n


def _shape(f, guid, settings):
    try:
        import numpy as np
        sh = ifcopenshell.geom.create_shape(settings, f.by_guid(guid))
        g = sh.geometry
        verts = np.array(g.verts, dtype=float).reshape(-1, 3) * 1000.0          # mm
        styles = sorted(str(tuple(round(c, 3) for c in m.diffuse.components)) if hasattr(m, "diffuse") else str(m)
                        for m in g.materials)
        return verts, len(g.faces) // 3, styles
    except Exception:
        return None


def _within(a, b, tol):
    """Every vertex of a lies within tol (mm) of a vertex of b (grid lookup, no scipy)."""
    import math
    cells = {}
    for i, v in enumerate(b):
        cells.setdefault(tuple(math.floor(c / tol) for c in v), []).append(i)
    for v in a:
        k = tuple(math.floor(c / tol) for c in v)
        ok = False
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for dz in (-1, 0, 1):
                    for j in cells.get((k[0] + dx, k[1] + dy, k[2] + dz), ()):
                        w = b[j]
                        if (v[0] - w[0]) ** 2 + (v[1] - w[1]) ** 2 + (v[2] - w[2]) ** 2 <= tol * tol:
                            ok = True
                            break
                    if ok: break
                if ok: break
        if not ok:
            return False
    return True


def geometry_recheck(before, after, guids, tol_mm=0.1):
    """Products whose geometry digest differs are compared again with a tolerance:
    the digest rounds coordinates to 0.1 mm, so a difference of a fraction of a
    micrometre at a rounding boundary changes it. A product counts as changed only
    if its face count or styles differ, or a vertex of either shape lies more than
    tol_mm from every vertex of the other. Returns the products that really changed."""
    s = ifcopenshell.geom.settings()
    s.set("use-world-coords", True)
    changed = []
    for g in guids:
        x, y = _shape(before, g, s), _shape(after, g, s)
        if x is None or y is None or x[1] != y[1] or x[2] != y[2] \
                or not _within(x[0], y[0], tol_mm) or not _within(y[0], x[0], tol_mm):
            changed.append(g)
    return changed

