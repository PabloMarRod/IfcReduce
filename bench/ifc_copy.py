"""Copy helpers that mimic how exporters write duplicated content.

copy_shared_aware(f, entity): deep-copies an entity graph, but keeps
entities that are referenced from more than one place in the file shared
(origin points, directions, contexts, styles, representation maps).  That
is how authoring tools write repeated content, so a copy made this way is
what a real duplicate looks like in an export.
"""
import ifcopenshell

KEEP = ("IfcGeometricRepresentationContext", "IfcRepresentationMap", "IfcOwnerHistory",
        "IfcMaterial", "IfcPresentationStyle", "IfcSurfaceStyle")


def copy_shared_aware(f, entity, memo=None, force=True):
    """force=True always copies the entity passed in (the root of the copy);
    only entities below it are kept shared when referenced from elsewhere."""
    if memo is None:
        memo = {}
    if entity is None:
        return None
    eid = entity.id()
    if eid in memo:
        return memo[eid]
    if not force and (any(entity.is_a(k) for k in KEEP) or (eid and len(f.get_inverse(entity)) > 1)):
        memo[eid] = entity
        return entity
    info = entity.get_info(include_identifier=False, recursive=False)
    cls = info.pop("type")
    attrs = {}
    for k, v in info.items():
        attrs[k] = _copy_val(f, v, memo)
    new = f.create_entity(cls, **attrs)
    memo[eid] = new
    return new


def _copy_val(f, v, memo):
    if isinstance(v, ifcopenshell.entity_instance):
        if v.id() == 0:          # simple type wrapper (e.g. IfcLabel)
            return v
        return copy_shared_aware(f, v, memo, force=False)
    if isinstance(v, (tuple, list)):
        return type(v)(_copy_val(f, x, memo) for x in v)
    return v
