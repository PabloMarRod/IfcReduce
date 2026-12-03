"""Apply IfcReduce AUTO fixes to an IFC file and measure the reduction.

    python apply_fix.py input.ifc output.ifc [--fixes 9.1,8.4,...] [--no-geometry]
                        [--validate] [--report report.json]

Each fix is a separate module (fix_<check>_<name>.py) that can also be run on
its own. Sizes are reported for the original file, the original simply
re-written by IfcOpenShell (to separate formatting from reduction), after each
fix, and for the output. Information and geometry are compared before and
after; any difference is reported.
"""
import argparse, importlib, json, os, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ifcopenshell
import verify

# Order: types and property definitions first, relationships, then geometry and resources.
ORDER = ["fix_5_1_type", "fix_6_6_redundant_instance_pset", "fix_6_1_duplicate_pset", "fix_6_4_duplicate_qset",
         "fix_6_3_shared_pset", "fix_6_7_shared_type_pset", "fix_7_1_spatial_containment",
         "fix_7_3_classification", "fix_7_4_group_assignment", "fix_7_5_aggregation",
         "fix_8_2_representation", "fix_8_1_geometry", "fix_8_3_representation_map", "fix_8_4_placement",
         "fix_9_2_material_set", "fix_9_1_owner_history"]
OPTIONAL = ["fix_2_1_guid"]    # changes identity, not size: only when asked


def size_of(f):
    with tempfile.NamedTemporaryFile(suffix=".ifc", delete=False) as t:
        path = t.name
    f.write(path)
    n = os.path.getsize(path)
    os.remove(path)
    return n


def validation_errors(f):
    import logging, ifcopenshell.validate
    log = logging.getLogger("ifcreduce.validate"); log.propagate = False
    log.handlers = []
    errs = []
    class H(logging.Handler):
        def emit(self, r): errs.append(r.getMessage())
    log.addHandler(H())
    ifcopenshell.validate.validate(f, log)
    return len(errs)


def run(src, dst, checks=None, geometry=True, validate=False):
    mods = [importlib.import_module(m) for m in ORDER + OPTIONAL]
    if checks:
        mods = [m for m in mods if m.CHECK in checks]
    else:
        mods = [m for m in mods if m.__name__ not in OPTIONAL]
    rep = {"file": os.path.basename(src), "original_bytes": os.path.getsize(src), "steps": []}
    t0 = time.time()
    f = ifcopenshell.open(src)
    rep["schema"] = f.schema
    rep["rewritten_bytes"] = size_of(f)
    rep["entities_before"] = len(list(f))
    info_before = verify.information_digest(f)
    geom_before = verify.geometry_digest(f) if geometry else None
    rep["shared_material_conflicts_before"] = verify.shared_material_conflicts(f)
    if validate:
        rep["validation_errors_before"] = validation_errors(f)
    for m in mods:
        t = time.time()
        stats = m.apply(f)
        rep["steps"].append({"check": m.CHECK, "code": m.CODE, "stats": stats,
                             "bytes_after": size_of(f), "seconds": round(time.time() - t, 1)})
    f.write(dst)
    rep["output_bytes"] = os.path.getsize(dst)
    rep["entities_after"] = len(list(f))
    g = ifcopenshell.open(dst)                       # verify what was actually written
    miss, add, chg = verify.compare(info_before, verify.information_digest(g))
    rep["information"] = {"identical": not (miss or add or chg), "missing": miss[:20], "added": add[:20], "changed": chg[:20],
                          "n_changed": len(chg)}
    if geometry:
        miss, add, chg = verify.compare(geom_before, verify.geometry_digest(g))
        real = verify.geometry_recheck(ifcopenshell.open(src), g, chg) if chg else []
        rep["geometry"] = {"identical": not (miss or add or real), "missing": miss[:20], "added": add[:20], "changed": real[:20],
                           "n_changed": len(real), "n_within_tolerance": len(chg) - len(real)}
    rep["shared_material_conflicts_after"] = verify.shared_material_conflicts(g)
    if validate:
        rep["validation_errors_after"] = validation_errors(g)
    base = rep["rewritten_bytes"]
    rep["reduction_vs_rewritten_pct"] = round(100.0 * (base - rep["output_bytes"]) / base, 2)
    rep["seconds"] = round(time.time() - t0, 1)
    return rep


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input"); ap.add_argument("output")
    ap.add_argument("--fixes", help="comma-separated check numbers (default: every AUTO fix except 2.1)")
    ap.add_argument("--no-geometry", action="store_true", help="skip the tessellated geometry comparison")
    ap.add_argument("--validate", action="store_true", help="count schema validation errors before and after")
    ap.add_argument("--report", help="write the report as JSON")
    a = ap.parse_args()
    rep = run(a.input, a.output, a.fixes.split(",") if a.fixes else None, not a.no_geometry, a.validate)
    if a.report:
        json.dump(rep, open(a.report, "w"), indent=1)
    print(f"{rep['file']}: {rep['original_bytes']:,} B original, {rep['rewritten_bytes']:,} B re-written, "
          f"{rep['output_bytes']:,} B reduced ({rep['reduction_vs_rewritten_pct']}%)")
    prev = rep["rewritten_bytes"]
    for s in rep["steps"]:
        print(f"  {s['check']:4} {s['code']:26} {prev - s['bytes_after']:>12,} B  {s['stats']}")
        prev = s["bytes_after"]
    print("  information identical:", rep["information"]["identical"],
          "| geometry identical:", rep.get("geometry", {}).get("identical", "not checked"),
          "| geometry shared across materials (before/after):", rep["shared_material_conflicts_before"], rep["shared_material_conflicts_after"])
    if a.validate:
        print("  validation errors before/after:", rep["validation_errors_before"], rep["validation_errors_after"])


if __name__ == "__main__":
    main()
