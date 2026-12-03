"""Building blocks for IfcReduce bench fixtures.

Helpers and injection functions: each inj_<CODE>(f, s) adds one duplication
to an open model and returns (entities, note).  `s` is the target selection
returned by pick(f).  Copies are written the way exporters write them
(see ifc_copy.py), and GlobalIds are seeded so fixtures are reproducible.
"""
import json, os, shutil, sys
import numpy as np
import ifcopenshell, ifcopenshell.guid
import ifcopenshell.api.root as root
import ifcopenshell.util.element as ue
import ifcopenshell.util.placement as up
from ifc_copy import copy_shared_aware

DAY = 86400


# ─── helpers ──────────────────────────────────────────────────────────────────
def oh_of(f, el=None):
    if el is not None and getattr(el, "OwnerHistory", None):
        return el.OwnerHistory
    ohs = f.by_type("IfcOwnerHistory")
    return ohs[0] if ohs else None


import random as _random, uuid as _uuid
_RNG = _random.Random(42)


def new_guid():
    """Seeded GlobalIds, so re-running the script gives the same seeded files."""
    return ifcopenshell.guid.compress(_uuid.UUID(int=_RNG.getrandbits(128), version=4).hex)


ifcopenshell.guid.new = new_guid  # also used inside ifcopenshell.api calls


def rooted(f, cls, el=None, **kw):
    return f.create_entity(cls, GlobalId=new_guid(), OwnerHistory=oh_of(f, el), **kw)


def label(f, v):
    if isinstance(v, bool):
        return f.create_entity("IfcBoolean", v)
    if isinstance(v, float):
        return f.create_entity("IfcReal", v)
    return f.create_entity("IfcLabel", str(v))


def add_pset_raw(f, objs, name, props, attach_to_type=False):
    """Create a new IfcPropertySet (never reuses an existing one)."""
    hp = [f.create_entity("IfcPropertySingleValue", Name=k, NominalValue=label(f, v)) for k, v in props.items()]
    ps = rooted(f, "IfcPropertySet", objs[0], Name=name, HasProperties=hp)
    if attach_to_type:
        for t in objs:
            t.HasPropertySets = tuple(t.HasPropertySets or ()) + (ps,)
    else:
        rooted(f, "IfcRelDefinesByProperties", objs[0], RelatedObjects=list(objs), RelatingPropertyDefinition=ps)
    return ps


def world_matrix(el):
    return np.array(up.get_local_placement(el.ObjectPlacement))


def origin(el):
    m = world_matrix(el)
    return m[0][3], m[1][3], m[2][3]


def make_axis(f, xyz, m=None):
    pt = f.create_entity("IfcCartesianPoint", Coordinates=tuple(float(c) for c in xyz))
    if m is None:
        return f.create_entity("IfcAxis2Placement3D", Location=pt)
    z = f.create_entity("IfcDirection", DirectionRatios=tuple(float(c) for c in m[:3, 2]))
    x = f.create_entity("IfcDirection", DirectionRatios=tuple(float(c) for c in m[:3, 0]))
    return f.create_entity("IfcAxis2Placement3D", Location=pt, Axis=z, RefDirection=x)


def absolute_placement(f, m):
    return f.create_entity("IfcLocalPlacement", PlacementRelTo=None, RelativePlacement=make_axis(f, m[:3, 3], m))


def offset_placement(f, el, dx):
    """New absolute placement at the element's world position shifted by dx (model units) in X."""
    m = world_matrix(el).copy()
    m[0][3] += dx
    return absolute_placement(f, m)


def container(el):
    rels = getattr(el, "ContainedInStructure", None) or ()
    return rels[0].RelatingStructure if rels else None


def contain(f, el, structure):
    rooted(f, "IfcRelContainedInSpatialStructure", el, RelatingStructure=structure, RelatedElements=[el])


def full_copy(f, el, name_suffix=None, dx=None):
    """Copy an element the way an exporter writes a duplicate."""
    n = root.copy_class(f, product=el)
    if el.Representation is not None:
        n.Representation = copy_shared_aware(f, el.Representation)
    if dx is not None:
        n.ObjectPlacement = offset_placement(f, el, dx)
    if name_suffix:
        n.Name = (el.Name or "") + name_suffix
        if getattr(el, "Tag", None):
            n.Tag = el.Tag + name_suffix
    return n


