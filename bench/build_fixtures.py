"""Build the IfcReduce bench fixtures.

    python build_fixtures.py [out_dir]          (default: fixtures)

Every fixture is an IFC4 file built for its test alone: a minimal scaffold
plus only the elements that test needs (see build_mini), so all files can be
published and nothing unrelated to the test is in them.  Each fixture carries its own test
specification in the IFC header (FILE_DESCRIPTION, entry 'IfcReduceBench
{json}'), so a single file is enough to run its test:

    test      test ID (P- positive, N- negative, R- precedence)
    kind      Positive | Negative | Precedence
    title     what the test checks
    require   codes that must be reported for the test entities
    forbid    codes that must NOT be reported for the test entities
    severity  expected severity of the required code (positive tests)
    entities  GlobalIds (or #STEP ids for entities without one) the
              findings must involve; empty = any finding of that code
    scope     file | folder (cross-file tests: run the whole folder)

GlobalIds and header time stamps are fixed, so rebuilding gives the same files.
"""
import json, os, shutil, sys, tempfile
import numpy as np
import ifcopenshell
import injections as I
from ifc_copy import copy_shared_aware
from injections import (pick, full_copy, add_pset_raw, rooted, contain, offset_placement,
                        absolute_placement, world_matrix, far, class_ref, oh_of, reduced_copy,
                        tidy_owner_history, new_guid)
import ifcopenshell.api.root as root
import ifcopenshell.api.unit, ifcopenshell.api.context, ifcopenshell.api.aggregate, ifcopenshell.api.spatial
import ifcopenshell.api.type, ifcopenshell.api.geometry, ifcopenshell.api.material, ifcopenshell.api.pset
import ifcopenshell.api.classification, ifcopenshell.api.group
api = ifcopenshell.api

BENCH = "IfcReduceBench"
VERSION = "1.0.0"
STAMP = "2026-01-01T00:00:00"
TS = 1767225600  # 2026-01-01T00:00:00Z


# ─── minimal models ──────────────────────────────────────────────────────────
# Every fixture is built for its test alone: a minimal scaffold plus only the
# ingredients that test needs.  The scaffold is IfcProject, units, a Body and
# an Axis context, IfcSite > IfcBuilding > IfcBuildingStorey and one
# IfcOwnerHistory.  Site and building carry no placement, so the scaffold
# itself contains nothing a duplication check could report.
#
# Ingredients:
#   wall          IfcWall 'W01' of IfcWallType 'Ext wall 300' (layer set on the type,
#                 Pset_WallCommon on type and instance), contained in Level 0
#   wall2         a second instance of the same wall type, 'W02'
#   slab          IfcSlab 'Slab L0', untyped, own material and pset
#   slab_typed    IfcSlab 'Slab L0' of IfcSlabType 'Slab 250'
#   column        IfcColumn 'C01' of IfcColumnType 'RC column 300x300'
#   storey2       second storey 'Level 1' at +3200
#   classification  Uniclass references for walls and slabs
#   walls10       eight more instances of the wall type (for proxy-share tests)
#   origin        site and building placed at the origin, storey relative to them
INGREDIENTS = ("wall", "wall2", "slab", "slab_typed", "column", "storey2", "classification", "walls10", "origin")


UNIT_SCALE = {"mm": 1.0, "m": 0.001, "ft": 1 / 304.8}   # model units per millimetre
UNIT_ASSIGN = {"m": {"is_metric": True, "raw": "METERS"}, "ft": {"is_metric": False, "raw": "FEET"}}


def build_mini(path, ingredients, key, schema="IFC4", units="mm"):
    unknown = set(ingredients) - set(INGREDIENTS)
    assert not unknown, unknown
    I._RNG.seed(f"mini:{key}")
    f = ifcopenshell.file(schema=schema)
    person = f.create_entity("IfcPerson", FamilyName="Bench")
    org = f.create_entity("IfcOrganization", Name="IfcReduce bench")
    po = f.create_entity("IfcPersonAndOrganization", ThePerson=person, TheOrganization=org)
    app = f.create_entity("IfcApplication", ApplicationDeveloper=org, Version=VERSION,
                          ApplicationFullName="IfcReduce bench build_fixtures.py", ApplicationIdentifier="ifcreduce-bench")
    import ifcopenshell.api.owner.settings as owner_settings
    owner_settings.get_user = lambda _f: po        # IFC2X3 needs an owner for every rooted entity;
    owner_settings.get_application = lambda _f: app  # all are re-pointed to one history at the end
    R = root.create_entity
    project = R(f, ifc_class="IfcProject", name=f"IfcReduce bench {key}")
    if units == "mm":
        api.unit.assign_unit(f)  # millimetres
    else:
        api.unit.assign_unit(f, length=UNIT_ASSIGN[units])
    u = UNIT_SCALE[units]        # coordinates below are written in mm and scaled to model units
    model = api.context.add_context(f, context_type="Model")
    body = api.context.add_context(f, context_type="Model", context_identifier="Body", target_view="MODEL_VIEW", parent=model)
    api.context.add_context(f, context_type="Model", context_identifier="Axis", target_view="GRAPH_VIEW", parent=model)
    site = R(f, ifc_class="IfcSite", name="Site")
    bldg = R(f, ifc_class="IfcBuilding", name="Building A")
    api.aggregate.assign_object(f, products=[site], relating_object=project)
    api.aggregate.assign_object(f, products=[bldg], relating_object=site)

    def place(el, x, y, z, rel=None):
        el.ObjectPlacement = f.create_entity("IfcLocalPlacement", PlacementRelTo=rel,
                                             RelativePlacement=I.make_axis(f, (float(x) * u, float(y) * u, float(z) * u)))
    if "origin" in ingredients:
        place(site, 0, 0, 0)
        place(bldg, 0, 0, 0, site.ObjectPlacement)
    storeys = []
    for i, z in enumerate((0.0, 3200.0)[: 2 if "storey2" in ingredients else 1]):
        st = R(f, ifc_class="IfcBuildingStorey", name=f"Level {i}")
        st.Elevation = z * u
        api.aggregate.assign_object(f, products=[st], relating_object=bldg)
        place(st, 0, 0, z, bldg.ObjectPlacement)
        storeys.append(st)
    st0 = storeys[0]

    def element(cls, name, tag, x, y, z, rep, typ=None, mat=None, pset=None):
        e = R(f, ifc_class=cls, name=name)
        e.Tag = tag
        if typ is not None:
            api.type.assign_type(f, related_objects=[e], relating_type=typ)
        api.spatial.assign_container(f, products=[e], relating_structure=st0)
        place(e, x, y, z, st0.ObjectPlacement)
        api.geometry.assign_representation(f, product=e, representation=rep)
        if mat is not None:
            api.material.assign_material(f, products=[e], material=mat)
        if pset:
            name_, props = pset
            api.pset.edit_pset(f, pset=api.pset.add_pset(f, product=e, name=name_), properties=props)
        return e

    walls, slabs = [], []
    need_wall = any(k in ingredients for k in ("wall", "wall2", "walls10"))
    if need_wall:
        brick = api.material.add_material(f, name="Brick")
        block = api.material.add_material(f, name="Concrete block")
        wt = R(f, ifc_class="IfcWallType", name="Ext wall 300", predefined_type="SOLIDWALL")
        ls = api.material.add_material_set(f, name="Ext wall 300", set_type="IfcMaterialLayerSet")
        for mat, th in ((brick, 100.0), (block, 200.0)):
            api.material.add_layer(f, layer_set=ls, material=mat).LayerThickness = th
        api.material.assign_material(f, products=[wt], material=ls)
        api.pset.edit_pset(f, pset=api.pset.add_pset(f, product=wt, name="Pset_WallCommon"),
                           properties={"IsExternal": True, "ThermalTransmittance": 0.28, "FireRating": "EI60"})
        n_walls = 1 + ("wall2" in ingredients) + (8 if "walls10" in ingredients else 0)
        for n in range(1, n_walls + 1):
            rep = api.geometry.add_wall_representation(f, context=body, length=(4000 + 100 * n) / 1000, height=3.0, thickness=0.3)
            walls.append(element("IfcWall", f"W{n:02d}", f"W-{n:02d}", 1000, 1000 + 4000 * (n - 1), 0, rep, typ=wt,
                                 pset=("Pset_WallCommon", {"Reference": f"WALL-{n:02d}"})))
    if "slab" in ingredients or "slab_typed" in ingredients:
        concrete = api.material.add_material(f, name="Concrete C30/37")
        st_type = None
        if "slab_typed" in ingredients:
            st_type = R(f, ifc_class="IfcSlabType", name="Slab 250", predefined_type="FLOOR")
            api.pset.edit_pset(f, pset=api.pset.add_pset(f, product=st_type, name="Pset_SlabCommon"), properties={"IsExternal": False})
        rep = api.geometry.add_slab_representation(f, context=body, depth=0.25, polyline=[(0, 0), (9.0, 0), (9.0, 7.0), (0, 7.0)])
        slabs.append(element("IfcSlab", "Slab L0", "S-0", 500, 500, -250, rep, typ=st_type, mat=concrete,
                             pset=("Pset_SlabCommon", {"Reference": "SLAB-0"})))
    if "column" in ingredients:
        ct = R(f, ifc_class="IfcColumnType", name="RC column 300x300", predefined_type="COLUMN")
        api.pset.edit_pset(f, pset=api.pset.add_pset(f, product=ct, name="Pset_ColumnCommon"), properties={"LoadBearing": True})
        prof = f.create_entity("IfcRectangleProfileDef", ProfileType="AREA", XDim=300.0 * u, YDim=300.0 * u)
        rep = api.geometry.add_profile_representation(f, context=body, profile=prof, depth=2.95)
        element("IfcColumn", "C01", "C-01", 3000, 3000, 0, rep, typ=ct, pset=("Pset_ColumnCommon", {"Reference": "COL-01"}))
    if "classification" in ingredients:
        uni = api.classification.add_classification(f, classification="Uniclass 2015")
        if walls:
            api.classification.add_reference(f, products=walls, identification="EF_25_10", name="Walls", classification=uni)
        if slabs:
            api.classification.add_reference(f, products=slabs, identification="EF_30_20", name="Floors", classification=uni)

    oh = f.create_entity("IfcOwnerHistory", OwningUser=po, OwningApplication=app, ChangeAction="NOCHANGE", CreationDate=TS)
    for e in f.by_type("IfcRoot"):
        e.OwnerHistory = oh
    for o in list(f.by_type("IfcOwnerHistory")):
        if o != oh and not f.get_inverse(o):
            f.remove(o)
    f.header.file_name.originating_system = "IfcReduce bench build_fixtures.py"
    f.header.file_name.time_stamp = STAMP
    f.write(path)


