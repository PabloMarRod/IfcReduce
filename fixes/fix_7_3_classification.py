"""Fix 7.3 DUP_CLASSIFICATION (AUTO, decision D-09): an object that carries the
same classification reference (system and identification) more than once
keeps one association."""
import fixlib

CODE, CHECK = "DUP_CLASSIFICATION", "7.3"


def _key(ref):
    if ref is None or not ref.is_a("IfcClassificationReference"):
        return ("other", ref.id() if ref is not None else None)
    ident = getattr(ref, "Identification", None) or getattr(ref, "ItemReference", None)
    return (fixlib.classification_system(ref), ident)


def apply(f):
    return {"removed": fixlib.drop_repeats(f, "IfcRelAssociatesClassification", "RelatingClassification",
                                    "RelatedObjects", key_fn=_key)}


if __name__ == "__main__":
    fixlib.cli(apply, CODE)