def type_of(el):
    return ue.get_type(el)


def instances(t):
    out = []
    for rel in (getattr(t, "Types", None) or getattr(t, "ObjectTypeOf", None) or ()):
        out.extend(rel.RelatedObjects)
    return out


def move_to_type(f, inst, new_type):
    """Reassign one instance to another type without touching its geometry."""
    for rel in list(getattr(inst, "IsTypedBy", None) or []) + [r for r in (getattr(inst, "IsDefinedBy", None) or []) if r.is_a("IfcRelDefinesByType")]:
        rel.RelatedObjects = tuple(o for o in rel.RelatedObjects if o != inst)
    rooted(f, "IfcRelDefinesByType", inst, RelatedObjects=[inst], RelatingType=new_type)


def class_ref(f, ident, name, el):
    if f.schema == "IFC2X3":
        return f.create_entity("IfcClassificationReference", ItemReference=ident, Name=name)
    return f.create_entity("IfcClassificationReference", Identification=ident, Name=name)


def far(f):
    """A large X offset in model units (100 m), so moved copies are never co-located."""
    import ifcopenshell.util.unit as uu
    return 100.0 / uu.calculate_unit_scale(f)


def tidy_owner_history(f, before_ids, target):
    """API calls create a fresh IfcOwnerHistory per new entity.  Point new
    entities back at the target's history and drop the extras, so the only
    duplication in a seeded file is the one injected."""
    keep = oh_of(f, target)
    for e in f.by_type("IfcRoot"):
        oh = getattr(e, "OwnerHistory", None)
        if oh is not None and oh.id() not in before_ids:
            e.OwnerHistory = keep
    for oh in list(f.by_type("IfcOwnerHistory")):
        if oh.id() not in before_ids and not f.get_inverse(oh):
            f.remove(oh)


# ─── target selection ─────────────────────────────────────────────────────────
def pick(f):
    agg_parents = {r.RelatingObject.id() for r in f.by_type("IfcRelAggregates")}
    def ok(e):
        try:
            o = origin(e)
        except Exception:
            return False
        return (e.Representation is not None and e.ObjectPlacement is not None
                and not e.is_a("IfcBuildingElementProxy") and not e.is_a("IfcOpeningElement")
                and not e.is_a("IfcFeatureElement") and e.id() not in agg_parents
                and container(e) is not None and any(abs(c) > 1e-6 for c in o))
    cands = sorted([e for e in f.by_type("IfcElement") if ok(e)], key=lambda e: e.id())
    typed = [e for e in cands if type_of(e) is not None]
    multi = [e for e in typed if len(instances(type_of(e))) >= 2]
    target = (multi or typed or cands)[0]
    other = next((e for e in cands if e.is_a() != target.is_a()), None)
    t = type_of(target)
    sib = next((e for e in instances(t) if e != target), None) if t else None
    other_typed = next((e for e in typed if type_of(e) != t and e != target), other)
    storeys = sorted(f.by_type("IfcBuildingStorey"), key=lambda e: e.id())
    deep = next((e for e in cands if e.Representation and any(
        i.is_a() in ("IfcFaceBasedSurfaceModel", "IfcFacetedBrep", "IfcShellBasedSurfaceModel")
        for r in e.Representation.Representations for i in r.Items)), None)
    return dict(target=target, other=other, sib=sib, other_typed=other_typed, type=t,
                storey=container(target) if container(target).is_a("IfcBuildingStorey") else storeys[0],
                storeys=storeys, building=sorted(f.by_type("IfcBuilding"), key=lambda e: e.id())[0],
                site=(sorted(f.by_type("IfcSite"), key=lambda e: e.id()) or [None])[0], deep=deep)


# ─── injections: each returns (gt_ids, note) ──────────────────────────────────
def inj_DUP_GUID(f, s):
    s["other"].GlobalId = s["target"].GlobalId
    return [s["target"].id(), s["other"].id()], "second element given the target's GlobalId"


def inj_DUP_ELEMENT(f, s):
    n = full_copy(f, s["target"])
    return [s["target"].id(), n.id()], "exact copy at the same place (new GlobalId)"


def inj_OVERLAP_ELEMENT(f, s):
    n = full_copy(f, s["target"], name_suffix=" (2)")
    add_pset_raw(f, [n], "Bench_Status", {"Status": "Revised"})
    return [s["target"].id(), n.id()], "copy at the same place with a different property value (not identical, not semantically equal)"


