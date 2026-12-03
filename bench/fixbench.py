"""Bench for the IfcReduce fixes.

Positive tests whose required code has an AUTO fix: the fix alone is applied
to the fixture; the checker must no longer report the code for the test's
entities, and information, geometry and schema validity must be unchanged.
Negative tests: every fix is applied; information and geometry must be
unchanged (a fix must leave legitimate patterns alone).

    python fixbench.py fixtures --fixes ../fixes --checker ../checker/ifc_duplication_checker.py
"""
import argparse, glob, importlib, json, os, subprocess, sys, tempfile, csv
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ifcbench


# Positive fixtures of the non-automatic case of a conditional code (decision D-09):
# the fix must leave them unchanged, so the finding must still be reported.
LEFT_FOR_REVIEW = {"P-7.1": "contained in two different storeys: MANUAL"}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("fixtures"); ap.add_argument("--fixes", required=True); ap.add_argument("--checker", required=True)
    a = ap.parse_args()
    sys.path.insert(0, os.path.abspath(a.fixes))
    import apply_fix, verify, ifcopenshell
    mods = {m: importlib.import_module(m) for m in apply_fix.ORDER}
    by_code = {}
    for m in mods.values():
        by_code[m.CODE] = m
    for c in ("SHARED_PSET_STRUCTURAL", "SHARED_PSET_ACCIDENTAL"):
        by_code[c] = mods["fix_6_3_shared_pset"]
    rows = []
    for path in sorted(glob.glob(os.path.join(a.fixtures, "*.ifc"))):
        spec = ifcbench.read_spec(path)
        if spec["kind"] == "Positive":
            codes = [c for c in spec["require"] if c in by_code]
            if not codes:
                continue
            fixers = [by_code[c] for c in codes]
        elif spec["kind"] == "Negative":
            fixers = list(mods.values())
        else:
            continue
        f = ifcopenshell.open(path)
        info0, geom0 = verify.information_digest(f), verify.geometry_digest(f)
        err0 = apply_fix.validation_errors(f)
        mc0 = verify.shared_material_conflicts(f)
        for m in fixers:
            m.apply(f, force=True) if m.CHECK == "8.1" else m.apply(f)
        out = tempfile.mktemp(suffix=".ifc"); f.write(out)
        g = ifcopenshell.open(out)
        info_ok = not any(verify.compare(info0, verify.information_digest(g)))
        gm, ga, gc = verify.compare(geom0, verify.geometry_digest(g))
        geom_ok = not (gm or ga or (verify.geometry_recheck(ifcopenshell.open(path), g, gc) if gc else []))
        valid_ok = apply_fix.validation_errors(g) <= err0
        material_ok = verify.shared_material_conflicts(g) <= mc0
        gone_ok = True
        expect_left = spec["test"] in LEFT_FOR_REVIEW
        if spec["kind"] == "Positive":
            csvp = tempfile.mktemp(suffix=".csv")
            subprocess.run([sys.executable, a.checker, out, "-x", "--quiet", "--seed", "42", "--csv", csvp,
                            "--output", os.devnull], capture_output=True)
            reported = set()
            if os.path.exists(csvp):
                with open(csvp, encoding="utf-8-sig") as fh:
                    reported = {r["code"] for r in csv.DictReader(fh)}
            gone_ok = (bool(set(codes) & reported) if expect_left else not (set(codes) & reported))
        verdict = "PASS" if (info_ok and geom_ok and valid_ok and material_ok and gone_ok) else "FAIL"
        why = [w for w, ok in (("information changed", info_ok), ("geometry changed", geom_ok),
                               ("validation errors added", valid_ok), ("geometry shared across materials", material_ok), ("finding still reported" if not expect_left else "finding no longer reported", gone_ok)) if not ok]
        rows.append((verdict, spec["test"], spec["kind"], ",".join(m.CHECK for m in fixers) if spec["kind"] == "Positive" else "all",
                     os.path.getsize(path) - os.path.getsize(out), "; ".join(why)))
        print(f"{verdict:5} {spec['test']:8} {rows[-1][2]:9} fixes {rows[-1][3]:12} bytes saved {rows[-1][4]:>6}  {rows[-1][5]}")
    n_fail = sum(r[0] == "FAIL" for r in rows)
    print(f"\n{len(rows) - n_fail} PASS, {n_fail} FAIL of {len(rows)}")
    sys.exit(1 if n_fail else 0)


if __name__ == "__main__":
    main()
