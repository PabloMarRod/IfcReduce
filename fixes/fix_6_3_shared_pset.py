"""Fix 6.3 SHARED_PSET, SHARED_PSET_STRUCTURAL, SHARED_PSET_ACCIDENTAL (AUTO,
decision D-09): distinct property sets with the same name and identical
content, attached to elements, become one set attached to all of them."""
from collections import defaultdict
import fixlib

CODE, CHECK = "SHARED_PSET", "6.3"


def apply(f):
    memo, groups = {}, defaultdict(list)
    for ps in f.by_type("IfcPropertySet"):
        users = [r for r in f.get_inverse(ps)]
        if not users or not all(r.is_a("IfcRelDefinesByProperties") for r in users):
            continue                                   # used by a type, or unused: not occurrence-level
        groups[(ps.Name, fixlib.content_hash(ps, memo))].append(ps)
    merged = 0
    for sets in groups.values():
        if len(sets) < 2:
            continue
        keep = sets[0]
        keep_rel = next(r for r in f.get_inverse(keep) if r.is_a("IfcRelDefinesByProperties"))
        for dup in sets[1:]:
            for rel in [r for r in f.get_inverse(dup) if r.is_a("IfcRelDefinesByProperties")]:
                objs = list(keep_rel.RelatedObjects) + [o for o in rel.RelatedObjects if o not in keep_rel.RelatedObjects]
                keep_rel.RelatedObjects = objs
                f.remove(rel)
            fixlib.remove_if_unused(f, dup)
            merged += 1
    return {"merged": merged}


if __name__ == "__main__":
    fixlib.cli(apply, CODE)
