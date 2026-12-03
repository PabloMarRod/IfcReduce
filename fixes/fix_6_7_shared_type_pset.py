"""Fix 6.7 SHARED_TYPE_PSET (AUTO, IFC4 and later): identical property sets
copied on several types become one set listed by all of them."""
from collections import defaultdict
import fixlib

CODE, CHECK = "SHARED_TYPE_PSET", "6.7"


def apply(f):
    if not fixlib.is_ifc4_or_later(f):
        return {"merged": 0, "note": "IFC2X3: DefinesType SET [0:1], not applied"}
    memo, groups = {}, defaultdict(list)
    for ps in f.by_type("IfcPropertySet"):
        users = list(f.get_inverse(ps))
        if users and all(u.is_a("IfcTypeObject") for u in users):
            groups[(ps.Name, fixlib.content_hash(ps, memo))].append(ps)
    merged = 0
    for sets in groups.values():
        keep = sets[0]
        for dup in sets[1:]:
            for t in list(f.get_inverse(dup)):
                hp = [keep if p == dup else p for p in t.HasPropertySets]
                t.HasPropertySets = list(dict.fromkeys(hp))
            fixlib.remove_if_unused(f, dup)
            merged += 1
    return {"merged": merged}


if __name__ == "__main__":
    fixlib.cli(apply, CODE)
