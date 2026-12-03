"""Fix 6.1 DUP_PSET_ON_ELEMENT (AUTO when the copies agree, decision D-09):
an element with several property sets of the same name keeps one that holds
every property of the others; the others are detached. If the copies
disagree on a value (6.2) or no copy holds them all, nothing is changed."""
from collections import defaultdict
import fixlib

CODE, CHECK = "DUP_PSET_ON_ELEMENT", "6.1"


def _props(ps):
    out = {}
    for p in ps.HasProperties or ():
        v = getattr(p, "NominalValue", None)
        out[p.Name] = repr(v.wrappedValue) if v is not None else p.get_info(include_identifier=False).__repr__()
    return out


def apply(f):
    detached, skipped = 0, 0
    for el in f.by_type("IfcObject"):
        by_name = defaultdict(list)
        for rel in fixlib.rels_of(f, el, "IfcRelDefinesByProperties", "RelatedObjects"):
            ps = rel.RelatingPropertyDefinition
            if ps is not None and ps.is_a("IfcPropertySet") and ps.Name:
                by_name[ps.Name].append((rel, ps))
        for name, entries in by_name.items():
            if len({ps.id() for _, ps in entries}) < 2:
                continue
            props = [_props(ps) for _, ps in entries]
            union = {}
            conflict = False
            for d in props:
                for k, v in d.items():
                    if k in union and union[k] != v:
                        conflict = True
                    union.setdefault(k, v)
            keep = next((i for i, d in enumerate(props) if d == union), None)
            if conflict or keep is None:
                skipped += 1
                continue
            keep_ps = entries[keep][1]
            for rel, ps in entries:
                if ps != keep_ps:
                    fixlib.remove_relation_member(f, rel, "RelatedObjects", el)
                    detached += 1
    return {"detached": detached, "left_for_review": skipped}


if __name__ == "__main__":
    fixlib.cli(apply, CODE)
