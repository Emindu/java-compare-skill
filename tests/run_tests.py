#!/usr/bin/env python3
"""End-to-end test: build fixture JARs, compare them, check every planted change is detected.

Cross-platform (Windows, macOS, Linux). Needs Python 3.10+ and a JDK (javac, javap) on PATH.
Usage: python tests/run_tests.py [--cfr path/to/cfr.jar | --no-cfr]
"""
import argparse, io, json, os, shutil, subprocess, sys, tempfile, zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "jar-compare", "scripts", "compare_jars.py")

SOURCES = {
    1: {"com/acme/Calc.java": "package com.acme; public class Calc { public int add(int a,int b){return a+b;} public int sub(int a,int b){return a-b;} }",
        "com/acme/Util.java": 'package com.acme; public class Util { public static String hi(){return "hi";} }',
        "com/acme/Same.java": "package com.acme; public class Same { public int x(){ int y=3; return y*2;} }"},
    2: {"com/acme/Calc.java": "package com.acme; public class Calc { public int add(int a,int b){ if(a<0) throw new IllegalArgumentException(); return a+b;} public long sub(long a,long b){return a-b;} public int mul(int a,int b){return a*b;} }",
        "com/acme/Helper.java": "package com.acme; public class Helper { public static void run(){} }",
        "com/acme/Same.java": "package com.acme; public class Same { public int x(){ int y=3; return y*2;} }"},
}
DEP = {1: "package org.dep; public class Dep { public static int v(){return 1;} }",
       2: "package org.dep; public class Dep { public static int v(){return 2;} }"}


def compile_dir(sources, out, flags):
    src = tempfile.mkdtemp(prefix="src-")
    paths = []
    for rel, code in sources.items():
        path = os.path.join(src, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(code)
        paths.append(path)
    os.makedirs(out, exist_ok=True)
    subprocess.run([shutil.which("javac"), "--release", "17", *flags, "-d", out, *paths], check=True, capture_output=True)


def zip_dir(root, extra):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in extra.items():
            z.writestr(name, data)
        for d, _, files in os.walk(root):
            for fn in sorted(files):
                full = os.path.join(d, fn)
                z.write(full, os.path.relpath(full, root).replace(os.sep, "/"))
    return buf.getvalue()


def build_fixtures(tmp):
    for v in (1, 2):
        ver = f"1.{v - 1}"
        classes, dep = os.path.join(tmp, f"v{v}", "classes"), os.path.join(tmp, f"v{v}", "dep")
        compile_dir(SOURCES[v], classes, ["-g"] if v == 1 else ["-g:none"])  # Same: identical source, different debug info
        compile_dir({"org/dep/Dep.java": DEP[v]}, dep, [])
        dep_jar = zip_dir(dep, {"META-INF/MANIFEST.MF": "Manifest-Version: 1.0\n",
                                "META-INF/maven/org.dep/dep/pom.properties": f"groupId=org.dep\nartifactId=dep\nversion={ver}\n"})
        app = zip_dir(classes, {
            "META-INF/MANIFEST.MF": f"Manifest-Version: 1.0\nImplementation-Version: {ver}\nMain-Class: com.acme.Calc\n",
            f"lib/dep-{ver}.jar": dep_jar,
            "config.properties": f"mode={'fast' if v == 1 else 'safe'}\ntimeout=30\n",
            "logo.bin": b"x" * (100 * v),
        })
        with open(os.path.join(tmp, f"app-{ver}.jar"), "wb") as f:
            f.write(app)


ap = argparse.ArgumentParser()
g = ap.add_mutually_exclusive_group(); g.add_argument("--cfr"); g.add_argument("--no-cfr", action="store_true")
a = ap.parse_args()
for t in ("javac", "javap"):
    if not shutil.which(t):
        sys.exit(f"{t} not found on PATH; install a JDK")
tmp = tempfile.mkdtemp(prefix="jarcmp-test-")
build_fixtures(tmp)
fail = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fail.append(name)


def compare(old, new, out):
    cmd = [sys.executable, "-I", SCRIPT, "compare", old, new, "--out", out] + (["--cfr", a.cfr] if a.cfr else ["--no-cfr"] if a.no_cfr else [])
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if p.returncode:
        sys.exit(f"compare failed:\n{p.stdout}\n{p.stderr}")
    with open(os.path.join(out, "report.json"), encoding="utf-8") as f:
        return json.load(f)


J = lambda *p: os.path.join(tmp, *p)
r = compare(J("app-1.0.jar"), J("app-1.1.jar"), J("out"))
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
with open(J("out", "report.html"), encoding="utf-8") as f:
    html = f.read()
check("HTML has strict CSP", "default-src 'none'" in html and "connect-src 'none'" in html)
check("HTML embeds data without raw '<' in JSON", "\\u003c" in html or "<" not in html.split('type="application/json">')[1].split("</script>")[0])

with open(J("s.json"), "w", encoding="utf-8") as f:
    json.dump({"verdict": "BREAKING", "reason": "test", "summary": "test", "notable": ["x"]}, f)
subprocess.run([sys.executable, "-I", SCRIPT, "render", J("out"), "--summary", J("s.json")], check=True, capture_output=True)
with open(J("out", "report.md"), encoding="utf-8") as f:
    check("render merges verdict", "**BREAKING** — test" in f.read())
check("report.md is valid UTF-8 with arrows", "→" in open(J("out", "report.md"), encoding="utf-8").read())

same = compare(J("app-1.0.jar"), J("app-1.0.jar"), J("same"))
check("identical JARs report no changes", same["identical"] and not same["entries"])

shutil.rmtree(tmp, ignore_errors=True)
print(f"\n{'All tests passed' if not fail else str(len(fail)) + ' test(s) failed'}")
sys.exit(1 if fail else 0)
