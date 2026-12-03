"""Fix 8.4 DUP_PLACEMENT (AUTO, IFC4 and later): keep one of the
IfcLocalPlacements that share parent placement and relative transform, and
re-point products and child placements to it (decision D-08)."""
from collections import defaultdict
import fixlib

CODE, CHECK = "DUP_PLACEMENT", "8.4"


def _rel_key(lp, mm):
    rel = lp.RelativePlacement
    if rel is None:
        return None
    loc = tuple(rel.Location.Coordinates) if getattr(rel, "Location", None) else (0.0, 0.0, 0.0)
    loc = loc + (0.0,) * (3 - len(loc))
    axis, ref = getattr(rel, "Axis", None), getattr(rel, "RefDirection", None)
    return (tuple(round(float(v) * mm, 1) + 0.0 for v in loc),
            fixlib.unit_dir(axis.DirectionRatios) if axis is not None else (0.0, 0.0, 1.0),
            fixlib.unit_dir(ref.DirectionRatios) if ref is not None else (1.0, 0.0, 0.0))


def apply(f):
    if not fixlib.is_ifc4_or_later(f):
        return {"merged": 0, "note": "IFC2X3: PlacesObject SET [1:1], not applied"}
    mm, groups = fixlib.unit_mm(f), defaultdict(list)
    seen = set()
    for p in f.by_type("IfcProduct"):
        lp = getattr(p, "ObjectPlacement", None)
        if lp is None or not lp.is_a("IfcLocalPlacement") or lp.id() in seen:
            continue
        seen.add(lp.id())
        key = _rel_key(lp, mm)
        if key is not None:
            parent = lp.PlacementRelTo
            groups[(parent.id() if parent is not None else None, key)].append(lp)
    merged = 0
    for lps in groups.values():
        keep = lps[0]
        for dup in lps[1:]:
            fixlib.repoint(f, dup, keep)
            fixlib.remove_if_unused(f, dup)
            merged += 1
    return {"merged": merged}


if __name__ == "__main__":
    fixlib.cli(apply, CODE)
