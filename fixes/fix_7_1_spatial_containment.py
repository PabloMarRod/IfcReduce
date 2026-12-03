"""Fix 7.1 DUP_SPATIAL_CONTAINMENT (AUTO when the same structure is repeated,
decision D-09): an element contained twice in the same spatial structure keeps
one containment. Containment in different structures needs a decision (MANUAL)."""
import fixlib

CODE, CHECK = "DUP_SPATIAL_CONTAINMENT", "7.1"


def apply(f):
    return {"removed": fixlib.drop_repeats(f, "IfcRelContainedInSpatialStructure", "RelatingStructure", "RelatedElements")}


if __name__ == "__main__":
    fixlib.cli(apply, CODE)
