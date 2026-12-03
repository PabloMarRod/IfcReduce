"""Check that every bench fixture is valid IFC, except where the duplication
under test is itself a schema violation (spec field "schema_valid": false).

    python validate_fixtures.py [fixtures_dir]
"""
import io, logging, os, sys
import ifcopenshell, ifcopenshell.validate
from ifcbench import read_spec, fixtures_in


def errors(path):
    log = logging.getLogger(f"validate:{path}")
    log.handlers, log.propagate = [], False
    buf = io.StringIO(); log.addHandler(logging.StreamHandler(buf)); log.setLevel(logging.ERROR)
    ifcopenshell.validate.validate(ifcopenshell.open(path), log)
    return buf.getvalue().strip()


def main():
    d = sys.argv[1] if len(sys.argv) > 1 else "fixtures"
    bad = 0
    for p in fixtures_in(d):
        spec = read_spec(p)
        files = [p] if os.path.isfile(p) else [os.path.join(p, f) for f in sorted(os.listdir(p)) if f.endswith(".ifc")]
        errs = [f for f in files if errors(f)]
        if spec.get("schema_valid", True) and errs:
            bad += 1; print(f"INVALID   {spec['test']}: {', '.join(os.path.basename(e) for e in errs)}")
        elif not spec.get("schema_valid", True):
            print(f"expected  {spec['test']}: invalid by design ({spec.get('schema_note', '')})"
                  + ("" if errs else "  <- but validator found no error"))
    print("all fixtures valid" if not bad else f"{bad} fixture(s) unexpectedly invalid")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
