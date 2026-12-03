"""Fix 7.5 DUP_AGGREGATION (AUTO): an object aggregated into the same parent
more than once keeps one aggregation."""
import fixlib

CODE, CHECK = "DUP_AGGREGATION", "7.5"


def apply(f):
    return {"removed": fixlib.drop_repeats(f, "IfcRelAggregates", "RelatingObject", "RelatedObjects")}


if __name__ == "__main__":
    fixlib.cli(apply, CODE)
