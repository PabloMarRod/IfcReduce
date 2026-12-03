"""Fix 8.2 DUP_REP_CONTEXT (AUTO when identical, decision D-09): an element
with two identical representations of the same identifier keeps one.
Representations that differ are left for review (SEMI)."""
import fixlib

CODE, CHECK = "DUP_REP_CONTEXT", "8.2"


def apply(f):
    memo, removed, skipped = {}, 0, 0
    for pds in f.by_type("IfcProductDefinitionShape"):
        reps = list(pds.Representations or ())
        kept, seen = [], {}
        for r in reps:
            key = (r.RepresentationIdentifier, fixlib.content_hash(r, memo, strip={"id"}))
            if key in seen:
                removed += 1
                continue
            if any(k[0] == r.RepresentationIdentifier for k in seen):
                skipped += 1                              # same identifier, different content
            seen[key] = r
            kept.append(r)
        if len(kept) < len(reps):
            gone = [r for r in reps if r not in kept]
            pds.Representations = kept
            for r in gone:
                fixlib.remove_representation(f, r)
    return {"removed": removed, "left_for_review": skipped}


if __name__ == "__main__":
    fixlib.cli(apply, CODE)
