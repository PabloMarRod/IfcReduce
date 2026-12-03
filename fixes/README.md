# IfcReduce fixes

One module per AUTO resolution of the taxonomy (decision D-09). Each module:

- finds its own targets (it does not need a checker run);
- exposes `apply(model)` and returns what it changed;
- runs on its own: `python fix_8_4_placement.py in.ifc out.ifc`.

`fixlib.py` holds only shared mechanics (content hashing, re-pointing references, removing entities nothing uses). `verify.py` holds the equivalence checks.

| Module | Check | What it does |
|---|---|---|
| fix_5_1_type.py | 5.1 | Merges identical types (attributes, property sets, maps, associations); re-types their instances |
| fix_6_6_redundant_instance_pset.py | 6.6 | Detaches instance property sets whose values all repeat the type's |
| fix_6_1_duplicate_pset.py | 6.1 | Keeps one same-named set when one copy holds every property of the others; leaves conflicts |
| fix_6_4_duplicate_qset.py | 6.4 | Keeps one of identical same-named quantity sets; leaves differing ones |
| fix_6_3_shared_pset.py | 6.3 | Merges identical property sets on elements into one shared set (all three 6.3 codes) |
| fix_6_7_shared_type_pset.py | 6.7 | Shares one identical property set across types (IFC4 and later) |
| fix_7_1_spatial_containment.py | 7.1 | Removes a repeated containment in the same structure; leaves different structures |
| fix_7_3_classification.py | 7.3 | Removes a repeated classification reference |
| fix_7_4_group_assignment.py | 7.4 | Removes a repeated group assignment |
| fix_7_5_aggregation.py | 7.5 | Removes a repeated aggregation |
| fix_8_2_representation.py | 8.2 | Removes an identical repeated representation; leaves differing ones |
| fix_8_1_geometry.py | 8.1 | Shares identical geometry through IfcMappedItem where this saves bytes, only between elements with identical item styles and materials, never for geometry whose items other representations already use, and only after two elements of the group are built and look the same before and after |
| fix_8_3_representation_map.py | 8.3 | Merges identical representation maps whose items carry the same styles and whose users have identical materials |
| fix_8_4_placement.py | 8.4 | Merges placements with the same parent and relative transform (IFC4 and later) |
| fix_9_2_material_set.py | 9.2 | Merges identical material layer, constituent and profile sets |
| fix_9_1_owner_history.py | 9.1 | Merges identical owner histories |
| fix_2_1_guid.py | 2.1 | Gives repeated GlobalIds new values (validity, not size; only with `--fixes 2.1`) |

## Applying fixes

```
python fixes/apply_fix.py model.ifc model_reduced.ifc --validate --report report.json
python fixes/apply_fix.py model.ifc model_reduced.ifc --fixes 6.3,8.4
```

The report gives the size of the original, of the original re-written by IfcOpenShell without changes (formatting alone changes size), after each fix and of the result. It compares every product before and after:

- information: attributes, property sets (including those inherited from the type, and sets without a name), type, material, classification references, container, aggregate, nesting parent, groups and world placement;
- geometry: shape tessellated in world coordinates, to 0.1 mm, with its surface styles (skip with `--no-geometry`); a product whose digest differs is compared again vertex by vertex, and counts as changed only if its face count or styles differ or a vertex lies more than 0.1 mm from the other shape, since coordinates a fraction of a micrometre apart can round to different 0.1 mm values;
- shared geometry: the number of representation maps used by elements or types with different materials, which must not grow (viewers may draw shared geometry in the colour of one user);
- validity: schema validation errors before and after (`--validate`).

## Bench

`bench/fixbench.py` applies each fix to the positive fixture of its code, checks that the checker no longer reports it and that information, geometry and validity are unchanged, and applies every fix to the negative fixtures, which must not change.