# ─── helpers ─────────────────────────────────────────────────────────────────
def ref(e):
    return e.GlobalId if e.is_a("IfcRoot") else f"#{e.id()}"


def refs(f, ids):
    return [ref(f.by_id(i)) for i in ids]


KEEP_UNREFERENCED = ("IfcRoot", "IfcMaterialLayerSet", "IfcMaterialProfileSet", "IfcMaterialConstituentSet",
                     "IfcMaterialDefinitionRepresentation", "IfcStyledItem")
SINGLETONS = ("IfcPerson", "IfcOrganization", "IfcPersonAndOrganization", "IfcApplication")


def purge(f):
    """Tidy a fixture so it holds only the duplication it tests:
    1. merge identical person/organisation/application records that API
       calls create as side effects (OwnerHistories are left alone, since
       9.1 tests them);
    2. remove every non-rooted entity nothing refers to (orphaned
       placements, shapes, histories), except material sets, which 9.2
       tests as stand-alone entities."""
    import ifcopenshell.util.element as ue
    for cls in SINGLETONS:
        seen = {}
        for e in sorted(f.by_type(cls, include_subtypes=False), key=lambda e: e.id()):
            key = tuple(sorted((k, str(v)) for k, v in e.get_info(recursive=False, include_identifier=False).items()))
            if key in seen:
                for inv in f.get_inverse(e):
                    ue.replace_attribute(inv, e, seen[key])
                f.remove(e)
            else:
                seen[key] = e
    while True:
        dead = [e for e in f if not any(e.is_a(k) for k in KEEP_UNREFERENCED) and not f.get_inverse(e)]
        if not dead:
            return
        for e in dead:
            f.remove(e)


# Duplications that are themselves schema violations: the fixture is invalid by design.
INVALID_BY_DESIGN = {
    "P-2.1": "IfcRoot.UR1: GlobalId must be unique",
    "P-7.1": "ContainedInStructure SET [0:1]: an element is contained in one structure only",
    "P-7.5": "Decomposes SET [0:1]: an object is aggregated into one parent only",
    "P-7.1r": "ContainedInStructure SET [0:1]: an element is contained in one structure only",
}


def write(f, path, spec, stamp=STAMP):
    purge(f)
    d = f.header.file_description
    keep = [x for x in d.description if not str(x).startswith(BENCH)]
    d.description = tuple(keep + [f"{BENCH} " + json.dumps(spec, ensure_ascii=True)])
    f.header.file_name.time_stamp = stamp
    f.write(path)


def fresh(base, key):
    I._RNG.seed(f"fixture:{key}")
    f = ifcopenshell.open(base)
    return f, pick(f)


def by_name(f, cls, name):
    return next(e for e in f.by_type(cls) if e.Name == name)


# ─── per-file builders: return (f, entity_ids) ───────────────────────────────
def via_injection(code):
    def b(base, key):
        f, s = fresh(base, key)
        before = {o.id() for o in f.by_type("IfcOwnerHistory")}
        ids, _ = getattr(I, f"inj_{code}")(f, s)
        if code not in ("SUPERSEDED_ELEMENT", "DUP_OWNER_HISTORY"):
            tidy_owner_history(f, before, s["target"])
        return f, ids
    return b


def n_far_copy(base, key):                       # N-3.1, N-3.4
    f, s = fresh(base, key)
    n = full_copy(f, s["target"], dx=far(f))
    tidy_owner_history(f, {o.id() for o in f.by_type("IfcOwnerHistory")} - {n.OwnerHistory.id()}, s["target"])
    return f, [s["target"].id(), n.id()]


def n_hosted_door(base, key):                    # N-3.2a
    f, s = fresh(base, key)
    w = s["target"]
    op = root.create_entity(f, ifc_class="IfcOpeningElement", name="Opening D01")
    door = root.create_entity(f, ifc_class="IfcDoor", name="D01")
    m = world_matrix(w)
    op.ObjectPlacement = absolute_placement(f, m)
    door.ObjectPlacement = absolute_placement(f, m)
    rooted(f, "IfcRelVoidsElement", w, RelatingBuildingElement=w, RelatedOpeningElement=op)
    rooted(f, "IfcRelFillsElement", w, RelatingOpeningElement=op, RelatedBuildingElement=door)
    contain(f, door, s["storey"])
    _tidy(f, s)
    return f, [w.id(), op.id(), door.id()]


def _assembly(f, s, contained_parts=False):
    a = root.create_entity(f, ifc_class="IfcElementAssembly", name="Truss T1")
    a.ObjectPlacement = offset_placement(f, s["target"], far(f) * 0.5)
    contain(f, a, s["storey"])
    body = s["target"].Representation.Representations[0].ContextOfItems
    parts = []
    for i, (w, h) in enumerate(((200.0, 3000.0), (150.0, 2500.0))):
        p = root.create_entity(f, ifc_class="IfcMember", name=f"Truss T1 member {i + 1}")
        p.ObjectPlacement = f.create_entity("IfcLocalPlacement", PlacementRelTo=a.ObjectPlacement,
                                            RelativePlacement=I.make_axis(f, (0.0, 0.0, 0.0)))
        prof = f.create_entity("IfcRectangleProfileDef", ProfileType="AREA", XDim=w, YDim=w)
        p.Representation = f.create_entity("IfcProductDefinitionShape", Representations=[
            api.geometry.add_profile_representation(f, context=body, profile=prof, depth=h / 1000)])
        parts.append(p)
    rooted(f, "IfcRelAggregates", a, RelatingObject=a, RelatedObjects=parts)
    if contained_parts:
        for p in parts:
            contain(f, p, s["storey"])
    return a, parts


def n_assembly_parts(base, key):                 # N-3.2b, N-7.6
    f, s = fresh(base, key)
    a, parts = _assembly(f, s)
    _tidy(f, s)
    return f, [p.id() for p in parts]


def n_proxy_other_geometry(base, key):           # N-3.3
    f, s = fresh(base, key)
    t = s["target"]
    p = root.create_entity(f, ifc_class="IfcBuildingElementProxy", name="Imported object")
    p.ObjectPlacement = t.ObjectPlacement
    body = t.Representation.Representations[0].ContextOfItems
    prof = f.create_entity("IfcRectangleProfileDef", ProfileType="AREA", XDim=600.0, YDim=400.0)
    p.Representation = f.create_entity("IfcProductDefinitionShape", Representations=[
        api.geometry.add_profile_representation(f, context=body, profile=prof, depth=1.1)])
    contain(f, p, s["storey"])
    _tidy(f, s)
    return f, [p.id(), t.id()]


def n_other_class_later(base, key):              # N-3.6
    f, s = fresh(base, key)
    o = s["other"]
    o.ObjectPlacement = absolute_placement(f, world_matrix(s["target"]))
    info = oh_of(f, o).get_info(include_identifier=False, recursive=False); info.pop("type")
    info.update(CreationDate=TS + 400 * 86400, LastModifiedDate=TS + 400 * 86400, ChangeAction="MODIFIED")
    o.OwnerHistory = f.create_entity("IfcOwnerHistory", **info)
    return f, [s["target"].id(), o.id()]


def n_phase_none(base, key):                     # N-3.7
    f, s = fresh(base, key)
    add_pset_raw(f, [s["target"]], "PSet_Revit_Phasing", {"Phase Created": "New Construction", "Phase Demolished": "None"})
    return f, [s["target"].id()]


def n_same_name_other_class(base, key):          # N-5.2
    f, s = fresh(base, key)
    a = root.create_entity(f, ifc_class="IfcWallType", name="Generic 200")
    b = root.create_entity(f, ifc_class="IfcSlabType", name="Generic 200")
    for t in (a, b):
        add_pset_raw(f, [t], "Bench_TypeData", {"Thickness": 200.0}, attach_to_type=True)
    _tidy(f, s)
    return f, [a.id(), b.id()]


def n_proxy_hint_inside_word(base, key):         # N-4.1
    f, s = fresh(base, key)
    p = root.create_entity(f, ifc_class="IfcBuildingElementProxy", name="Highlight marker")
    p.ObjectPlacement = offset_placement(f, s["target"], far(f) * 1.3)
    contain(f, p, s["storey"])
    _tidy(f, s)
    return f, [p.id()]


def n_low_proxy_share(base, key):                # N-4.2
    f, s = fresh(base, key)
    p = root.create_entity(f, ifc_class="IfcBuildingElementProxy", name="Generic object")
    p.ObjectPlacement = offset_placement(f, s["target"], far(f) * 1.3)
    contain(f, p, s["storey"])
    _tidy(f, s)
    return f, []


def n_pset_and_qset_same_name(base, key):        # N-6.1
    f, s = fresh(base, key)
    t = s["target"]
    add_pset_raw(f, [t], "Bench_Data", {"Note": "x"})
    q = f.create_entity("IfcQuantityLength", Name="Length", LengthValue=1000.0)
    qs = rooted(f, "IfcElementQuantity", t, Name="Bench_Data", Quantities=[q])
    rooted(f, "IfcRelDefinesByProperties", t, RelatedObjects=[t], RelatingPropertyDefinition=qs)
    return f, [t.id()]


def n_one_pset_many_objects(base, key):          # N-6.3
    f, s = fresh(base, key)
    els = [s["target"], s["other"]]
    add_pset_raw(f, els, "Bench_Shared", {"Zone": "A"})
    return f, [e.id() for e in els]


def n_not_synonyms(base, key):                   # N-6.5
    f, s = fresh(base, key)
    add_pset_raw(f, [s["target"]], "Bench_Dimensions", {"Width": 200.0, "Height": 200.0})
    return f, [s["target"].id()]


def n_instance_override(base, key):              # N-6.6
    f, s = fresh(base, key)
    add_pset_raw(f, [s["type"]], "Bench_TypeSet", {"A": "a", "B": 1.0}, attach_to_type=True)
    add_pset_raw(f, [s["target"]], "Bench_TypeSet", {"A": "a", "B": 2.0})
    return f, [s["target"].id()]


def _mapped_columns(f, s):
    ct = root.create_entity(f, ifc_class="IfcColumnType", name="Steel column HEB200", predefined_type="COLUMN")
    body = s["target"].Representation.Representations[0].ContextOfItems
    prof = f.create_entity("IfcRectangleProfileDef", ProfileType="AREA", XDim=200.0, YDim=200.0)
    api.geometry.assign_representation(f, product=ct, representation=api.geometry.add_profile_representation(
        f, context=body, profile=prof, depth=2.9))
    cols = []
    for i in range(3):
        c = root.create_entity(f, ifc_class="IfcColumn", name=f"SC{i + 1:02d}", predefined_type="COLUMN")
        c.Tag = f"SC-{i + 1:02d}"
        c.ObjectPlacement = offset_placement(f, s["target"], 3000.0 * (i + 1) + 500.0)
        contain(f, c, s["storey"])
        api.type.assign_type(f, related_objects=[c], relating_type=ct)   # creates IfcMappedItem reps
        add_pset_raw(f, [c], "Pset_ColumnCommon", {"Reference": f"SC-{i + 1:02d}"})
        cols.append(c)
    return ct, cols


