"""Fix 7.4 DUP_GROUP_ASSIGN (AUTO): an object assigned to the same group by
more than one relationship keeps one assignment."""
import fixlib

CODE, CHECK = "DUP_GROUP_ASSIGN", "7.4"


def apply(f):
    return {"removed": fixlib.drop_repeats(f, "IfcRelAssignsToGroup", "RelatingGroup", "RelatedObjects")}


if __name__ == "__main__":
    fixlib.cli(apply, CODE)
