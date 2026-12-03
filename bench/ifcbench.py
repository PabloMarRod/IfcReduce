"""IfcReduce bench runner: one IFC fixture in, one PASS/FAIL report out.

    python ifcbench.py <fixture.ifc | fixture_folder>        run one test
    python ifcbench.py --all <fixtures_dir> [--report out.md]  run every test

Options:  --checker PATH   ifc_duplication_checker.py to test
                           (default: $IFCREDUCE_CHECKER, else ../ifc_duplication_checker.py)
          --json           print the result as JSON (single test)

The test to run is read from the fixture itself: its IFC header carries an
'IfcReduceBench {json}' entry (see build_fixtures.py).  A folder fixture is a
cross-file test and is analysed as one federated set.

The checker always runs every check, as in normal use, because checks
interact (some skip elements other checks already reported).  The verdict
then looks only at the codes the test names:
  require  each code must be reported for the test entities (all of them),
           with the expected severity when one is given
  forbid   no finding of these codes may involve the test entities
Exit status: 0 = PASS, 1 = FAIL, 2 = error.
"""
import argparse, csv, json, os, subprocess, sys, tempfile

BENCH = "IfcReduceBench"
csv.field_size_limit(2**31 - 1)


def default_checker():
    env = os.environ.get("IFCREDUCE_CHECKER")
    if env:
        return env
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "ifc_duplication_checker.py")


def read_spec(path):
    files = [path] if os.path.isfile(path) else sorted(
        os.path.join(path, f) for f in os.listdir(path) if f.lower().endswith(".ifc"))
    for fp in files:
        with open(fp, encoding="utf-8", errors="replace") as fh:
            head = fh.read(20000)
        i = head.find(BENCH + " {")
        if i >= 0:
            j = head.find("}'", i)
            raw = head[i + len(BENCH) + 1:j + 1].replace("''", "'")
            return json.loads(raw)
    raise ValueError(f"no {BENCH} specification found in {path}")


def run_checker(checker, path, folder):
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "findings.csv")
        cmd = [sys.executable, checker, path, "--quiet", "--seed", "42", "--csv", out, "--output", os.devnull]
        if not folder:
            cmd.append("-x")
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(f"checker failed: {proc.stderr.strip()[-500:]}")
        if not os.path.exists(out):     # the checker writes no CSV when nothing is found
            return []
        with open(out, encoding="utf-8-sig", errors="replace") as fh:   # BOM-safe
            return list(csv.DictReader(fh))


def refs_of(row):
    ids = {f"#{x}" for x in (row.get("element_ids") or "").split(";") if x.strip().isdigit()}
    guids = {g for g in (row.get("global_ids") or "").split(";") if g and g != "?"}
    return ids | guids


def evaluate(spec, rows):
    # Findings marked "related" by the checker's precedence rules are explained
    # by another finding: they count neither as reported nor as forbidden.
    # Checkers without precedence output have no "role" column: all primary.
    related = [r for r in rows if r.get("role") == "related"]
    rows = [r for r in rows if r.get("role", "primary") != "related"]
    ents = set(spec["entities"])
    reasons, observed = [], []
    for code in spec["require"]:
        hits = [r for r in rows if r["code"] == code and (not ents or not refs_of(r) or refs_of(r) & ents)]
        if not hits:
            reasons.append(f"{code} not reported for the test entities")
            continue
        covered = set().union(*(refs_of(r) for r in hits)) & ents
        id_less = any(not refs_of(r) for r in hits)
        if ents and not id_less and covered != ents:
            reasons.append(f"{code} reported for {len(covered)}/{len(ents)} test entities")
        sevs = sorted({r["severity"] for r in hits})
        if spec.get("severity") and spec["severity"] not in sevs:
            reasons.append(f"{code} severity {', '.join(sevs)}; expected {spec['severity']}")
        observed.append(f"{code} reported ({len(hits)} finding(s), {', '.join(sevs)})")
    forbid = spec["forbid"]
    if "*" in forbid:   # any finding at all fails the test
        forbid = sorted({r["code"] for r in rows}) or []
        if not forbid:
            observed.append("no findings")
    for code in forbid:
        hits = [r for r in rows if r["code"] == code and (not ents or not refs_of(r) or refs_of(r) & ents)]
        if hits:
            reasons.append(f"{code} reported for the test entities ({len(hits)} finding(s))")
            observed.append(f"{code} reported ({len(hits)} finding(s)): {hits[0]['message'][:90]}")
        else:
            observed.append(f"{code} not reported")
    rel_named = sorted({r["code"] for r in related if r["code"] in set(spec["forbid"]) | set(spec["require"])
                        and (not ents or not refs_of(r) or refs_of(r) & ents)})
    if rel_named:
        observed.append(f"reported as related (explained by a primary): {', '.join(rel_named)}")
    named = set(spec["require"]) | set(spec["forbid"])
    others = sorted({r["code"] for r in rows} - named) if "*" not in spec["forbid"] else []
    if others:
        observed.append(f"also reported (not judged): {', '.join(others)}")
    return ("FAIL" if reasons else "PASS"), reasons, observed