def n_mapped_reuse(base, key):                   # N-8.1a, N-8.3
    f, s = fresh(base, key)
    ct, cols = _mapped_columns(f, s)
    _tidy(f, s)
    return f, [c.id() for c in cols]


def _surface_box(f, ctx, size, moved=None):
    x, y, z = size
    pts = [(0, 0, 0), (x, 0, 0), (x, y, 0), (0, y, 0), (0, 0, z), (x, 0, z), (x, y, z), (0, y, z)]
    if moved is not None:
        pts[moved] = tuple(c + 500.0 for c in pts[moved])
    P = [f.create_entity("IfcCartesianPoint", Coordinates=tuple(float(c) for c in p)) for p in pts]
    faces_idx = [(0, 1, 2, 3), (4, 5, 6, 7), (0, 1, 5, 4), (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7)]
    faces = [f.create_entity("IfcFace", Bounds=[f.create_entity("IfcFaceOuterBound", Bound=f.create_entity(
        "IfcPolyLoop", Polygon=[P[i] for i in fi]), Orientation=True)]) for fi in faces_idx]
    cfs = f.create_entity("IfcConnectedFaceSet", CfsFaces=faces)
    item = f.create_entity("IfcFaceBasedSurfaceModel", FbsmFaces=[cfs])
    rep = f.create_entity("IfcShapeRepresentation", ContextOfItems=ctx, RepresentationIdentifier="Body",
                          RepresentationType="SurfaceModel", Items=[item])
    return f.create_entity("IfcProductDefinitionShape", Representations=[rep])


def n_deep_geometry(base, key):                  # N-8.1b
    f, s = fresh(base, key)
    ctx = s["target"].Representation.Representations[0].ContextOfItems
    els = []
    for i, moved in enumerate((None, 6)):
        e = root.create_entity(f, ifc_class="IfcFurniture", name="Cabinet")
        e.ObjectPlacement = offset_placement(f, s["target"], far(f) * (1 + i))
        e.Representation = _surface_box(f, ctx, (600.0, 400.0, 900.0), moved)
        contain(f, e, s["storey"])
        els.append(e)
    _tidy(f, s)
    return f, [e.id() for e in els]


def n_body_and_axis(base, key):                  # N-8.2
    f, s = fresh(base, key)
    t = s["target"]
    axis_ctx = next(c for c in f.by_type("IfcGeometricRepresentationSubContext") if c.ContextIdentifier == "Axis")
    rep = api.geometry.add_axis_representation(f, context=axis_ctx, axis=[(0.0, 0.0), (8.0, 0.0)])
    t.Representation.Representations = tuple(t.Representation.Representations) + (rep,)
    return f, [t.id()]


def n_referenced_column(base, key):              # N-7.1
    f, s = fresh(base, key)
    col = next(e for e in f.by_type("IfcColumn"))
    upper = next(x for x in s["storeys"] if x != I.container(col))
    rooted(f, "IfcRelReferencedInSpatialStructure", col, RelatingStructure=upper, RelatedElements=[col])
    return f, [col.id()]


def n_type_and_instance_material(base, key):     # N-7.2
    f, s = fresh(base, key)
    t = s["target"]
    have = [r for r in (t.HasAssociations or []) if r.is_a("IfcRelAssociatesMaterial")]
    if not have:
        rooted(f, "IfcRelAssociatesMaterial", t, RelatedObjects=[t], RelatingMaterial=f.by_type("IfcMaterial")[0])
    return f, [t.id()]


def n_two_systems(base, key):                    # N-7.3a
    f, s = fresh(base, key)
    slab = sorted(f.by_type("IfcSlab"), key=lambda e: e.id())[0]
    nrm = api.classification.add_classification(f, classification="NRM1")
    api.classification.add_reference(f, products=[slab], identification="2.3.1", name="Upper floors", classification=nrm)
    _tidy(f, s)
    return f, [slab.id()]


def n_project_two_systems(base, key):            # N-7.3b
    f, s = fresh(base, key)
    api.classification.add_classification(f, classification="NRM1")
    _tidy(f, s)
    return f, [f.by_type("IfcProject")[0].id()]


def n_two_groups(base, key):                     # N-7.4
    f, s = fresh(base, key)
    for name in ("Fire compartment 1", "Phase 2 works"):
        g = rooted(f, "IfcGroup", s["target"], Name=name)
        rooted(f, "IfcRelAssignsToGroup", s["target"], RelatedObjects=[s["target"]], RelatingGroup=g)
    return f, [s["target"].id()]


def n_storeys_two_buildings(base, key):          # N-3.8
    f, s = fresh(base, key)
    b2 = root.create_entity(f, ifc_class="IfcBuilding", name="Building B")
    m = np.eye(4); m[0][3] = far(f) * 2
    b2.ObjectPlacement = absolute_placement(f, m)
    rooted(f, "IfcRelAggregates", b2, RelatingObject=s["site"], RelatedObjects=[b2])
    st = root.create_entity(f, ifc_class="IfcBuildingStorey", name="Level 0")
    st.Elevation = s["storeys"][0].Elevation
    st.ObjectPlacement = f.create_entity("IfcLocalPlacement", PlacementRelTo=b2.ObjectPlacement,
                                         RelativePlacement=I.make_axis(f, (0.0, 0.0, 0.0)))
    rooted(f, "IfcRelAggregates", st, RelatingObject=b2, RelatedObjects=[st])
    _tidy(f, s)
    return f, [s["storeys"][0].id(), st.id()]


def _two_types(f):
    wt = next(t for t in f.by_type("IfcWallType"))
    st = next(t for t in f.by_type("IfcSlabType"))
    return wt, st


def type_sets_copied(base, key):                 # P-6.7, N-6.7a
    f, s = fresh(base, key)
    types = _two_types(f)
    for t in types:   # one separate set entity per type, identical content
        add_pset_raw(f, [t], "Pset_ManufacturerTypeInformation", {"Manufacturer": "ACME", "ModelLabel": "Std"},
                     attach_to_type=True)
    return f, [t.id() for t in types]


def type_set_shared(base, key):                  # N-6.7b
    f, s = fresh(base, key)
    types = list(_two_types(f))
    add_pset_raw(f, types, "Pset_ManufacturerTypeInformation", {"Manufacturer": "ACME", "ModelLabel": "Std"},
                 attach_to_type=True)          # one set entity in both types' HasPropertySets
    return f, [t.id() for t in types]


def type_set_only(base, key):                    # N-6.6b
    f, s = fresh(base, key)
    add_pset_raw(f, [s["type"]], "Pset_ManufacturerTypeInformation", {"Manufacturer": "ACME"}, attach_to_type=True)
    return f, [s["target"].id()]


def _mm(f):
    import ifcopenshell.util.unit as uu
    return 1.0 / (uu.calculate_unit_scale(f) * 1000.0)         # model units per mm


def offset_copy(dx_mm, semantic=False):
    """Copy of the target moved dx_mm along X. semantic=False: one extra
    property value, so it is neither identical nor semantically equal (3.2 territory).
    semantic=True: one property under a synonym name (3.4 territory)."""
    def b(base, key):
        f, s = fresh(base, key)
        t = s["target"]
        if semantic:
            n = full_copy(f, t, dx=dx_mm * _mm(f))
            add_pset_raw(f, [t], "Bench_Sem", {"FireRating": "EI60"})
            add_pset_raw(f, [n], "Bench_Sem", {"fire_rating": "EI60"})
        else:
            n = full_copy(f, t, name_suffix=" (2)", dx=dx_mm * _mm(f))
            add_pset_raw(f, [n], "Bench_Status", {"Status": "Revised"})
        tidy_owner_history(f, {oh_of(f, t).id()}, t)
        return f, [t.id(), n.id()]
    return b


def storey_offset(dz_mm):                        # N-3.8m
    def b(base, key):
        f, s = fresh(base, key)
        src = s["storeys"][0]
        st = root.create_entity(f, ifc_class="IfcBuildingStorey", name="Mezzanine")
        st.Elevation = (src.Elevation or 0.0) + dz_mm * _mm(f)
        m = world_matrix(src).copy(); m[2][3] += dz_mm * _mm(f)
        st.ObjectPlacement = absolute_placement(f, m)
        rooted(f, "IfcRelAggregates", st, RelatingObject=s["building"], RelatedObjects=[st])
        _tidy(f, s)
        return f, [src.id(), st.id()]
    return b


def placement_offset(dx_mm):                     # N-8.4m
    def b(base, key):
        f, s = fresh(base, key)
        s["other"].ObjectPlacement = _relative_copy(f, s["target"], dx_mm=dx_mm)
        return f, [s["target"].id(), s["other"].id()]
    return b


def ports_on_two_pipes(base, key):               # N-8.4p
    """Two pipes joined at one point; each port is placed relative to its own
    pipe, as IFC requires, so both ports share a world position."""
    f, s = fresh(base, key)
    t = s["target"]
    m = world_matrix(t).copy(); m[0][3] += 6000 * _mm(f)
    ports = []
    for i, dx in enumerate((-500, 500)):
        pipe = root.create_entity(f, ifc_class="IfcPipeSegment", name=f"Pipe {i + 1}")
        pm = m.copy(); pm[0][3] += dx * _mm(f)
        pipe.ObjectPlacement = absolute_placement(f, pm)
        contain(f, pipe, s["storey"])
        port = root.create_entity(f, ifc_class="IfcDistributionPort", name="Port")
        port.ObjectPlacement = f.create_entity("IfcLocalPlacement", PlacementRelTo=pipe.ObjectPlacement,
            RelativePlacement=I.make_axis(f, (-dx * _mm(f), 0.0, 0.0)))
        rooted(f, "IfcRelNests", pipe, RelatingObject=pipe, RelatedObjects=[port])
        ports.append(port)
    rooted(f, "IfcRelConnectsPorts", t, RelatingPort=ports[0], RelatedPort=ports[1])
    _tidy(f, s)
    return f, [p.id() for p in ports]


