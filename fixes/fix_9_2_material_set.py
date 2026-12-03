"""Fix 9.2 DUP_MATERIAL_SET (AUTO): keep one of each set of identical material
layer, constituent or profile sets and re-point usages and associations."""
from collections import defaultdict
import fixlib

CODE, CHECK = "DUP_MATERIAL_SET", "9.2"


def apply(f):
    memo, merged = {}, 0
    for cls in ("IfcMaterialLayerSet", "IfcMaterialConstituentSet", "IfcMaterialProfileSet"):
        try:
            sets = f.by_type(cls)
        except RuntimeError:
            continue                                   # not in this schema
        groups = defaultdict(list)
        for s in sets:
            groups[fixlib.content_hash(s, memo, strip={"id"})].append(s)
        for same in groups.values():
            keep = same[0]
            for dup in same[1:]:
                fixlib.repoint(f, dup, keep)
                fixlib.remove_if_unused(f, dup)
                merged += 1
    return {"merged": merged}


if __name__ == "__main__":
    fixlib.cli(apply, CODE)