def run_one(path, checker):
    spec = read_spec(path)
    folder = os.path.isdir(path)
    try:
        rows = run_checker(checker, path, folder)
    except Exception as e:
        return spec, "ERROR", [str(e)], []
    verdict, reasons, observed = evaluate(spec, rows)
    return spec, verdict, reasons, observed


def report(path, spec, verdict, reasons, observed):
    lines = [f"TEST    {spec['test']}  [{spec['kind']}]  {spec['title']}",
             f"Input   {os.path.basename(os.path.normpath(path))} ({spec['scope']})"]
    if spec["require"]:
        sev = f", severity {spec['severity']}" if spec.get("severity") else ""
        lines.append(f"Expect  reported: {', '.join(spec['require'])}{sev}")
    if spec["forbid"]:
        lines.append("Expect  no findings at all" if "*" in spec["forbid"] else f"Expect  not reported: {', '.join(spec['forbid'])}")
    lines.append(f"Scope   {len(spec['entities'])} test entities" if spec["entities"] else "Scope   whole input")
    lines += [f"Seen    {o}" for o in observed]
    lines += [f"Why     {r}" for r in reasons]
    lines.append(f"RESULT  {verdict}")
    return "\n".join(lines)


def fixtures_in(d):
    out = []
    for name in sorted(os.listdir(d)):
        p = os.path.join(d, name)
        if name.startswith(("_", ".")):
            continue
        if os.path.isdir(p) or name.lower().endswith(".ifc"):
            try:
                read_spec(p); out.append(p)
            except ValueError:
                pass
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("path")
    ap.add_argument("--all", action="store_true", help="run every fixture in the folder")
    ap.add_argument("--checker", default=default_checker())
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--report", help="with --all: write a Markdown report here")
    a = ap.parse_args()
    if not os.path.exists(a.checker):
        sys.exit(f"checker not found: {a.checker} (use --checker or IFCREDUCE_CHECKER)")
    if not a.all:
        spec, verdict, reasons, observed = run_one(a.path, a.checker)
        if a.json:
            print(json.dumps(dict(spec=spec, result=verdict, reasons=reasons, observed=observed), indent=1))
        else:
            print(report(a.path, spec, verdict, reasons, observed))
        sys.exit({"PASS": 0, "FAIL": 1}.get(verdict, 2))
    results = []
    for p in fixtures_in(a.path):
        spec, verdict, reasons, observed = run_one(p, a.checker)
        results.append((p, spec, verdict, reasons, observed))
        print(f"{verdict:5}  {spec['test']:7} {spec['kind']:10} {spec['title'][:60]}" +
              (f"  <- {reasons[0]}" if reasons else ""), flush=True)
    kinds = ["Positive", "Negative", "Precedence"]
    print("\n" + " " * 12 + "PASS  FAIL  ERROR")
    for k in kinds + ["Total"]:
        sel = [r for r in results if k == "Total" or r[1]["kind"] == k]
        print(f"{k:11} {sum(r[2] == 'PASS' for r in sel):5} {sum(r[2] == 'FAIL' for r in sel):5} {sum(r[2] == 'ERROR' for r in sel):6}")
    if a.report:
        with open(a.report, "w", encoding="utf-8") as fh:
            fh.write(f"# IfcReduce bench report\n\nChecker: `{os.path.basename(a.checker)}`\n\n")
            fh.write("| Test | Kind | Title | Result | Reason |\n|---|---|---|---|---|\n")
            for p, spec, verdict, reasons, observed in results:
                fh.write(f"| {spec['test']} | {spec['kind']} | {spec['title']} | {verdict} | {'; '.join(reasons)} |\n")
            fh.write("\n## Details\n\n")
            for p, spec, verdict, reasons, observed in results:
                fh.write("```\n" + report(p, spec, verdict, reasons, observed) + "\n```\n\n")
    sys.exit(0 if all(r[2] == "PASS" for r in results) else 1)


if __name__ == "__main__":
    main()
