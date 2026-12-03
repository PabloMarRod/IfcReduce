# IfcReduce test bench

The bench specifies what every check must and must not report. Each test is a small IFC file (4 to 13 products) built by `build_fixtures.py` from a minimal model (project, units, contexts, site, building, storey and a few elements) plus the ingredients the test needs.

Every fixture carries its specification in the header (`FILE_DESCRIPTION`, entry `IfcReduceBench {...}`):

| Field | Meaning |
|---|---|
| `test`, `kind`, `title` | Test ID, kind (Positive, Negative, Precedence) and description; positive and negative IDs carry the check number (P-3.1 tests check 3.1) |
| `require` | Codes that must be reported for the test's entities (for precedence tests: as primary) |
| `forbid` | Codes that must not be reported for those entities (for precedence tests: they must be related, not primary) |
| `severity` | Expected severity of the required code |
| `entities` | STEP ids (or GlobalIds for two-file tests) the codes are judged on |
| `schema`, `units`, `schema_valid` | IFC version, length unit, and whether the file is valid IFC (four fixtures are invalid by design) |

Two-file tests are folders.

## Tests

- 44 positive tests: a code must be reported.
- 60 negative tests: a legitimate pattern must not be reported (for example connected ports, property sets without a name, identical geometry or representation maps with different materials or item colours, spatial structure shared by federated files, placements under different parents, geometry that carries the position, nested parts of different size, models in metres or feet).
- 12 precedence tests (R-01 to R-12): a consequence must be listed as related to its primary.
- 72 fix tests (`fixbench.py`): each fix is applied to the positive fixture of its code and every fix to the negative fixtures; the finding must disappear (or stay, where the fix must leave it for review), information, geometry and validity must not change, and no geometry may become shared between elements or types with different materials.

## Run

```
python ifcbench.py --all fixtures --checker ../checker/ifc_duplication_checker.py
python ifcbench.py fixtures/P-3.1.ifc --checker ../checker/ifc_duplication_checker.py
python fixbench.py fixtures --fixes ../fixes --checker ../checker/ifc_duplication_checker.py
python validate_fixtures.py fixtures
python build_fixtures.py fixtures
```

`ifcbench.py` prints one PASS or FAIL per test and exits with 0 when all pass, 1 when a test fails and 2 on an error. Options: `--json`, `--report report.md`.

The runner judges only the codes a test names; other codes reported by the checker are listed but not judged. Findings marked `related` by the precedence rules neither satisfy `require` nor break `forbid`.