def door_in_opening(base, key):                  # N-8.4d
    """Opening placed relative to the wall, door relative to the opening at
    its origin: same world position, different parents."""
    f, s = fresh(base, key)
    w = s["target"]
    op = root.create_entity(f, ifc_class="IfcOpeningElement", name="Opening D01")
    op.ObjectPlacement = f.create_entity("IfcLocalPlacement", PlacementRelTo=w.ObjectPlacement,
                                         RelativePlacement=I.make_axis(f, (1000 * _mm(f), 0.0, 0.0)))
    door = root.create_entity(f, ifc_class="IfcDoor", name="D01")
    door.ObjectPlacement = f.create_entity("IfcLocalPlacement", PlacementRelTo=op.ObjectPlacement,
                                           RelativePlacement=I.make_axis(f, (0.0, 0.0, 0.0)))
    rooted(f, "IfcRelVoidsElement", w, RelatingBuildingElement=w, RelatedOpeningElement=op)
    rooted(f, "IfcRelFillsElement", w, RelatingOpeningElement=op, RelatedBuildingElement=door)
    contain(f, door, s["storey"])
    _tidy(f, s)
    return f, [op.id(), door.id()]


def contained_twice_same_storey(base, key):     # P-7.1r
    """Target listed twice in its own storey, through two relationships."""
    f, s = fresh(base, key)
    t = s["target"]
    rooted(f, "IfcRelContainedInSpatialStructure", t, RelatingStructure=s["storey"], RelatedElements=[t])
    return f, [t.id()]


def _shift_geometry(f, el, dx_mm):
    """Give `el` its own copy of its shape, moved dx_mm along X inside the
    representation (the placement stays where it is)."""
    pds = el.Representation
    reps = [copy_shared_aware(f, r, memo={}) for r in pds.Representations]
    el.Representation = f.create_entity("IfcProductDefinitionShape", Representations=reps)
    for r in reps:
        for it in r.Items:
            pos = getattr(it, "Position", None)
            if pos is not None and pos.is_a("IfcAxis2Placement3D"):
                c = list(pos.Location.Coordinates) + [0.0] * (3 - len(pos.Location.Coordinates))
                c[0] += dx_mm * _mm(f)
                it.Position = f.create_entity("IfcAxis2Placement3D",
                    Location=f.create_entity("IfcCartesianPoint", Coordinates=tuple(float(x) for x in c)),
                    Axis=pos.Axis, RefDirection=pos.RefDirection)


def geometry_elsewhere(semantic):                # N-3.2g, N-3.4g
    """A copy whose placement equals the target's but whose geometry sits
    5 m away (the geometry carries the position)."""
    def b(base, key):
        f, s = fresh(base, key)
        t = s["target"]
        if semantic:
            n = full_copy(f, t)
            add_pset_raw(f, [t], "Bench_Sem", {"FireRating": "EI60"})
            add_pset_raw(f, [n], "Bench_Sem", {"fire_rating": "EI60"})
        else:
            n = full_copy(f, t, name_suffix=" (2)")
            add_pset_raw(f, [n], "Bench_Status", {"Status": "Revised"})
        _shift_geometry(f, n, 5000)
        tidy_owner_history(f, {oh_of(f, t).id()}, t)
        return f, [t.id(), n.id()]
    return b


def semantic_copy_shared_placement(base, key):   # P-3.4s
    """A semantically equal copy that shares the target's placement entity."""
    f, s = fresh(base, key)
    t = s["target"]
    n = full_copy(f, t)
    old = n.ObjectPlacement
    n.ObjectPlacement = t.ObjectPlacement
    add_pset_raw(f, [t], "Bench_Sem", {"FireRating": "EI60"})
    add_pset_raw(f, [n], "Bench_Sem", {"fire_rating": "EI60"})
    if old is not None and old != t.ObjectPlacement and not f.get_inverse(old):
        import ifcopenshell.util.element as _ue
        _ue.remove_deep2(f, old)
    tidy_owner_history(f, {oh_of(f, t).id()}, t)
    return f, [t.id(), n.id()]


def concentric_smaller(base, key):               # N-3.2c
    """A second column centred on the first, half its width (a nested part of a
    different size), with one different property value."""
    f, s = fresh(base, key)
    col = next(e for e in f.by_type("IfcColumn"))
    n = full_copy(f, col, name_suffix=" (inner)")
    add_pset_raw(f, [n], "Bench_Status", {"Status": "Inner"})
    reps = [copy_shared_aware(f, r, memo={}) for r in n.Representation.Representations]
    n.Representation = f.create_entity("IfcProductDefinitionShape", Representations=reps)
    for r in reps:
        for it in r.Items:
            prof = getattr(it, "SweptArea", None)
            if prof is not None and prof.is_a("IfcRectangleProfileDef"):
                it.SweptArea = f.create_entity("IfcRectangleProfileDef", ProfileType="AREA",
                                               Position=prof.Position, XDim=prof.XDim / 2, YDim=prof.YDim / 2)
    tidy_owner_history(f, {oh_of(f, col).id()}, col)
    return f, [col.id(), n.id()]


def _styled_material(f, name, rgb):
    """An IfcMaterial with a surface colour, as exporters write material styles."""
    ctx = next(c for c in f.by_type("IfcGeometricRepresentationContext") if not c.is_a("IfcGeometricRepresentationSubContext"))
    mat = f.create_entity("IfcMaterial", Name=name)
    colour = f.create_entity("IfcColourRgb", None, *rgb)
    style = f.create_entity("IfcSurfaceStyle", Name=name, Side="BOTH",
                            Styles=[f.create_entity("IfcSurfaceStyleRendering", SurfaceColour=colour, ReflectanceMethod="NOTDEFINED")])
    styles = [f.create_entity("IfcPresentationStyleAssignment", Styles=[style])] if f.schema == "IFC2X3" else [style]
    item = f.create_entity("IfcStyledItem", Item=None, Styles=styles)
    srep = f.create_entity("IfcStyledRepresentation", ContextOfItems=ctx, RepresentationIdentifier="Style",
                           RepresentationType="Material", Items=[item])
    f.create_entity("IfcMaterialDefinitionRepresentation", Representations=[srep], RepresentedMaterial=mat)
    return mat


def _set_material(f, objs, mat):
    for r in list(f.by_type("IfcRelAssociatesMaterial")):
        left = [o for o in r.RelatedObjects if o not in objs]
        if len(left) != len(r.RelatedObjects):
            if left:
                r.RelatedObjects = left
            else:
                f.remove(r)
    rooted(f, "IfcRelAssociatesMaterial", objs[0], RelatedObjects=list(objs), RelatingMaterial=mat)


def _drop_item_styles(f, els):
    """Remove styles assigned to the geometry items of `els`, so that their colour
    comes from their material, as in many exports."""
    for el in els:
        for rep in el.Representation.Representations:
            items = list(rep.Items)
            for it in list(items):
                if it.is_a("IfcMappedItem"):
                    items += list(it.MappingSource.MappedRepresentation.Items)
            for it in items:
                for inv in list(f.get_inverse(it)):
                    if inv.is_a("IfcStyledItem"):
                        f.remove(inv)


def unnamed_psets(base, key):                     # N-6.1u
    """IfcRoot.Name is optional: an element with two property sets that have no
    name and different content, and a type with an unnamed set."""
    f, s = fresh(base, key)
    w = s["target"]
    add_pset_raw(f, [w], None, {"Note": "first"})
    add_pset_raw(f, [w], None, {"Remark": "second"})
    import ifcopenshell.util.element as ue
    t = ue.get_type(w)
    if t is None:
        t = rooted(f, "IfcWallType", w, Name="Unnamed-set type", PredefinedType="STANDARD")
        rooted(f, "IfcRelDefinesByType", w, RelatedObjects=[w], RelatingType=t)
    add_pset_raw(f, [t], None, {"Origin": "type"}, attach_to_type=True)
    tidy_owner_history(f, {oh_of(f, w).id()}, w)
    return f, [w.id()]


def same_geometry_other_material(base, key):      # N-8.1m
    """Two walls with identical geometry but materials of different colours:
    sharing their geometry would change how one of them looks."""
    f, s = fresh(base, key)
    w = s["target"]
    n = full_copy(f, w, name_suffix=" (other material)", dx=3000)
    import ifcopenshell.util.element as ue
    usage = ue.get_material(w)
    thick = sum(l.LayerThickness for l in usage.ForLayerSet.MaterialLayers) if usage is not None and usage.is_a("IfcMaterialLayerSetUsage") else 200.0
    for el, name, rgb in ((w, "Red finish", (0.8, 0.1, 0.1)), (n, "Blue finish", (0.1, 0.2, 0.8))):
        layer = f.create_entity("IfcMaterialLayer", Material=_styled_material(f, name, rgb), LayerThickness=thick)
        lset = f.create_entity("IfcMaterialLayerSet", MaterialLayers=[layer], LayerSetName=name)
        _set_material(f, [el], f.create_entity("IfcMaterialLayerSetUsage", ForLayerSet=lset, LayerSetDirection="AXIS2",
                                               DirectionSense="POSITIVE", OffsetFromReferenceLine=0.0))
    _drop_item_styles(f, [w, n])
    tidy_owner_history(f, {oh_of(f, w).id()}, w)
    return f, [w.id(), n.id()]


def same_map_other_material(base, key):           # N-8.3m
    """Two wall types whose representation maps are identical but whose
    materials have different colours, each used by one wall."""
    f, s = fresh(base, key)
    w = s["target"]
    n = full_copy(f, w, name_suffix=" (other type)", dx=3000)
    origin = f.create_entity("IfcCartesianPoint", Coordinates=(0.0, 0.0, 0.0))
    op = f.create_entity("IfcCartesianTransformationOperator3D", LocalOrigin=origin)
    body = next(r for r in w.Representation.Representations if r.RepresentationIdentifier == "Body")
    for r in list(f.by_type("IfcRelDefinesByType")):         # the walls get their own types here
        left = [o for o in r.RelatedObjects if o not in (w, n)]
        if len(left) != len(r.RelatedObjects):
            if left:
                r.RelatedObjects = left
            else:
                f.remove(r)
    for el, name, rgb in ((w, "Type A", (0.8, 0.1, 0.1)), (n, "Type B", (0.1, 0.2, 0.8))):
        rep = copy_shared_aware(f, body, memo={})
        m = f.create_entity("IfcRepresentationMap", MappingOrigin=f.create_entity("IfcAxis2Placement3D", Location=origin),
                            MappedRepresentation=rep)
        t = rooted(f, "IfcWallType", w, Name=name, PredefinedType="STANDARD", RepresentationMaps=[m])
        rooted(f, "IfcRelDefinesByType", w, RelatedObjects=[el], RelatingType=t)
        el.Representation = f.create_entity("IfcProductDefinitionShape", Representations=[
            f.create_entity("IfcShapeRepresentation", ContextOfItems=body.ContextOfItems, RepresentationIdentifier="Body",
                            RepresentationType="MappedRepresentation",
                            Items=[f.create_entity("IfcMappedItem", MappingSource=m, MappingTarget=op)])])
        mat = _styled_material(f, name + " finish", rgb)
        _set_material(f, [t, el], mat)
    _drop_item_styles(f, [w, n])
    tidy_owner_history(f, {oh_of(f, w).id()}, w)
    return f, [w.id(), n.id()]


