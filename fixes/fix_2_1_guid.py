"""Fix 2.1 DUP_GUID (AUTO): keep the first occurrence of a repeated GlobalId
and give the others new ones. Restores validity; does not reduce file size."""
import ifcopenshell.guid
import fixlib

CODE, CHECK = "DUP_GUID", "2.1"


def apply(f):
    seen, changed = set(), 0
    for e in sorted(f.by_type("IfcRoot"), key=lambda x: x.id()):
        if e.GlobalId in seen:
            e.GlobalId = ifcopenshell.guid.new()
            changed += 1
        seen.add(e.GlobalId)
    return {"regenerated": changed}


if __name__ == "__main__":
    fixlib.cli(apply, CODE)