def inj_REDUNDANT_PROXY(f, s):
    t = s["target"]
    p = root.create_entity(f, ifc_class="IfcBuildingElementProxy", name="Imported object")
    p.ObjectPlacement, p.Representation = t.ObjectPlacement, t.Representation
    contain(f, p, s["storey"])
    return [p.id(), t.id()], "proxy sharing the target's placement and representation"


def inj_SEMANTIC_DUP(f, s):
    t = s["target"]
    n = full_copy(f, t)
    add_pset_raw(f, [t], "Inj_Semantic", {"FireRating": "EI60"})
    add_pset_raw(f, [n], "Inj_Semantic", {"fire_rating": "EI60"})
    return [t.id(), n.id()], "co-located copy; one property written under a synonym name"


def inj_SUPERSEDED_ELEMENT(f, s):
    t = s["target"]
    n = full_copy(f, t, name_suffix=" (rev)")
    oh = oh_of(f, t)
    ts = (oh.LastModifiedDate or oh.CreationDate) if oh else 1767225600
    info = oh.get_info(include_identifier=False, recursive=False) if oh else {}
    info.pop("type", None)
    info.update(CreationDate=ts + 400 * DAY, LastModifiedDate=ts + 400 * DAY, ChangeAction="MODIFIED")
    n.OwnerHistory = f.create_entity("IfcOwnerHistory", **info)
    return [t.id(), n.id()], "co-located copy with OwnerHistory dated 400 days later"


def inj_PHASE_CONFLICT(f, s):
    for rel in getattr(s["target"], "IsDefinedBy", None) or []:
        pd = getattr(rel, "RelatingPropertyDefinition", None)
        if pd is not None and pd.is_a("IfcPropertySet") and pd.Name == "PSet_Revit_Phasing":
            props = {p.Name: p for p in pd.HasProperties}
            if "Phase Demolished" in props:
                props["Phase Demolished"].NominalValue = label(f, "New Construction")
            else:
                pd.HasProperties = tuple(pd.HasProperties) + (
                    f.create_entity("IfcPropertySingleValue", Name="Phase Demolished", NominalValue=label(f, "New Construction")),)
            return [s["target"].id()], "Phase Demolished set on the existing Revit phasing set"
    add_pset_raw(f, [s["target"]], "PSet_Revit_Phasing", {"Phase Created": "Existing", "Phase Demolished": "New Construction"})
    return [s["target"].id()], "Phase Demolished set on an element still in the model"


def copy_type(f, t):
    t2 = root.copy_class(f, product=t)
    if getattr(t, "RepresentationMaps", None):
        t2.RepresentationMaps = [copy_shared_aware(f, m, memo={}) for m in t.RepresentationMaps]
    return t2


def inj_DUP_TYPE(f, s):
    t = s["type"]
    t2 = copy_type(f, t)
    if s["sib"] is not None:
        move_to_type(f, s["sib"], t2)
    return [t.id(), t2.id()], "type copied; one instance moved to the copy"


def inj_NEAR_DUP_TYPE(f, s):
    t = s["type"]
    t2 = copy_type(f, t)
    t2.Description = "variant"
    if s["sib"] is not None:
        move_to_type(f, s["sib"], t2)
    return [t.id(), t2.id()], "type copied with a different Description; same name and properties"


def inj_ORPHAN_TYPE(f, s):
    t2 = root.create_entity(f, ifc_class=s["type"].is_a(), name="Inj unused type")
    return [t2.id()], "new type with no instances"


def inj_MISCLASS_PROXY(f, s):
    p = root.create_entity(f, ifc_class="IfcBuildingElementProxy", name="Door D99")
    p.ObjectPlacement = offset_placement(f, s["target"], far(f) * 1.7)
    contain(f, p, s["storey"])
    return [p.id()], "proxy named as a door"


def inj_HIGH_PROXY_RATIO(f, s):
    prods = len(f.by_type("IfcProduct"))
    prox = len(f.by_type("IfcBuildingElementProxy"))
    k = int(max(0, (0.26 * prods - prox) / 0.74)) + 1
    for i in range(k):
        p = root.create_entity(f, ifc_class="IfcBuildingElementProxy", name=f"Object {i:03d}")
        p.ObjectPlacement = offset_placement(f, s["target"], far(f) * (2 + i * 0.01))
        contain(f, p, s["storey"])
    return [], f"{k} plain proxies added to push the proxy share above 25%"