def same_map_other_item_style(base, key):          # N-8.3s
    """Two wall types whose representation maps have identical shapes but whose
    items carry different colours (styles assigned to the items)."""
    f, s = fresh(base, key)
    w = s["target"]
    n = full_copy(f, w, name_suffix=" (other style)", dx=3000)
    for r in list(f.by_type("IfcRelDefinesByType")):
        left = [o for o in r.RelatedObjects if o not in (w, n)]
        if len(left) != len(r.RelatedObjects):
            if left:
                r.RelatedObjects = left
            else:
                f.remove(r)
    origin = f.create_entity("IfcCartesianPoint", Coordinates=(0.0, 0.0, 0.0))
    op = f.create_entity("IfcCartesianTransformationOperator3D", LocalOrigin=origin)
    body = next(r for r in w.Representation.Representations if r.RepresentationIdentifier == "Body")
    _drop_item_styles(f, [w, n])
    for el, name, rgb in ((w, "Type A", (0.8, 0.1, 0.1)), (n, "Type B", (0.1, 0.2, 0.8))):
        rep = copy_shared_aware(f, body, memo={})
        colour = f.create_entity("IfcColourRgb", None, *rgb)
        style = f.create_entity("IfcSurfaceStyle", Name=name, Side="BOTH",
                                Styles=[f.create_entity("IfcSurfaceStyleRendering", SurfaceColour=colour, ReflectanceMethod="NOTDEFINED")])
        for it in rep.Items:
            f.create_entity("IfcStyledItem", Item=it, Styles=[style])
        m = f.create_entity("IfcRepresentationMap", MappingOrigin=f.create_entity("IfcAxis2Placement3D", Location=origin),
                            MappedRepresentation=rep)
        t = rooted(f, "IfcWallType", w, Name=name, PredefinedType="STANDARD", RepresentationMaps=[m])
        rooted(f, "IfcRelDefinesByType", w, RelatedObjects=[el], RelatingType=t)
        el.Representation = f.create_entity("IfcProductDefinitionShape", Representations=[
            f.create_entity("IfcShapeRepresentation", ContextOfItems=body.ContextOfItems, RepresentationIdentifier="Body",
                            RepresentationType="MappedRepresentation",
                            Items=[f.create_entity("IfcMappedItem", MappingSource=m, MappingTarget=op)])])
    tidy_owner_history(f, {oh_of(f, w).id()}, w)
    return f, [w.id(), n.id()]


def copy_and_far_twin(base, key):                # R-04
    """An exact copy at the target's place (3.1) and a third element 100 m
    away with the same geometry: the 8.1 group is only partly explained by
    3.1, so it is split and the far pair stays primary (D-03)."""
    f, s = fresh(base, key)
    t = s["target"]
    c = full_copy(f, t)
    farc = full_copy(f, t, name_suffix=" (far)", dx=far(f))
    tidy_owner_history(f, {oh_of(f, t).id()}, t)
    return f, [t.id(), farc.id()]


def connected_ports(coupling=False):           # N-3.1p, N-3.1q
    """Two pipes joined at one point (two ports, one connection) or, with
    coupling=True, two pipes joined through a zero-length coupling (four
    ports at one point, two connections)."""
    def b(base, key):
        f, s = fresh(base, key)
        t = s["target"]
        m = world_matrix(t).copy(); m[0][3] += 6000 * _mm(f)
        def element(cls, name, dx):
            e = root.create_entity(f, ifc_class=cls, name=name)
            em = m.copy(); em[0][3] += dx * _mm(f)
            e.ObjectPlacement = absolute_placement(f, em)
            contain(f, e, s["storey"])
            return e
        def port(owner):
            p = root.create_entity(f, ifc_class="IfcDistributionPort", name="Port")
            p.ObjectPlacement = absolute_placement(f, m)       # every port at the joint
            rooted(f, "IfcRelNests", owner, RelatingObject=owner, RelatedObjects=[p])
            return p
        pipe1, pipe2 = element("IfcPipeSegment", "Pipe 1", -500), element("IfcPipeSegment", "Pipe 2", 500)
        p1, p2 = port(pipe1), port(pipe2)
        ports = [p1, p2]
        if coupling:
            c = element("IfcPipeFitting", "Coupling", 0)
            c1, c2 = port(c), port(c)
            rooted(f, "IfcRelConnectsPorts", t, RelatingPort=p1, RelatedPort=c1)
            rooted(f, "IfcRelConnectsPorts", t, RelatingPort=c2, RelatedPort=p2)
            ports += [c1, c2]
        else:
            rooted(f, "IfcRelConnectsPorts", t, RelatingPort=p1, RelatedPort=p2)
        _tidy(f, s)
        return f, [p.id() for p in ports]
    return b


def folder_spatial_only(base, key, d):           # N-3.5s
    """Two discipline files sharing site, building and storey; their
    elements are 5 m apart, so only the spatial structure coincides."""
    files, ents = folder_offset_other_file(5000)(base, key, d)
    return files, []


def folder_shared_spatial_guids(base, key, d):   # N-2.2s
    """Second discipline file that keeps the GlobalIds of project, site,
    building, storey and their aggregation and containment relationships
    (as federating exporters do); its element is new and 5 m away."""
    I._RNG.seed(f"fixture:{key}")
    shutil.copy(base, os.path.join(d, "a_base.ifc"))
    f2 = ifcopenshell.open(base)
    t = pick(f2)["target"]
    tid = t.id()
    for eid in sorted(e.id() for e in f2.by_type("IfcElement")):
        if eid != tid:
            try:
                root.remove_product(f2, product=f2.by_id(eid))
            except RuntimeError:
                pass
    keep = ("IfcProject", "IfcSite", "IfcBuilding", "IfcBuildingStorey", "IfcRelAggregates",
            "IfcRelContainedInSpatialStructure")
    for e in f2.by_type("IfcRoot"):
        if not any(e.is_a(k) for k in keep):
            e.GlobalId = new_guid()
    t.ObjectPlacement = offset_placement(f2, t, 5000 * _mm(f2))
    tidy_to_base_oh(f2)
    return [("a_base.ifc", None), ("b_second.ifc", f2)], []


def folder_geometry_elsewhere(base, key, d):    # N-3.5g
    """Second discipline file with the same element class at the same
    placement, but its geometry 5 m away (D-10 for 3.5)."""
    I._RNG.seed(f"fixture:{key}")
    shutil.copy(base, os.path.join(d, "a_base.ifc"))
    f2, t2 = reduced_copy(base, keep_guid=None, move=False, conflict=False, keep_guid_value=False)
    _shift_geometry(f2, t2, 5000)
    tidy_to_base_oh(f2)
    t = pick(ifcopenshell.open(base))["target"]
    return [("a_base.ifc", None), ("b_second.ifc", f2)], [t.GlobalId, t2.GlobalId]


def folder_ports_across_files(base, key, d):     # N-3.5p
    """A pipe in each of two discipline files, each with a port at the same
    point: the interface between the two models (as D-06)."""
    I._RNG.seed(f"fixture:{key}")
    files, gids = [], []
    for name, dx in (("a_heating.ifc", -500), ("b_plumbing.ifc", 500)):
        f = ifcopenshell.open(base)
        st = pick(f)["storey"]
        t = pick(f)["target"]
        m = world_matrix(t).copy(); m[0][3] += 6000 * _mm(f)
        pipe = root.create_entity(f, ifc_class="IfcPipeSegment", name="Pipe")
        pm = m.copy(); pm[0][3] += dx * _mm(f)
        pipe.ObjectPlacement = absolute_placement(f, pm)
        contain(f, pipe, st)
        port = root.create_entity(f, ifc_class="IfcDistributionPort", name="Port")
        port.ObjectPlacement = absolute_placement(f, m)
        rooted(f, "IfcRelNests", pipe, RelatingObject=pipe, RelatedObjects=[port])
        if name.startswith("b_"):
            for e in f.by_type("IfcRoot"):
                e.GlobalId = new_guid()
        tidy_to_base_oh(f)                     # one fixed owner history: reproducible
        files.append((name, f)); gids.append(port.GlobalId)
    return files, gids


def folder_at_origin(base, key, d):              # N-3.5z
    """The same class of element placed at the model origin in both files
    (geometry carries the position)."""
    I._RNG.seed(f"fixture:{key}")
    f1 = ifcopenshell.open(base)
    t1 = pick(f1)["target"]
    t1.ObjectPlacement = absolute_placement(f1, np.eye(4))
    f2, t2 = reduced_copy(base, keep_guid=None, move=False, conflict=False, keep_guid_value=False)
    t2.ObjectPlacement = absolute_placement(f2, np.eye(4))
    _shift_geometry(f2, t2, 5000)     # the geometry carries the position, 5 m apart
    tidy_to_base_oh(f2)
    return [("a_base.ifc", f1), ("b_second.ifc", f2)], [t1.GlobalId, t2.GlobalId]


def folder_offset_other_file(dx_mm):             # N-3.5m
    def b(base, key, d):
        I._RNG.seed(f"fixture:{key}")
        shutil.copy(base, os.path.join(d, "a_base.ifc"))
        f2, t2 = reduced_copy(base, keep_guid=None, move=False, conflict=False, keep_guid_value=False)
        t2.ObjectPlacement = offset_placement(f2, t2, dx_mm * _mm(f2))
        tidy_to_base_oh(f2)
        t = pick(ifcopenshell.open(base))["target"]
        return [("a_base.ifc", None), ("b_second.ifc", f2)], [t.GlobalId, t2.GlobalId]
    return b


def _furniture(f, s, name, placement):
    e = root.create_entity(f, ifc_class="IfcFurniture", name=name)
    e.ObjectPlacement = placement
    contain(f, e, s["storey"])
    return e


def _relative_copy(f, t, rotate_deg=0.0, dx_mm=0.0):
    """A new placement under the target's parent with the target's relative
    transform, optionally rotated about Z or shifted along X."""
    lp = t.ObjectPlacement
    rel = lp.RelativePlacement
    loc = list(rel.Location.Coordinates) + [0.0] * (3 - len(rel.Location.Coordinates))
    loc[0] += dx_mm * _mm(f)
    a = np.radians(rotate_deg)
    ref = f.create_entity("IfcDirection", DirectionRatios=(float(np.cos(a)), float(np.sin(a)), 0.0))
    axis = f.create_entity("IfcDirection", DirectionRatios=(0.0, 0.0, 1.0))
    ap = f.create_entity("IfcAxis2Placement3D", Location=f.create_entity("IfcCartesianPoint", Coordinates=tuple(float(c) for c in loc)),
                         Axis=axis, RefDirection=ref)
    return f.create_entity("IfcLocalPlacement", PlacementRelTo=lp.PlacementRelTo, RelativePlacement=ap)


