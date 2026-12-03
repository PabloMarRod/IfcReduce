"""Fix 6.6 REDUNDANT_INSTANCE_PSET (AUTO): an instance property set whose every
property repeats, with the same value, a property of the same-named set on the
instance's type is detached; the values are inherited from the type."""
import fixlib

CODE, CHECK = "REDUNDANT_INSTANCE_PSET", "6.6"


def _vals(ps):
    return {p.Name: repr(getattr(p, "NominalValue", None).wrappedValue) if getattr(p, "NominalValue", None) is not None
            else None for p in (ps.HasProperties or ())}


def apply(f):
    detached = 0
    for rel_t in f.by_type("IfcRelDefinesByType"):
        t = rel_t.RelatingType
        type_sets = {ps.Name: _vals(ps) for ps in (getattr(t, "HasPropertySets", None) or ())
                     if ps.is_a("IfcPropertySet") and ps.Name}
        if not type_sets:
            continue
        for el in list(rel_t.RelatedObjects):
            for rel in fixlib.rels_of(f, el, "IfcRelDefinesByProperties", "RelatedObjects"):
                ps = rel.RelatingPropertyDefinition
                if ps is None or not ps.is_a("IfcPropertySet") or ps.Name not in type_sets:
                    continue
                inst, typ = _vals(ps), type_sets[ps.Name]
                if inst and None not in inst.values() and all(k in typ and typ[k] == v for k, v in inst.items()):
                    fixlib.remove_relation_member(f, rel, "RelatedObjects", el)
                    detached += 1
    return {"detached": detached}


if __name__ == "__main__":
    fixlib.cli(apply, CODE)