def inj_DUP_PSET_ON_ELEMENT(f, s):
    add_pset_raw(f, [s["target"]], "Inj_Pset", {"Note": "x"})
    add_pset_raw(f, [s["target"]], "Inj_Pset", {"Note": "x"})
    return [s["target"].id()], "same property set attached twice, same values"


def inj_CONTRADICTORY_PROPS(f, s):
    add_pset_raw(f, [s["target"]], "Inj_Pset", {"Note": "x"})
    add_pset_raw(f, [s["target"]], "Inj_Pset", {"Note": "y"})
    return [s["target"].id()], "same property set attached twice, different values"


REVIT_SETS = ["PSet_Revit_Analytical Model", "PSet_Revit_Structural Analysis", "PSet_Revit_Type_Other",
              "PSet_Revit_Structural", "PSet_Revit_Constraints", "PSet_Revit_Type_Graphics",
              "PSet_Revit_Type_IFC Parameters", "PSet_Revit_Type_Materials and Finishes",
              "PSet_Revit_Type_Construction", "PSet_Revit_Type_Dimensions", "PSet_Revit_Type_Structural",
              "PSet_Revit_Type_Identity Data", "PSet_Revit_Type_Constraints"]


def inj_SHARED_PSET(f, s):
    els = [s["target"], s["other"]]
    have = set()
    for e in els:
        have |= set(ue.get_psets(e))
    name = next(n for n in REVIT_SETS if n not in have)
    for e in els:
        add_pset_raw(f, [e], name, {"Inj Key": "inj"})
    return [e.id() for e in els], "two elements with an identical Revit system set"


def inj_SHARED_PSET_STRUCTURAL(f, s):
    els = [s["target"], s["sib"]]
    for e in els:
        add_pset_raw(f, [e], "Inj_Shared", {"Mark": "A"})
    return [e.id() for e in els], "two instances of one type with an identical set"


def inj_SHARED_PSET_ACCIDENTAL(f, s):
    els = [s["target"], s["other_typed"]]
    for e in els:
        add_pset_raw(f, [e], "Inj_Shared", {"Mark": "A"})
    return [e.id() for e in els], "two elements of different types with an identical set"


def inj_DUP_QSET_ON_ELEMENT(f, s):
    for _ in range(2):
        q = f.create_entity("IfcQuantityLength", Name="Length", LengthValue=1000.0)
        qs = rooted(f, "IfcElementQuantity", s["target"], Name="Inj_Qto", Quantities=[q])
        rooted(f, "IfcRelDefinesByProperties", s["target"], RelatedObjects=[s["target"]], RelatingPropertyDefinition=qs)
    return [s["target"].id()], "same quantity set attached twice"


def inj_SYNONYM_PROPS(f, s):
    add_pset_raw(f, [s["target"]], "Inj_Syn", {"FireRating": "EI60", "fire_rating": "EI60"})
    return [s["target"].id()], "two synonym property names, same value"


def inj_SYNONYM_CONFLICT(f, s):
    add_pset_raw(f, [s["target"]], "Inj_Syn", {"FireRating": "EI60", "fire_rating": "EI90"})
    return [s["target"].id()], "two synonym property names, different values"


def inj_REDUNDANT_INSTANCE_PSET(f, s):
    props = {"Inj A": "a", "Inj B": 1.0}
    add_pset_raw(f, [s["type"]], "Inj_TypeSet", props, attach_to_type=True)
    add_pset_raw(f, [s["target"]], "Inj_TypeSet", props)
    return [s["target"].id()], "instance set repeats every value of its type set"


def inj_DUP_GEOMETRY(f, s):
    n = full_copy(f, s["target"], name_suffix=" (far)", dx=far(f))
    return [s["target"].id(), n.id()], "copy placed 100 m away; geometry not shared"


def inj_DUP_REP_CONTEXT(f, s):
    pds = s["target"].Representation
    first = pds.Representations[0]
    pds.Representations = tuple(pds.Representations) + (copy_shared_aware(f, first, memo={}),)
    return [s["target"].id()], f"second '{first.RepresentationIdentifier}' representation added"