def placement_group(base, key):                  # P-8.4n
    """Eight elements with their own placements, all under one parent with
    one relative transform."""
    f, s = fresh(base, key)
    t = s["target"]
    els = [_furniture(f, s, f"Unit {i + 1}", _relative_copy(f, t)) for i in range(7)]
    _tidy(f, s)
    return f, [t.id()] + [e.id() for e in els]


def rotated_neighbour(base, key):                # N-8.4r
    """Two elements under one parent: one with the target's relative
    transform, one rotated 2 degrees about Z."""
    f, s = fresh(base, key)
    t = s["target"]
    t.ObjectPlacement = _relative_copy(f, t)          # normalised axes, same transform
    e = _furniture(f, s, "Rotated unit", _relative_copy(f, t, rotate_deg=2.0))
    _tidy(f, s)
    return f, [t.id(), e.id()]


def n_clean(base, key):                         # N-0
    f, s = fresh(base, key)
    return f, []


def n_base_origin(base, key):                    # N-8.4
    f, s = fresh(base, key)
    return f, [s["site"].id(), s["building"].id(), s["storeys"][0].id()]


def n_shared_placement(base, key):               # N-8.4s
    f, s = fresh(base, key)
    s["other"].ObjectPlacement = s["target"].ObjectPlacement
    return f, [s["target"].id(), s["other"].id()]


def n_oh_dates_differ(base, key):                # N-9.1
    f, s = fresh(base, key)
    oh = oh_of(f, s["target"])
    info = oh.get_info(include_identifier=False, recursive=False); info.pop("type")
    info.update(LastModifiedDate=TS + 86400, ChangeAction="MODIFIED")
    n = f.create_entity("IfcOwnerHistory", **info)
    s["target"].OwnerHistory = n
    return f, []


def n_layers_reordered(base, key):               # N-9.2
    f, s = fresh(base, key)
    src = next(e for e in f.by_type("IfcMaterialLayerSet") if e.LayerSetName == "Ext wall 300")
    layers = [f.create_entity("IfcMaterialLayer", Material=l.Material, LayerThickness=l.LayerThickness)
              for l in reversed(src.MaterialLayers)]
    n = f.create_entity("IfcMaterialLayerSet", MaterialLayers=layers, LayerSetName="Ext wall 300")
    return f, [src.id(), n.id()]


def _tidy(f, s):
    tidy_owner_history(f, {oh_of(f, s["target"]).id()}, s["target"])


# ─── folder builders: write files into dir, return entity refs ───────────────
def tidy_to_base_oh(f):
    """Edits through the API stamp new OwnerHistories with the current time;
    point everything back at the base history so rebuilds are identical."""
    keep = sorted((o for o in f.by_type("IfcOwnerHistory") if o.CreationDate == TS and o.ChangeAction == "NOCHANGE"),
                  key=lambda o: o.id())[0]
    for e in f.by_type("IfcRoot"):
        if getattr(e, "OwnerHistory", None) is not None and e.OwnerHistory != keep:
            e.OwnerHistory = keep
    for o in list(f.by_type("IfcOwnerHistory")):
        if o != keep and not f.get_inverse(o):
            f.remove(o)


def folder_reduced(move, conflict, keep_guid):
    def b(base, key, d):
        I._RNG.seed(f"fixture:{key}")
        shutil.copy(base, os.path.join(d, "a_base.ifc"))
        f2, t2 = reduced_copy(base, keep_guid=None, move=move, conflict=conflict, keep_guid_value=keep_guid)
        tidy_to_base_oh(f2)
        t = pick(ifcopenshell.open(base))["target"]
        return [("a_base.ifc", None), ("b_second.ifc", f2)], [t.GlobalId, t2.GlobalId]
    return b


def folder_disjoint(base, key, d):               # N-2.2
    I._RNG.seed(f"fixture:{key}")
    shutil.copy(base, os.path.join(d, "a_base.ifc"))
    f2, t2 = reduced_copy(base, keep_guid=None, move=True, conflict=False, keep_guid_value=False)
    tidy_to_base_oh(f2)
    return [("a_base.ifc", None), ("b_second.ifc", f2)], []


def folder_other_class(base, key, d):            # N-3.5
    I._RNG.seed(f"fixture:{key}")
    shutil.copy(base, os.path.join(d, "a_base.ifc"))
    f2, t2 = reduced_copy(base, keep_guid=None, move=False, conflict=False, keep_guid_value=False)
    beam = root.reassign_class(f2, product=t2, ifc_class="IfcBeam")
    for bt in f2.by_type("IfcBeamType"):
        bt.PredefinedType = "BEAM"
    tidy_to_base_oh(f2)
    t = pick(ifcopenshell.open(base))["target"]
    return [("a_base.ifc", None), ("b_second.ifc", f2)], [t.GlobalId, beam.GlobalId]


def folder_copy(new_header):
    def b(base, key, d):
        shutil.copy(base, os.path.join(d, "a_base.ifc"))
        f2 = ifcopenshell.open(base) if new_header else None
        return [("a_base.ifc", None), ("b_copy.ifc", f2 if new_header else "bytecopy")], []
    return b


# ─── test table ──────────────────────────────────────────────────────────────
SEV = {"DUP_GUID": "CRITICAL-SCHEMA", "CROSS_FILE_GUID": "CRITICAL-SCHEMA", "DUP_ELEMENT": "CRITICAL-QTO",
       "OVERLAP_ELEMENT": "WARNING-QTO", "REDUNDANT_PROXY": "WARNING-INTEROP", "SEMANTIC_DUP": "CRITICAL-QTO",
       "CROSS_DISCIPLINE_OVERLAP": "WARNING-INTEROP", "SUPERSEDED_ELEMENT": "CRITICAL-QTO", "PHASE_CONFLICT": "INFO-QTO",
       "DUP_TYPE": "WARNING-INTEROP", "NEAR_DUP_TYPE": "WARNING-INTEROP", "ORPHAN_TYPE": "INFO-BLOAT",
       "MISCLASS_PROXY": "WARNING-INTEROP", "HIGH_PROXY_RATIO": "WARNING-INTEROP", "DUP_PSET_ON_ELEMENT": "WARNING-SOFTWARE",
       "CONTRADICTORY_PROPS": "CRITICAL-INTEROP", "SHARED_PSET": "INFO-LOW-BLOAT", "SHARED_PSET_STRUCTURAL": "INFO-LOW-BLOAT",
       "SHARED_PSET_ACCIDENTAL": "INFO-INTEROP", "DUP_QSET_ON_ELEMENT": "WARNING-SOFTWARE", "SYNONYM_PROPS": "INFO-INTEROP",
       "SYNONYM_CONFLICT": "WARNING-INTEROP", "REDUNDANT_INSTANCE_PSET": "INFO-BLOAT", "DUP_GEOMETRY": "INFO-BLOAT",
       "DUP_REP_CONTEXT": "WARNING-SOFTWARE", "DUP_MAPPED_ITEM": "INFO-BLOAT", "DUP_SPATIAL_CONTAINMENT": "WARNING-SOFTWARE",
       "DUP_MATERIAL_ASSOC": "WARNING-SOFTWARE", "DUP_CLASSIFICATION": "WARNING-INTEROP", "DUP_GROUP_ASSIGN": "WARNING-SOFTWARE",
       "DUP_STOREY": "WARNING-SOFTWARE", "DUP_BUILDING": "WARNING-SOFTWARE", "DUP_AGGREGATION": "WARNING-INTEROP",
       "PARALLEL_DECOMPOSITION": "INFO-SCHEMA", "DUP_PLACEMENT": "INFO-BLOAT",
       "DUP_FILE": "WARNING-QTO", "DUP_OWNER_HISTORY": "INFO-BLOAT", "DUP_MATERIAL_SET": "INFO-BLOAT"}
SHARED = ["SHARED_PSET", "SHARED_PSET_STRUCTURAL", "SHARED_PSET_ACCIDENTAL"]

POS = [("P-2.1", "DUP_GUID", "Two elements in one file share a GlobalId"),
       ("P-3.1", "DUP_ELEMENT", "Exact copy of an element at the same place"),
       ("P-3.2", "OVERLAP_ELEMENT", "Copy at the same place with a different property value"),
       ("P-3.3", "REDUNDANT_PROXY", "Proxy reusing a typed element's placement and geometry"),
       ("P-3.4", "SEMANTIC_DUP", "Co-located copy with one property under a synonym name"),
       ("P-3.6", "SUPERSEDED_ELEMENT", "Co-located copy dated 400 days later"),
       ("P-3.7", "PHASE_CONFLICT", "Phase Demolished set on an element in the model"),
       ("P-5.1", "DUP_TYPE", "Type copied completely; one instance moved to the copy"),
       ("P-5.2", "NEAR_DUP_TYPE", "Type copied with the same name and properties, different Description"),
       ("P-5.3", "ORPHAN_TYPE", "Type with no instances"),
       ("P-4.1", "MISCLASS_PROXY", "Proxy named 'Door D99'"),
       ("P-4.2", "HIGH_PROXY_RATIO", "Plain proxies above 25% of products"),
       ("P-6.1", "DUP_PSET_ON_ELEMENT", "Same property set attached twice, same values"),
       ("P-6.2", "CONTRADICTORY_PROPS", "Same property set attached twice, one value differs"),
       ("P-6.3a", "SHARED_PSET", "Identical Revit system set on two elements"),
       ("P-6.3b", "SHARED_PSET_STRUCTURAL", "Identical set on two instances of one type"),
       ("P-6.3c", "SHARED_PSET_ACCIDENTAL", "Identical set on two elements of different types"),
       ("P-6.4", "DUP_QSET_ON_ELEMENT", "Same quantity set attached twice"),
       ("P-6.5a", "SYNONYM_PROPS", "FireRating and fire_rating with the same value"),
       ("P-6.5b", "SYNONYM_CONFLICT", "FireRating and fire_rating with different values"),
       ("P-6.6", "REDUNDANT_INSTANCE_PSET", "Instance set repeating every value of its type set"),
       ("P-8.1", "DUP_GEOMETRY", "Copy 100 m away with its own identical representation"),
       ("P-8.2", "DUP_REP_CONTEXT", "Second 'Body' representation on one element"),
       ("P-8.3", "DUP_MAPPED_ITEM", "Two RepresentationMaps with identical content, each used once"),
       ("P-7.1", "DUP_SPATIAL_CONTAINMENT", "Element contained in two storeys"),
       ("P-7.2", "DUP_MATERIAL_ASSOC", "Extra material association"),
       ("P-7.3", "DUP_CLASSIFICATION", "Same classification reference attached twice"),
       ("P-7.4", "DUP_GROUP_ASSIGN", "Element assigned to one group twice"),
       ("P-3.8a", "DUP_STOREY", "Second storey at the same elevation"),
       ("P-3.8b", "DUP_BUILDING", "Second building with the same name"),
       ("P-7.5", "DUP_AGGREGATION", "Storey aggregated into its building twice"),
       ("P-7.6", "PARALLEL_DECOMPOSITION", "Contained element also aggregated into an assembly"),
       ("P-8.4", "DUP_PLACEMENT", "Other element given its own placement with the same parent and relative transform"),
       ("P-9.1", "DUP_OWNER_HISTORY", "Identical OwnerHistory created and assigned"),
       ("P-9.2", "DUP_MATERIAL_SET", "Material layer set copied")]

