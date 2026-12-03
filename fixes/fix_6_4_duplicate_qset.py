"""Fix 6.4 DUP_QSET_ON_ELEMENT (AUTO when identical, decision D-09): an element
with several identical quantity sets of the same name keeps one. Quantity sets
whose values differ need a decision (SEMI) and are left unchanged."""
from collections import defaultdict
import fixlib

CODE, CHECK = "DUP_QSET_ON_ELEMENT", "6.4"


def apply(f):
    memo, detached, skipped = {}, 0, 0
    for el in f.by_type("IfcObject"):
        by_name = defaultdict(list)
        for rel in fixlib.rels_of(f, el, "IfcRelDefinesByProperties", "RelatedObjects"):
            qs = rel.RelatingPropertyDefinition
            if qs is not None and qs.is_a("IfcElementQuantity") and qs.Name:
                by_name[qs.Name].append((rel, qs))
        for entries in by_name.values():
            if len({q.id() for _, q in entries}) < 2:
                continue
            hashes = {fixlib.content_hash(q, memo) for _, q in entries}
            if len(hashes) > 1:
                skipped += 1
                continue
            keep = entries[0][1]
            for rel, q in entries[1:]:
                if q != keep:
                    fixlib.remove_relation_member(f, rel, "RelatedObjects", el)
                    detached += 1
    return {"detached": detached, "left_for_review": skipped}


if __name__ == "__main__":
    fixlib.cli(apply, CODE)
