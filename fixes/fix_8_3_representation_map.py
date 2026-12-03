"""Fix 8.3 DUP_MAPPED_ITEM (AUTO): merge identical IfcRepresentationMaps into
one and re-point the IfcMappedItems (and type RepresentationMaps) to it.
Maps are merged only where their items carry the same styles and the types
and products that use them have the same materials, so that the geometry
keeps its appearance."""
from collections import defaultdict
import fixlib
import ifcopenshell.util.element as ue

CODE, CHECK = "DUP_MAPPED_ITEM", "8.3"


def _user_materials(f, m, memo):
    """Materials of the types and products that use a map. Maps are merged only
    when their users have the same materials: viewers derive the colour of mapped
    geometry from the material of the type or product that uses it."""
    keys = set()
    def mat(x):
        mt = ue.get_material(x, should_skip_usage=True)
        return fixlib.content_hash(mt, memo, strip={"id"}) if mt is not None else None
    for inv in f.get_inverse(m):
        if inv.is_a("IfcTypeProduct"):
            keys.add(mat(inv))
        elif inv.is_a("IfcMappedItem"):
            for rep in f.get_inverse(inv):
                for pds in f.get_inverse(rep):
                    for prod in f.get_inverse(pds):
                        if prod.is_a("IfcProduct"):
                            keys.add(mat(prod))
    return frozenset(keys)


def apply(f):
    fixlib.reset_style_index()
    memo, groups = {}, defaultdict(list)
    for m in f.by_type("IfcRepresentationMap"):
        groups[(fixlib.content_hash(m, memo, strip={"id"}), fixlib.style_signature(f, m, memo),
                _user_materials(f, m, memo))].append(m)
    merged = 0
    for maps in groups.values():
        keep = maps[0]
        for dup in maps[1:]:
            fixlib.repoint(f, dup, keep)
            fixlib.remove_if_unused(f, dup)
            merged += 1
    for t in f.by_type("IfcTypeProduct"):                # a type may now list the same map twice
        rm = list(t.RepresentationMaps or ())
        if len(set(rm)) < len(rm):
            t.RepresentationMaps = list(dict.fromkeys(rm))
    return {"merged": merged}


if __name__ == "__main__":
    fixlib.cli(apply, CODE)