TESTS = []
for tid, code, title in POS:
    TESTS.append(dict(test=tid, kind="Positive", title=title, require=[code], forbid=[], severity=SEV[code],
                      build=via_injection(code)))
# P-8.4 also checks that 7.5 is NOT raised (different chain, same matrix)
TESTS += [
    dict(test="P-2.2", kind="Positive", title="Second file shares one GlobalId; element 100 m away", require=["CROSS_FILE_GUID"],
         forbid=[], severity=SEV["CROSS_FILE_GUID"], folder=folder_reduced(True, False, True)),
    dict(test="P-3.5", kind="Positive", title="Same element at the same place in a second file, one conflicting value",
         require=["CROSS_DISCIPLINE_OVERLAP"], forbid=[], severity=SEV["CROSS_DISCIPLINE_OVERLAP"], folder=folder_reduced(False, True, False)),
    dict(test="P-1.1a", kind="Positive", title="Byte-identical copy of a file", require=["DUP_FILE"], forbid=[],
         severity=SEV["DUP_FILE"], folder=folder_copy(False)),
    dict(test="P-1.1b", kind="Positive", title="Copy with the same data and a different header time stamp", require=["DUP_FILE"],
         forbid=[], severity=SEV["DUP_FILE"], folder=folder_copy(True)),
]
NEG = [
    ("N-3.1", ["DUP_ELEMENT"], "Same element 100 m away: repetition, not duplication", n_far_copy),
    ("N-3.2a", ["OVERLAP_ELEMENT"], "Door filling an opening in a wall", n_hosted_door),
    ("N-3.2b", ["OVERLAP_ELEMENT"], "Parts of one assembly sharing the assembly's origin", n_assembly_parts),
    ("N-3.3", ["REDUNDANT_PROXY"], "Proxy at a typed element's place with different geometry", n_proxy_other_geometry),
    ("N-3.4", ["SEMANTIC_DUP"], "Semantically equal elements at different places", n_far_copy),
    ("N-3.6", ["SUPERSEDED_ELEMENT"], "Co-located elements of different classes, a year apart", n_other_class_later),
    ("N-3.7", ["PHASE_CONFLICT"], "Phase Demolished = 'None'", n_phase_none),
    ("N-5.2", ["NEAR_DUP_TYPE"], "Wall type and slab type with the same name", n_same_name_other_class),
    ("N-4.1", ["MISCLASS_PROXY"], "Proxy 'Highlight marker' (contains 'light')", n_proxy_hint_inside_word),
    ("N-4.2", ["HIGH_PROXY_RATIO"], "Proxy share below 10%", n_low_proxy_share),
    ("N-6.1", ["DUP_PSET_ON_ELEMENT"], "Property set and quantity set with the same name", n_pset_and_qset_same_name),
    ("N-6.2", ["CONTRADICTORY_PROPS"], "Duplicated set with identical values", via_injection("DUP_PSET_ON_ELEMENT")),
    ("N-6.3", SHARED, "One property set entity shared by two elements", n_one_pset_many_objects),
    ("N-6.5", ["SYNONYM_PROPS", "SYNONYM_CONFLICT"], "Width and Height in one set", n_not_synonyms),
    ("N-6.6", ["REDUNDANT_INSTANCE_PSET"], "Instance set overriding a type value", n_instance_override),
    ("N-8.1a", ["DUP_GEOMETRY"], "Columns reusing one RepresentationMap via IfcMappedItem", n_mapped_reuse),
    ("N-8.1b", ["DUP_GEOMETRY"], "Surface-model geometry differing by one vertex", n_deep_geometry),
    ("N-8.2", ["DUP_REP_CONTEXT"], "Element with 'Body' and 'Axis' representations", n_body_and_axis),
    ("N-8.3", ["DUP_MAPPED_ITEM"], "Mapped items reusing one RepresentationMap", n_mapped_reuse),
    ("N-7.1", ["DUP_SPATIAL_CONTAINMENT"], "Column contained in one storey and referenced in another", n_referenced_column),
    ("N-7.2", ["DUP_MATERIAL_ASSOC"], "Type and instance each with one material association", n_type_and_instance_material),
    ("N-7.3a", ["DUP_CLASSIFICATION"], "Element classified in two systems", n_two_systems),
    ("N-7.3b", ["DUP_CLASSIFICATION"], "Project linked to the two systems it uses", n_project_two_systems),
    ("N-7.4", ["DUP_GROUP_ASSIGN"], "Element in two different groups", n_two_groups),
    ("N-3.8", ["DUP_STOREY"], "Storeys at the same elevation in different buildings", n_storeys_two_buildings),
    ("N-7.6", ["PARALLEL_DECOMPOSITION"], "Assembly contained; its parts aggregated only", n_assembly_parts),
    ("N-8.4", ["DUP_PLACEMENT"], "IFC2X3: co-located products with their own placements, as the schema requires", via_injection("COPIED_PLACEMENT")),
    ("N-9.1", ["DUP_OWNER_HISTORY"], "OwnerHistories differing only in dates", n_oh_dates_differ),
    ("N-9.2", ["DUP_MATERIAL_SET"], "Same layers in a different order", n_layers_reordered),
]
for tid, forbid, title, b in NEG:
    TESTS.append(dict(test=tid, kind="Negative", title=title, require=[], forbid=forbid, severity="", build=b))
TESTS += [
    dict(test="N-2.2", kind="Negative", title="Two files with no shared GlobalIds", require=[], forbid=["CROSS_FILE_GUID"],
         severity="", folder=folder_disjoint),
    dict(test="N-3.5", kind="Negative", title="Wall in one file, beam at the same place in another", require=[],
         forbid=["CROSS_DISCIPLINE_OVERLAP"], severity="", folder=folder_other_class),
]
PREC = [
    ("R-01", "DUP_ELEMENT", ["DUP_GEOMETRY", "DUP_PLACEMENT"] + SHARED, "Exact copy: 3.1 explains geometry, placement and set duplicates"),
    ("R-02", "SEMANTIC_DUP", ["OVERLAP_ELEMENT"], "Semantic duplicate: 3.4 explains the overlap"),
    ("R-03", "SUPERSEDED_ELEMENT", ["OVERLAP_ELEMENT"], "Superseded copy: 3.6 explains the overlap"),
    ("R-05", "DUP_ELEMENT", ["OVERLAP_ELEMENT"], "Exact copy is not also an overlap"),
    ("R-06", "DUP_TYPE", ["NEAR_DUP_TYPE"], "Identical types are not also near-duplicates"),
    ("R-07", "CONTRADICTORY_PROPS", ["DUP_PSET_ON_ELEMENT"], "6.2 refines 6.1"),
    ("R-08", "DUP_QSET_ON_ELEMENT", ["DUP_PSET_ON_ELEMENT"], "Duplicate quantity set counted once"),
    ("R-09", "DUP_STOREY", ["DUP_PLACEMENT", "SEMANTIC_DUP"], "Duplicate storey explains its placement and semantic duplicates"),
    ("R-10", "REDUNDANT_PROXY", ["MISCLASS_PROXY"], "Redundant proxy is not also misclassified"),
]
SRC = {"R-01": "DUP_ELEMENT", "R-02": "SEMANTIC_DUP", "R-03": "SUPERSEDED_ELEMENT", "R-05": "DUP_ELEMENT", "R-06": "DUP_TYPE",
       "R-07": "CONTRADICTORY_PROPS", "R-08": "DUP_QSET_ON_ELEMENT", "R-09": "DUP_STOREY",
       "R-10": "REDUNDANT_PROXY"}
for tid, req, forbid, title in PREC:
    TESTS.append(dict(test=tid, kind="Precedence", title=title, require=[req], forbid=forbid, severity="",
                      build=via_injection(SRC[tid])))
TESTS += [
    dict(test="R-11", kind="Precedence", title="Duplicate file explains its GlobalId conflicts and overlaps", require=["DUP_FILE"],
         forbid=["CROSS_FILE_GUID", "CROSS_DISCIPLINE_OVERLAP"], severity="", folder=folder_copy(False)),
    dict(test="R-12", kind="Precedence", title="Shared GlobalId at the same place: 2.2 explains the overlap",
         require=["CROSS_FILE_GUID"], forbid=["CROSS_DISCIPLINE_OVERLAP"], severity="", folder=folder_reduced(False, False, True)),
]


SCHEMA = {"N-8.4": "IFC2X3", "N-6.7a": "IFC2X3", "N-8.1m": "IFC2X3", "N-8.3m": "IFC2X3"}
INGR = {
    "P-2.1": ["wall", "slab"], "P-5.1": ["wall", "wall2"], "P-5.2": ["wall", "wall2"], "R-06": ["wall", "wall2"],
    "P-6.3a": ["wall", "slab"], "P-6.3b": ["wall", "wall2"], "P-6.3c": ["wall", "slab_typed"],
    "P-7.1": ["wall", "storey2"], "P-8.4": ["wall", "slab"],
    "N-3.6": ["wall", "slab"], "N-4.2": ["wall", "walls10"], "N-6.3": ["wall", "slab"], "N-7.1": ["column", "storey2"],
    "N-7.3a": ["wall", "slab", "classification"], "N-7.3b": ["wall", "classification"], "N-8.4": ["wall", "slab"], "N-8.4b": ["wall", "origin"],

    "N-0": ["wall", "wall2", "slab_typed", "column", "storey2", "classification"],
    "P-6.7": ["wall", "slab_typed"], "N-6.7a": ["wall", "slab_typed"], "N-6.7b": ["wall", "slab_typed"],
}
TESTS.append(dict(test="N-8.4b", kind="Negative", title="IFC4: site, building and storey at the origin, each relative to its parent (D-08)",
                  require=[], forbid=["DUP_PLACEMENT"], severity="", build=n_base_origin))