def inj_DUP_MAPPED_ITEM(f, s):
    t = s["target"]
    body = t.Representation.Representations[0]
    maps = []
    for _ in range(2):
        mrep = copy_shared_aware(f, body, memo={})
        maps.append(f.create_entity("IfcRepresentationMap", MappingOrigin=make_axis(f, (0.0, 0.0, 0.0)), MappedRepresentation=mrep))
    for i, m in enumerate(maps):
        op = f.create_entity("IfcCartesianTransformationOperator3D", LocalOrigin=f.create_entity("IfcCartesianPoint", Coordinates=(0.0, 0.0, 0.0)))
        mi = f.create_entity("IfcMappedItem", MappingSource=m, MappingTarget=op)
        rep = f.create_entity("IfcShapeRepresentation", ContextOfItems=body.ContextOfItems,
                              RepresentationIdentifier=body.RepresentationIdentifier, RepresentationType="MappedRepresentation", Items=[mi])
        n = full_copy(f, t, name_suffix=f" (map {i})", dx=far(f) * (1.2 + 0.2 * i))
        n.Representation = f.create_entity("IfcProductDefinitionShape", Representations=[rep])
    ids = [m.id() for m in maps]   # the duplicated entities are the two maps
    return ids, "two RepresentationMaps with identical content, each used once"


def inj_DUP_SPATIAL_CONTAINMENT(f, s):
    st = next((x for x in s["storeys"] if x != s["storey"]), s["storey"])
    contain(f, s["target"], st)
    return [s["target"].id()], "element also contained in a second storey"


def inj_DUP_MATERIAL_ASSOC(f, s):
    t = s["target"]
    have = [r for r in (getattr(t, "HasAssociations", None) or []) if r.is_a("IfcRelAssociatesMaterial")]
    for i in range(2 - min(len(have), 1)):
        m = f.create_entity("IfcMaterial", Name=f"Inj material {i}")
        rooted(f, "IfcRelAssociatesMaterial", t, RelatedObjects=[t], RelatingMaterial=m)
    return [t.id()], "extra material association"


def inj_DUP_CLASSIFICATION(f, s):
    for _ in range(2):
        rooted(f, "IfcRelAssociatesClassification", s["target"], RelatedObjects=[s["target"]],
               RelatingClassification=class_ref(f, "INJ-01", "Injected class", s["target"]))
    return [s["target"].id()], "same classification reference associated twice"


def inj_DUP_GROUP_ASSIGN(f, s):
    g = rooted(f, "IfcGroup", s["target"], Name="Inj group")
    for _ in range(2):
        rooted(f, "IfcRelAssignsToGroup", s["target"], RelatedObjects=[s["target"]], RelatingGroup=g)
    return [s["target"].id()], "element assigned to one group twice"


def inj_DUP_STOREY(f, s):
    src = s["storey"]
    n = root.create_entity(f, ifc_class="IfcBuildingStorey", name=(src.Name or "") + " copy")
    n.Elevation = src.Elevation
    n.ObjectPlacement = copy_shared_aware(f, src.ObjectPlacement, memo={})
    rooted(f, "IfcRelAggregates", n, RelatingObject=s["building"], RelatedObjects=[n])
    return [src.id(), n.id()], "second storey at the same elevation"


def inj_DUP_BUILDING(f, s):
    b = s["building"]
    n = root.create_entity(f, ifc_class="IfcBuilding", name=b.Name or "Building")
    if not b.Name:
        b.Name = n.Name
    n.ObjectPlacement = copy_shared_aware(f, b.ObjectPlacement, memo={})
    parent = s["site"] or b.Decomposes[0].RelatingObject
    rooted(f, "IfcRelAggregates", n, RelatingObject=parent, RelatedObjects=[n])
    return [b.id(), n.id()], "second building with the same name"


def inj_DUP_AGGREGATION(f, s):
    rooted(f, "IfcRelAggregates", s["storey"], RelatingObject=s["building"], RelatedObjects=[s["storey"]])
    return [s["storey"].id()], "storey aggregated into the building twice"


def inj_PARALLEL_DECOMPOSITION(f, s):
    a = root.create_entity(f, ifc_class="IfcElementAssembly", name="Inj assembly")
    a.ObjectPlacement = offset_placement(f, s["target"], far(f) * 3)
    contain(f, a, s["storey"])
    rooted(f, "IfcRelAggregates", a, RelatingObject=a, RelatedObjects=[s["target"]])
    return [s["target"].id()], "contained element also aggregated into an assembly"


