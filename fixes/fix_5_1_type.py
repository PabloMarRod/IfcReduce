"""Fix 5.1 DUP_TYPE (AUTO): identical type definitions are merged into one.
Types are identical when their attributes, property sets, representation maps,
material and classification associations agree (GlobalId and history aside).
Instances of the removed types are re-typed to the kept one."""
from collections import defaultdict
import fixlib

CODE, CHECK = "DUP_TYPE", "5.1"


def _assoc_key(f, t, memo):
    keys = []
    for r in f.get_inverse(t):
        if r.is_a("IfcRelAssociates") and t in (r.RelatedObjects or ()):
            target = getattr(r, "RelatingMaterial", None) or getattr(r, "RelatingClassification", None) \
                or getattr(r, "RelatingDocument", None) or getattr(r, "RelatingLibrary", None)
            keys.append((r.is_a(), fixlib.content_hash(target, memo) if target is not None else None))
    return tuple(sorted(keys, key=str))


def apply(f):
    memo, groups = {}, defaultdict(list)
    for t in f.by_type("IfcTypeObject"):
        groups[(t.is_a(), fixlib.content_hash(t, memo), _assoc_key(f, t, memo))].append(t)
    merged = 0
    for types in groups.values():
        keep = types[0]
        keep_rels = [r for r in f.get_inverse(keep) if r.is_a("IfcRelDefinesByType")]
        for dup in types[1:]:
            for r in list(f.get_inverse(dup)):
                if r.is_a("IfcRelDefinesByType"):
                    if keep_rels:
                        kr = keep_rels[0]
                        kr.RelatedObjects = list(kr.RelatedObjects) + [o for o in r.RelatedObjects if o not in kr.RelatedObjects]
                        f.remove(r)
                    else:
                        r.RelatingType = keep
                        keep_rels = [r]
                elif r.is_a("IfcRelAssociates"):
                    fixlib.remove_relation_member(f, r, "RelatedObjects", dup)   # keep has the same association
                else:
                    fixlib.repoint(f, dup, keep)
            fixlib.remove_if_unused(f, dup)
            merged += 1
    return {"merged": merged}


if __name__ == "__main__":
    fixlib.cli(apply, CODE)