UNITS = {}
MORE_TESTS = [
    dict(test="P-3.2m", kind="Positive", title="Metres: copy with one different value at the same place", require=["OVERLAP_ELEMENT"],
         forbid=[], severity="WARNING-QTO", build=offset_copy(0), units="m"),
    dict(test="N-6.1u", kind="Negative", title="Property sets without a name on an element and on its type",
         require=[], forbid=["DUP_PSET_ON_ELEMENT", "SHARED_PSET", "SHARED_PSET_STRUCTURAL", "SHARED_PSET_ACCIDENTAL", "REDUNDANT_INSTANCE_PSET"],
         severity="", build=unnamed_psets),
    dict(test="N-8.1m", kind="Negative", title="Identical geometry on two walls whose materials have different colours",
         require=[], forbid=["DUP_ELEMENT", "OVERLAP_ELEMENT"], severity="", build=same_geometry_other_material),
    dict(test="N-8.3m", kind="Negative", title="Identical representation maps on two types whose materials have different colours",
         require=[], forbid=["DUP_TYPE", "DUP_ELEMENT"], severity="", build=same_map_other_material),
    dict(test="N-8.3s", kind="Negative", title="Identical representation maps whose items carry different colours",
         require=[], forbid=["DUP_TYPE", "DUP_ELEMENT"], severity="", build=same_map_other_item_style),
    dict(test="N-3.2m", kind="Negative", title="Metres: same kind of copy 0.5 m away", require=[], forbid=["OVERLAP_ELEMENT"],
         severity="", build=offset_copy(500), units="m"),
    dict(test="N-3.2ft", kind="Negative", title="Feet: same kind of copy 180 mm away", require=[], forbid=["OVERLAP_ELEMENT"],
         severity="", build=offset_copy(180), units="ft"),
    dict(test="N-3.4m", kind="Negative", title="Metres: semantically equal copy 5 m away", require=[], forbid=["SEMANTIC_DUP"],
         severity="", build=offset_copy(5000, semantic=True), units="m"),
    dict(test="N-3.5m", kind="Negative", title="Metres: same element class 5 m apart in two files", require=[],
         forbid=["CROSS_DISCIPLINE_OVERLAP"], severity="", folder=folder_offset_other_file(5000), units="m"),
    dict(test="N-3.8m", kind="Negative", title="Metres: storeys 0.4 m apart in one building", require=[], forbid=["DUP_STOREY"],
         severity="", build=storey_offset(400), units="m"),
    dict(test="N-8.4m", kind="Negative", title="Metres: placements 20 mm apart", require=[], forbid=["DUP_PLACEMENT"],
         severity="", build=placement_offset(20), units="m"),
    dict(test="N-3.1p", kind="Negative", title="Two connected ports at the same point (decision D-06)", require=[],
         forbid=["DUP_ELEMENT", "OVERLAP_ELEMENT", "SEMANTIC_DUP", "SUPERSEDED_ELEMENT"], severity="", build=connected_ports()),
    dict(test="N-3.1q", kind="Negative", title="Coupling: four connected ports at one point (decision D-06)", require=[],
         forbid=["DUP_ELEMENT", "OVERLAP_ELEMENT", "SEMANTIC_DUP", "SUPERSEDED_ELEMENT"], severity="", build=connected_ports(True)),
    dict(test="N-3.5s", kind="Negative", title="Federated files share site, building and storey", require=[],
         forbid=["CROSS_DISCIPLINE_OVERLAP"], severity="", folder=folder_spatial_only),
    dict(test="P-8.4n", kind="Positive", title="Eight elements with their own placements under one parent, one relative transform (IFC4)",
         require=["DUP_PLACEMENT"], forbid=[], severity="INFO-BLOAT", build=placement_group),
    dict(test="N-8.4r", kind="Negative", title="Two elements at one position, rotated 2 degrees apart", require=[],
         forbid=["DUP_PLACEMENT"], severity="", build=rotated_neighbour),
    dict(test="N-8.4s", kind="Negative", title="Two elements already sharing one placement entity", require=[],
         forbid=["DUP_PLACEMENT"], severity="", build=n_shared_placement),
    dict(test="P-7.1r", kind="Positive", title="Element contained twice in the same storey (fixable, D-09)",
         require=["DUP_SPATIAL_CONTAINMENT"], forbid=[], severity="WARNING-SOFTWARE", build=contained_twice_same_storey),
    dict(test="P-3.4s", kind="Positive", title="Semantic copy sharing the target's placement entity (D-10)",
         require=["SEMANTIC_DUP"], forbid=[], severity="CRITICAL-QTO", build=semantic_copy_shared_placement),
    dict(test="N-3.4g", kind="Negative", title="Semantic copy at the same placement, geometry 5 m away (D-10)",
         require=[], forbid=["SEMANTIC_DUP"], severity="", build=geometry_elsewhere(True)),
    dict(test="N-3.2g", kind="Negative", title="Copy with one different value at the same placement, geometry 5 m away (D-10)",
         require=[], forbid=["OVERLAP_ELEMENT"], severity="", build=geometry_elsewhere(False)),
    dict(test="N-3.2c", kind="Negative", title="Column centred inside a column twice its width (D-11)",
         require=[], forbid=["OVERLAP_ELEMENT"], severity="", build=concentric_smaller),
    dict(test="N-8.4p", kind="Negative", title="Connected ports, each placed relative to its own pipe (D-08)", require=[],
         forbid=["DUP_PLACEMENT"], severity="", build=ports_on_two_pipes),
    dict(test="N-8.4d", kind="Negative", title="Door at its opening's origin, placed relative to the opening (D-08)", require=[],
         forbid=["DUP_PLACEMENT"], severity="", build=door_in_opening),
    dict(test="R-04", kind="Precedence", title="8.1 group only partly explained by 3.1: the rest stays primary (D-03)",
         require=["DUP_GEOMETRY"], forbid=[], severity="", build=copy_and_far_twin),
    dict(test="N-2.2s", kind="Negative", title="Discipline files sharing the GlobalIds of their spatial structure (decision D-07)",
         require=[], forbid=["CROSS_FILE_GUID"], severity="", folder=folder_shared_spatial_guids),
    dict(test="N-3.5g", kind="Negative", title="Same element class at the same placement in two files, geometry 5 m apart (D-10)",
         require=[], forbid=["CROSS_DISCIPLINE_OVERLAP"], severity="", folder=folder_geometry_elsewhere),
    dict(test="N-3.5p", kind="Negative", title="Ports of two discipline files meeting at one point (as D-06)",
         require=[], forbid=["CROSS_DISCIPLINE_OVERLAP"], severity="", folder=folder_ports_across_files),
    dict(test="N-3.5z", kind="Negative", title="Same element class placed at the model origin in two files, geometry 5 m apart", require=[],
         forbid=["CROSS_DISCIPLINE_OVERLAP"], severity="", folder=folder_at_origin),
]
TESTS.extend(MORE_TESTS)
INGR.update({"N-8.4m": ["wall", "slab"], "N-8.4s": ["wall", "slab"], "N-3.2c": ["wall", "column"]})

TESTS.append(dict(test="P-6.7", kind="Positive", title="IFC4: identical property set copied on two types",
                  require=["SHARED_TYPE_PSET"], forbid=[], severity="INFO-BLOAT", build=type_sets_copied))
TESTS.append(dict(test="N-6.7a", kind="Negative", title="IFC2X3: identical property set copied on two types, as the schema requires",
                  require=[], forbid=["SHARED_TYPE_PSET"], severity="", build=type_sets_copied))
TESTS.append(dict(test="N-6.7b", kind="Negative", title="IFC4: one property set shared by two types",
                  require=[], forbid=["SHARED_TYPE_PSET"], severity="", build=type_set_shared))
TESTS.append(dict(test="N-6.6b", kind="Negative", title="Type carries a set its instance does not have",
                  require=[], forbid=["REDUNDANT_INSTANCE_PSET"], severity="", build=type_set_only))
TESTS.append(dict(test="N-0", kind="Negative", title="Minimal clean model: every ingredient, no duplication",
                  require=[], forbid=["*"], severity="", build=n_clean))


def spec_of(t, ents):
    return {"bench": BENCH, "version": VERSION, "test": t["test"],
            "kind": t["kind"], "title": t["title"],
            "require": t["require"], "forbid": t["forbid"], "severity": t["severity"], "entities": ents,
            "scope": "folder" if "folder" in t else "file", "schema": t.get("schema", "IFC4"),
            "units": t.get("units", "mm"),
            "schema_valid": t["test"] not in INVALID_BY_DESIGN,
            **({"schema_note": INVALID_BY_DESIGN[t["test"]]} if t["test"] in INVALID_BY_DESIGN else {}),
            "ingredients": t.get("ingredients", [])}


def main():
    out = sys.argv[1] if len(sys.argv) > 1 else "fixtures"
    os.makedirs(out, exist_ok=True)
    tmp = tempfile.mkdtemp()
    manifest = []
    for t in sorted(TESTS, key=lambda t: t["test"]):
        key = t["test"]
        t["ingredients"] = INGR.get(t["test"], ["wall"])
        base = os.path.join(tmp, f"{t['test']}_base.ifc")
        t["schema"] = SCHEMA.get(t["test"], "IFC4")
        build_mini(base, t["ingredients"], key, t["schema"], t.get("units", "mm"))
        if "build" in t:
            f, ids = t["build"](base, key)
            spec = spec_of(t, refs(f, ids))
            write(f, os.path.join(out, f"{t['test']}.ifc"), spec)
        else:
            d = os.path.join(out, t["test"])
            os.makedirs(d, exist_ok=True)
            files, ents = t["folder"](base, key, d)
            spec = spec_of(t, ents)
            for i, (name, fobj) in enumerate(files):
                path = os.path.join(d, name)
                if fobj == "bytecopy":
                    shutil.copy(os.path.join(d, files[0][0]), path)
                    continue
                g = fobj if fobj is not None else ifcopenshell.open(path)
                stamp = "2026-06-01T12:00:00" if (t["test"] == "P-1.1b" and i == 1) else STAMP
                write(g, path, spec, stamp)
            if any(fo == "bytecopy" for _, fo in files):   # copy again so header matches byte for byte
                shutil.copy(os.path.join(d, files[0][0]), os.path.join(d, [n for n, fo in files if fo == "bytecopy"][0]))
        manifest.append(spec)
    shutil.rmtree(tmp)
    with open(os.path.join(out, "manifest.json"), "w") as fh:
        json.dump(manifest, fh, indent=1)
    print(f"{len(manifest)} fixtures written to {out}")


if __name__ == "__main__":
    main()