def inj_DUP_PLACEMENT(f, s):
    # decision D-08: a second placement with the same parent and the same relative transform
    s["other"].ObjectPlacement = copy_shared_aware(f, s["target"].ObjectPlacement, memo={})
    return [s["target"].id(), s["other"].id()], "element of another class given its own placement with the target's parent and relative transform"


def inj_COPIED_PLACEMENT(f, s):
    s["other"].ObjectPlacement = copy_shared_aware(f, s["target"].ObjectPlacement, memo={})
    return [s["target"].id(), s["other"].id()], "element of another class given a copy of the target's placement chain"


def inj_DUP_OWNER_HISTORY(f, s):
    oh = oh_of(f, s["target"])
    info = oh.get_info(include_identifier=False, recursive=False); info.pop("type")
    n = f.create_entity("IfcOwnerHistory", **info)
    s["target"].OwnerHistory = n
    return [oh.id(), n.id()], "identical OwnerHistory created and assigned"


def inj_DUP_MATERIAL_SET(f, s):
    sets = sorted(f.by_type("IfcMaterialLayerSet"), key=lambda e: e.id())
    if sets:
        n = copy_shared_aware(f, sets[0], memo={})
        return [sets[0].id(), n.id()], "material layer set copied"
    m = f.create_entity("IfcMaterial", Name="Inj material")
    ids = []
    for _ in range(2):
        ls = f.create_entity("IfcMaterialLayerSet", MaterialLayers=[f.create_entity("IfcMaterialLayer", Material=m, LayerThickness=100.0)], LayerSetName="Inj set")
        ids.append(ls.id())
    return ids, "two identical material layer sets created"


# negative control: different deep geometry must not be reported as identical
def neg_DUP_GEOMETRY_deep(f, s):
    d = s["deep"]
    n = full_copy(f, d, name_suffix=" (far)", dx=far(f))
    for r in n.Representation.Representations:
        for i in r.Items:
            if i.is_a() in ("IfcFaceBasedSurfaceModel", "IfcShellBasedSurfaceModel", "IfcFacetedBrep"):
                face = (i.FbsmFaces[0].CfsFaces[0] if i.is_a("IfcFaceBasedSurfaceModel")
                        else i.SbsmBoundary[0].CfsFaces[0] if i.is_a("IfcShellBasedSurfaceModel")
                        else i.Outer.CfsFaces[0])
                loop = face.Bounds[0].Bound
                pts = list(loop.Polygon)
                pts[0] = f.create_entity("IfcCartesianPoint", Coordinates=tuple(c + 500.0 for c in pts[0].Coordinates))
                loop.Polygon = pts
                return [d.id(), n.id()], "far copy whose surface geometry differs by one vertex moved 500 mm"
    raise RuntimeError("no deep geometry")


def reduced_copy(base, keep_guid, move=False, conflict=False, keep_guid_value=True):
    """Second 'discipline' file: the base with every element removed except the target,
    every GlobalId regenerated except (optionally) the target's."""
    f = ifcopenshell.open(base)
    s = pick(f)
    t = s["target"]
    tid = t.id()
    for eid in sorted(e.id() for e in f.by_type("IfcElement")):
        if eid == tid:
            continue
        try:
            root.remove_product(f, product=f.by_id(eid))
        except RuntimeError:
            pass  # already removed together with a parent
    for e in f.by_type("IfcRoot"):
        if e != t or not keep_guid_value:
            e.GlobalId = new_guid()
    if move:
        t.ObjectPlacement = offset_placement(f, t, far(f))
    if conflict:
        changed = False
        for rel in getattr(t, "IsDefinedBy", None) or []:
            pd = getattr(rel, "RelatingPropertyDefinition", None)
            if pd is None or not pd.is_a("IfcPropertySet"):
                continue
            for prop in pd.HasProperties:
                v = getattr(prop, "NominalValue", None)
                if v is not None and isinstance(v.wrappedValue, str):
                    prop.NominalValue = f.create_entity(v.is_a(), v.wrappedValue + " (rev)")
                    changed = True
                    break
                if v is not None and isinstance(v.wrappedValue, float):
                    prop.NominalValue = f.create_entity(v.is_a(), v.wrappedValue + 1.0)
                    changed = True
                    break
            if changed:
                break
        if not changed:
            raise RuntimeError("target has no single-value property to change")
    return f, t


