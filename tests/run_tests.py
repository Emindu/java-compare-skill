#!/usr/bin/env python3
"""End-to-end test: build fixture JARs, compare them, check every planted change is detected.

Usage: python3 tests/run_tests.py [--cfr path/to/cfr.jar]
"""
import argparse, json, os, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "jar-compare", "scripts", "compare_jars.py")

ap = argparse.ArgumentParser(); ap.add_argument("--cfr"); a = ap.parse_args()
tmp = tempfile.mkdtemp(prefix="jarcmp-test-")
subprocess.run(["bash", os.path.join(HERE, "make_fixtures.sh"), tmp], check=True, capture_output=True)
fail = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fail.append(name)


def compare(old, new, out):
    cmd = [sys.executable, "-I", SCRIPT, "compare", old, new, "--out", out] + (["--cfr", a.cfr] if a.cfr else [])
    subprocess.run(cmd, check=True, capture_output=True)
    return json.load(open(os.path.join(out, "report.json")))


r = compare(f"{tmp}/app-1.0.jar", f"{tmp}/app-1.1.jar", f"{tmp}/out")
cats = {e["name"]: e["cat"] for e in r["entries"]}
check("Calc is a logic change", cats.get("com.acme.Calc") == "logic")
check("Same is bytecode-only (rebuild)", cats.get("com.acme.Same") == "bytecode")
check("Helper added", cats.get("com.acme.Helper") == "added")
check("Util removed", cats.get("com.acme.Util") == "removed")
check("nested Dep is a logic change", cats.get("org.dep.Dep") == "logic")
members = {(b["class"], b["member"]) for b in r["breaking"]}
check("sub(int,int) flagged breaking", ("com.acme.Calc", "public int sub(int, int);") in members)
check("Util removal flagged breaking", ("com.acme.Util", "(entire public class removed)") in members)
check("exactly 2 breaking changes", len(r["breaking"]) == 2)
check("manifest version bump", any(m["key"] == "Implementation-Version" and m["new"] == "1.1" for m in r["manifest"]))
check("nested dependency upgrade", r["dependencies"] == [{"artifact": "org.dep:dep", "old": "1.0", "new": "1.1"}])
check("nested jar paired as upgrade", r["nested"]["changed"] and "dep-1.1.jar" in r["nested"]["changed"][0])
check("config.properties diff", cats.get("config.properties") == "res-changed")
html = open(f"{tmp}/out/report.html").read()
check("HTML has strict CSP", "default-src 'none'" in html and "connect-src 'none'" in html)
check("HTML embeds data without raw '<' in JSON", "\\u003c" in html or "<" not in html.split('type="application/json">')[1].split("</script>")[0])

with open(f"{tmp}/s.json", "w") as f:
    json.dump({"verdict": "BREAKING", "reason": "test", "summary": "test", "notable": ["x"]}, f)
subprocess.run([sys.executable, "-I", SCRIPT, "render", f"{tmp}/out", "--summary", f"{tmp}/s.json"], check=True, capture_output=True)
check("render merges verdict", "**BREAKING** — test" in open(f"{tmp}/out/report.md").read())

same = compare(f"{tmp}/app-1.0.jar", f"{tmp}/app-1.0.jar", f"{tmp}/same")
check("identical JARs report no changes", same["identical"] and not same["entries"])

print(f"\n{'All tests passed' if not fail else str(len(fail)) + ' test(s) failed'}")
sys.exit(1 if fail else 0)
