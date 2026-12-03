"""Fix 9.1 DUP_OWNER_HISTORY (AUTO): keep one of each set of identical
IfcOwnerHistory instances and re-point every reference to it."""
from collections import defaultdict
import fixlib

CODE, CHECK = "DUP_OWNER_HISTORY", "9.1"


def apply(f):
    memo, groups = {}, defaultdict(list)
    for oh in f.by_type("IfcOwnerHistory"):
        groups[fixlib.content_hash(oh, memo, strip={"id"})].append(oh)
    merged = 0
    for ohs in groups.values():
        keep = ohs[0]
        for dup in ohs[1:]:
            fixlib.repoint(f, dup, keep)
            fixlib.remove_if_unused(f, dup)
            merged += 1
    return {"merged": merged}


if __name__ == "__main__":
    fixlib.cli(apply, CODE)
