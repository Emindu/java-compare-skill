#!/usr/bin/env python3
"""Compare two JAR files locally and produce an interactive HTML report plus a Markdown report.

  python -I compare_jars.py fetch-cfr                       # once: download + verify CFR
  python -I compare_jars.py compare OLD.jar NEW.jar --out DIR [--cfr PATH | --no-cfr]
  python -I compare_jars.py render DIR [--summary summary.json]
  python -I compare_jars.py open DIR                        # open report.html in the browser

Works on Windows, macOS and Linux (Python 3.10+, JDK on PATH).

`compare` writes DIR/report.json (all data incl. decompiled sources), DIR/report.html
(self-contained viewer) and DIR/report.md. `render` rebuilds the HTML and Markdown from
report.json, merging in summary.json: {"verdict": "SAFE TO SHIP|REVIEW NEEDED|BREAKING",
"reason": "...", "summary": "...", "notable": ["..."]}.

`compare` and `render` make no network calls; only `fetch-cfr` downloads the CFR decompiler
from its official GitHub release and verifies a pinned SHA-256. The HTML carries a Content-Security-Policy that blocks
every network request, so opening it cannot send anything anywhere.
"""
import argparse, datetime, difflib, hashlib, html, io, json, os, re, shutil, subprocess, sys, tempfile, urllib.request, zipfile
from concurrent.futures import ThreadPoolExecutor

MAX_ENTRY = 200 * 1024 * 1024       # zip-bomb guards
MAX_TOTAL = 2 * 1024 * 1024 * 1024
MAX_LINES = 20000                   # per source shown in the viewer
MAX_ADDED_DECOMPILE = 400           # added/removed classes decompiled per side
NESTED_EXT = (".jar", ".war", ".ear", ".zip")
TEXT_EXT = (".properties", ".xml", ".txt", ".json", ".yml", ".yaml", ".mf", ".sql", ".conf", ".html",
            ".css", ".js", ".md", ".csv", ".factories", ".imports", ".list", ".java", ".kt", ".groovy",
            ".sh", ".bat", ".cfg", ".ini", ".toml", ".xsd", ".wsdl", ".dtd", ".ftl", ".vm", ".tld")
JAVA_VERSIONS = {45: "1.1", 46: "1.2", 47: "1.3", 48: "1.4", 49: "5", 50: "6", 51: "7", 52: "8"}
CFR_URL = "https://github.com/leibnitz27/cfr/releases/download/0.152/cfr-0.152.jar"
CFR_SHA256 = "f686e8f3ded377d7bc87d216a90e9e9512df4156e75b06c655a16648ae8765b2"
BATCH = 120                         # files per javap/CFR call; keeps Windows command lines < 32K chars
UTF8_JVM = ["-Dfile.encoding=UTF-8", "-Dstdout.encoding=UTF-8", "-Dsun.stdout.encoding=UTF-8"]
VER_RE = re.compile(r"-\d[\w.+-]*?(?=\.(?:jar|war|ear|zip)$)", re.I)


# ---------------------------------------------------------------- reading archives
def canon(name):
    """lib/dep-1.0.jar -> lib/dep.jar so versioned nested JARs pair up across releases."""
    return VER_RE.sub("", name)


def read_jar(data, prefix="", total=None, real=None):
    total = total if total is not None else [0]
    out = {}
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            if info.file_size > MAX_ENTRY:
                raise SystemExit(f"Entry too large, refusing: {prefix}{info.filename}")
            total[0] += info.file_size
            if total[0] > MAX_TOTAL:
                raise SystemExit("Archive expands past 2 GB, refusing (possible zip bomb).")
            name, blob = prefix + info.filename, z.read(info)
            if info.filename.lower().endswith(NESTED_EXT):
                cname = prefix + canon(info.filename)
                if real is not None:
                    real[cname] = name
                name = cname
            out[name] = blob
            if info.filename.lower().endswith(NESTED_EXT) and blob[:2] == b"PK":
                try:
                    out.update(read_jar(blob, name + "!/", total, real))
                except zipfile.BadZipFile:
                    pass
    return out


def sha(b):
    return hashlib.sha256(b).hexdigest()


def is_class(p):
    return p.endswith(".class") and not p.endswith("module-info.class")


def is_nested(p):
    return p.lower().endswith(NESTED_EXT)


def class_major(b):
    return int.from_bytes(b[6:8], "big") if len(b) >= 8 and b[:4] == b"\xca\xfe\xba\xbe" else None


def java_version(m):
    return JAVA_VERSIONS.get(m, str(m - 44)) if m else "?"


def split_class_path(p):
    """'lib/x.jar!/BOOT-INF/classes/a/B$C.class' -> container 'lib/x.jar!/BOOT-INF/classes/', rel 'a/B$C.class'."""
    cut = p.rfind("!/") + 2 if "!/" in p else 0
    prefix, inner = p[:cut], p[cut:]
    root = ""
    for r in ("BOOT-INF/classes/", "WEB-INF/classes/"):
        if inner.startswith(r):
            root = r
    m = re.match(r"META-INF/versions/\d+/", inner[len(root):])
    if m:
        root += m.group(0)
    return prefix + root, inner[len(prefix + root) - len(prefix):]


def group_key(p):
    """Top-level class a class file belongs to: (container, 'a/B')."""
    container, rel = split_class_path(p)
    d, f = rel.rsplit("/", 1) if "/" in rel else ("", rel)
    outer = f[:-6].split("$", 1)[0]
    return container, (d + "/" if d else "") + outer


def dotted(rel):
    return rel.replace("/", ".")


# ---------------------------------------------------------------- javap / cfr
def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", **kw)


def tool(name):
    """Full path of a JDK tool, with a clear error if it's missing (javap needs a JDK, not just a JRE)."""
    found = shutil.which(name)
    if not found:
        sys.exit(f"'{name}' was not found on PATH. Install a JDK (e.g. Temurin 17+) and make sure its bin folder is on PATH.")
    return found


def javap_batch(flags, files):
    """Run javap over many files; split its output per class on column-0 '}' lines."""
    res = {}

    def chunk(fs):
        out = run([JAVAP] + [f"-J{o}" for o in UTF8_JVM] + flags + fs).stdout
        blocks, cur = [], []
        for line in out.splitlines():
            cur.append(line)
            if line == "}":
                blocks.append("\n".join(cur)); cur = []
        if len(blocks) != len(fs):  # something failed: fall back to one call per file
            return {f: run([JAVAP] + [f"-J{o}" for o in UTF8_JVM] + flags + [f]).stdout for f in fs}
        return dict(zip(fs, blocks))

    chunks = [files[i:i + BATCH] for i in range(0, len(files), BATCH)]
    with ThreadPoolExecutor(4) as ex:
        for d in ex.map(chunk, chunks):
            res.update(d)
    return res


def norm_disasm(t):
    t = re.sub(r"#\d+(,\s*\d+)?", "#", t)
    return "\n".join(l for l in t.splitlines() if not l.startswith("Compiled from"))


def api_lines(t):
    return [l.strip() for l in t.splitlines()
            if l.strip() and l.strip() not in ("{", "}") and not l.startswith("Compiled from")]


def is_public_header(h):
    return bool(h) and h.startswith(("public ", "protected "))


def supertypes(h):
    """Raw supertype names from a javap class header (generics stripped)."""
    m = re.search(r"\b(?:extends|implements)\s+(.*?)\s*\{?$", h or "")
    if not m:
        return set()
    t = m.group(1)
    while "<" in t:  # strip generic arguments, innermost first
        t2 = re.sub(r"<[^<>]*>", "", t)
        if t2 == t:
            break
        t = t2
    return {x.strip() for x in re.split(r",|\bimplements\b|\bextends\b", t) if x.strip()}


def cfr_batch(cfr, files, outdir):
    for i in range(0, len(files), BATCH):
        run([JAVA] + UTF8_JVM + ["-jar", cfr] + files[i:i + BATCH] +
            ["--outputdir", outdir, "--silent", "true", "--comments", "false", "--showversion", "false"], timeout=1800)


def clean_src(s):
    s = re.sub(r"^\s*/\*.*?\*/\s*", "", s, count=1, flags=re.S)  # CFR header comment
    lines = s.splitlines()
    return lines[:MAX_LINES] + ([f"// … truncated after {MAX_LINES} lines"] if len(lines) > MAX_LINES else [])


def diff_rows(a, b):
    rows = []
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            rows += [["=", i1 + k + 1, j1 + k + 1] for k in range(i2 - i1)]
        elif tag == "delete":
            rows += [["-", i + 1, 0] for i in range(i1, i2)]
        elif tag == "insert":
            rows += [["+", 0, j + 1] for j in range(j1, j2)]
        else:
            n, m = i2 - i1, j2 - j1
            for k in range(max(n, m)):
                o, nn = (i1 + k + 1 if k < n else 0), (j1 + k + 1 if k < m else 0)
                rows.append(["~" if o and nn else ("-" if o else "+"), o, nn])
    return rows


def as_text(b, path):
    if b is None:
        return None
    if len(b) > 1024 * 1024 or b"\x00" in b[:8192]:
        return None
    if not (path.lower().endswith(TEXT_EXT) or path.endswith("MANIFEST.MF")):
        try:
            b.decode("utf-8")
        except UnicodeDecodeError:
            return None
    return b.decode("utf-8", "replace").replace("\r\n", "\n").splitlines()


def manifest(entries):
    raw = entries.get("META-INF/MANIFEST.MF", b"").decode("utf-8", "replace").replace("\r\n", "\n").replace("\n ", "")
    kv = {}
    for line in raw.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            kv.setdefault(k.strip(), v.strip())
    return kv


def maven_coords(entries):
    out = {}
    for p, b in entries.items():
        if p.endswith("pom.properties"):
            kv = dict(l.split("=", 1) for l in b.decode("utf-8", "replace").splitlines() if "=" in l and not l.startswith("#"))
            out[f"{kv.get('groupId', '?')}:{kv.get('artifactId', '?')}"] = kv.get("version", "?").strip()
    return out


# ---------------------------------------------------------------- compare
def compare(a):
    global JAVA, JAVAP
    JAVAP = tool("javap")
    cfr = None if a.no_cfr else (a.cfr or (default_cfr() if os.path.exists(default_cfr()) else None))
    if cfr:
        JAVA = tool("java")
        if not os.path.isfile(cfr):
            sys.exit(f"CFR jar not found: {cfr}. Run 'fetch-cfr' or pass --no-cfr.")
    a.cfr = cfr
    raw = {}
    for k, p in (("old", a.old), ("new", a.new)):
        with open(p, "rb") as f:
            raw[k] = f.read()
    REAL = {"old": {}, "new": {}}
    E = {k: read_jar(v, real=REAL[k]) for k, v in raw.items()}
    work = tempfile.mkdtemp(prefix="jarcmp-")
    try:
        po, pn = set(E["old"]), set(E["new"])
        added, removed = pn - po, po - pn
        changed = {p for p in po & pn if sha(E["old"][p]) != sha(E["new"][p])}
        unchanged = len(po & pn) - len(changed)

        # ---- classes, grouped by top-level class
        members = {"old": {}, "new": {}}
        for side in members:
            for p in E[side]:
                if is_class(p):
                    members[side].setdefault(group_key(p), []).append(p)
        touched = {group_key(p) for p in (added | removed | changed) if is_class(p)}

        # write every class file we may need to disk (safe paths)
        fpath = {"old": {}, "new": {}}
        for side in fpath:
            for g in touched:
                for p in members[side].get(g, []):
                    dst = os.path.join(work, side, "cls", sha(p.encode())[:16] + ".class")
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    with open(dst, "wb") as fh:
                        fh.write(E[side][p])
                    fpath[side][p] = dst

        # bytecode comparison for changed class files, API for changed/removed/added
        dis = {s: javap_batch(["-c", "-p"], [fpath[s][p] for p in changed if is_class(p)]) for s in fpath}
        api_files = {"old": [fpath["old"][p] for p in changed | removed if is_class(p) and p in fpath["old"]],
                     "new": [fpath["new"][p] for p in changed | added if is_class(p) and p in fpath["new"]]}
        api = {s: javap_batch(["-protected"], api_files[s]) for s in fpath}

        groups = []
        for g in sorted(touched, key=lambda g: (g[0], g[1])):
            o_m, n_m = members["old"].get(g, []), members["new"].get(g, [])
            if not o_m:
                cat = "added"
            elif not n_m:
                cat = "removed"
            else:
                logic = set(o_m) ^ set(n_m)
                logic |= {p for p in set(o_m) & set(n_m) if p in changed and
                          norm_disasm(dis["old"].get(fpath["old"][p], "")) != norm_disasm(dis["new"].get(fpath["new"][p], ""))}
                cat = "logic" if logic else "bytecode"
            groups.append({"key": g, "cat": cat, "old_members": o_m, "new_members": n_m})

        # breaking API + additions
        breaking, additions = [], []
        for p in sorted(changed | removed):
            if not is_class(p):
                continue
            cname = dotted(split_class_path(p)[1][:-6])
            o = api_lines(api["old"].get(fpath["old"].get(p, ""), ""))
            ho = o[0] if o else ""
            if p in removed:
                if is_public_header(ho):
                    breaking.append({"class": cname, "member": "(entire public class removed)", "group": group_key(p)})
                continue
            n = api_lines(api["new"].get(fpath["new"].get(p, ""), ""))
            hn = n[0] if n else ""
            if not is_public_header(ho):  # package-private before: nothing callers could depend on
                if is_public_header(hn):
                    additions.append({"class": cname, "member": "(class is now public)"})
                continue
            if not is_public_header(hn):
                breaking.append({"class": cname, "member": "(class is no longer public)", "group": group_key(p)})
                continue
            for t in sorted(supertypes(ho) - supertypes(hn)):
                breaking.append({"class": cname, "member": f"(no longer extends/implements {t})", "group": group_key(p)})
            for m in sorted(set(o[1:]) - set(n[1:])):
                breaking.append({"class": cname, "member": m, "group": group_key(p)})
            for m in sorted(set(n[1:]) - set(o[1:])):
                additions.append({"class": cname, "member": m})

        # ---- decompile (or disassemble) the touched groups
        src = {"old": {}, "new": {}}
        for side in ("old", "new"):
            want = [g for g in groups if (g["old_members"] if side == "old" else g["new_members"])]
            capped = {"added": 0, "removed": 0}
            todo = []
            for g in want:
                if g["cat"] in capped:
                    capped[g["cat"]] += 1
                    if capped[g["cat"]] > MAX_ADDED_DECOMPILE:
                        continue
                todo.append(g)
            if a.cfr:
                by_container = {}
                for g in todo:
                    by_container.setdefault(g["key"][0], []).extend(
                        fpath[side][p] for p in (g["old_members"] if side == "old" else g["new_members"]))
                for i, (container, files) in enumerate(by_container.items()):
                    out = os.path.join(work, side, "src", str(i))
                    cfr_batch(a.cfr, files, out)
                    for g in todo:
                        if g["key"][0] == container:
                            f = os.path.join(out, g["key"][1] + ".java")
                            if os.path.exists(f):
                                src[side][g["key"]] = clean_src(open(f, encoding="utf-8", errors="replace").read())
            for g in todo:  # fallback: disassembly when CFR is absent or failed
                if g["key"] not in src[side]:
                    files = [fpath[side][p] for p in sorted(g["old_members"] if side == "old" else g["new_members"])]
                    txt = javap_batch(["-c", "-p"], files)
                    src[side][g["key"]] = clean_src("\n\n".join(norm_disasm(txt.get(f, "")) for f in files))

        bad_by_group = {}
        for b in breaking:
            bad_by_group.setdefault(b["group"], []).append(b["member"] if b["member"].startswith("(") else f"{b['class'].rsplit('.', 1)[-1]}: {b['member']}")

        entries = []
        for g in groups:
            key = g["key"]
            old, new = src["old"].get(key), src["new"].get(key)
            rows = diff_rows(old or [], new or []) if (old is not None or new is not None) else None
            plus = sum(r[0] in "+~" for r in rows) if rows else 0
            minus = sum(r[0] in "-~" for r in rows) if rows else 0
            ms = [m for m in (g["new_members"] or g["old_members"])]
            majors = {s: {class_major(E[s][p]) for p in (g["old_members"] if s == "old" else g["new_members"])} for s in ("old", "new")}
            cont = key[0]
            if "!/" in cont:  # show real nested jar names, e.g. lib/dep-1.0.jar → lib/dep-1.1.jar
                outer = cont[:cont.rfind("!/")]
                ro, rn = REAL["old"].get(outer), REAL["new"].get(outer)
                label = (ro if ro == rn or not rn else rn if not ro else f"{ro} → {rn.rsplit('/', 1)[-1]}")
                rest = cont[cont.rfind("!/") + 2:]
                cont = (label or outer) + (" › " + rest.rstrip("/") if rest else "")
            entries.append({
                "id": "c" + sha(("|".join(key)).encode())[:10], "kind": "class", "cat": g["cat"],
                "name": dotted(key[1]), "container": cont, "lang": "java" if a.cfr else "javap",
                "old": old, "new": new, "rows": rows, "plus": plus, "minus": minus,
                "members": len(ms), "breaking": bad_by_group.get(key, []),
                "java": [java_version(max(filter(None, majors[s]), default=0)) for s in ("old", "new")],
                "note": None if (old is not None or new is not None) else "Not decompiled (limit reached).",
            })

        # ---- resources
        for p in sorted(added | removed | changed):
            if is_class(p) or is_nested(p) or p.endswith("module-info.class"):
                continue
            cat = "res-added" if p in added else "res-removed" if p in removed else "res-changed"
            o, n = E["old"].get(p), E["new"].get(p)
            to, tn = as_text(o, p), as_text(n, p)
            textual = (o is None or to is not None) and (n is None or tn is not None)
            rows = diff_rows(to or [], tn or []) if textual else None
            entries.append({
                "id": "r" + sha(p.encode())[:10], "kind": "resource", "cat": cat, "name": p, "container": "",
                "lang": "text", "old": to if textual else None, "new": tn if textual else None, "rows": rows,
                "plus": sum(r[0] in "+~" for r in rows) if rows else 0, "minus": sum(r[0] in "-~" for r in rows) if rows else 0,
                "breaking": [], "members": 1, "java": None,
                "note": None if textual else f"Binary file: {len(o) if o else 0:,} → {len(n) if n else 0:,} bytes"
                        + (f" · SHA-256 {sha(o)[:12]}… → {sha(n)[:12]}…" if o and n else ""),
            })

        mo, mn = manifest(E["old"]), manifest(E["new"])
        co, cn = maven_coords(E["old"]), maven_coords(E["new"])
        nested = {k: {p for p in E[k] if is_nested(p)} for k in E}

        def targets(side):
            t = {}
            for p, b in E[side].items():
                if is_class(p):
                    v = java_version(class_major(b)); t[v] = t.get(v, 0) + 1
            return t

        cats = [e["cat"] for e in entries]
        report = {
            "generated": datetime.datetime.now().isoformat(timespec="seconds"),
            "decompiler": "CFR" if a.cfr else "javap disassembly (no decompiler)",
            "old": {"file": os.path.basename(a.old), "size": len(raw["old"]), "sha256": sha(raw["old"]), "entries": len(E["old"]), "targets": targets("old")},
            "new": {"file": os.path.basename(a.new), "size": len(raw["new"]), "sha256": sha(raw["new"]), "entries": len(E["new"]), "targets": targets("new")},
            "identical": raw["old"] == raw["new"],
            "counts": {"logic": cats.count("logic"), "bytecode": cats.count("bytecode"), "added": cats.count("added"),
                       "removed": cats.count("removed"), "res-changed": cats.count("res-changed"),
                       "res-added": cats.count("res-added"), "res-removed": cats.count("res-removed"),
                       "breaking": len(breaking), "unchanged_entries": unchanged},
            "breaking": [{k: v for k, v in b.items() if k != "group"} | {"id": "c" + sha(("|".join(b["group"])).encode())[:10]} for b in breaking],
            "additions": additions,
            "manifest": [{"key": k, "old": mo.get(k), "new": mn.get(k)} for k in sorted(set(mo) | set(mn)) if mo.get(k) != mn.get(k)],
            "dependencies": [{"artifact": k, "old": co.get(k), "new": cn.get(k)} for k in sorted(set(co) | set(cn)) if co.get(k) != cn.get(k)],
            "nested": {"added": sorted(REAL["new"].get(p, p) for p in nested["new"] - nested["old"]),
                       "removed": sorted(REAL["old"].get(p, p) for p in nested["old"] - nested["new"]),
                       "changed": sorted(REAL["old"].get(p, p) + ("  →  " + REAL["new"].get(p, p) if REAL["old"].get(p, p) != REAL["new"].get(p, p) else "")
                                         for p in nested["old"] & nested["new"] if p in changed)},
            "entries": entries,
            "analysis": None,
        }
        os.makedirs(a.out, exist_ok=True)
        write_text(os.path.join(a.out, "report.json"), json.dumps(report))
        write_outputs(a.out, report)
        print(json.dumps(report["counts"], indent=2))
        print("Wrote", os.path.join(a.out, "report.html"), "and report.md")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def write_text(path, text):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def read_text(path):
    with open(path, encoding="utf-8-sig") as f:  # -sig: tolerate a BOM from Windows editors
        return f.read()


def risk(r):
    c = r["counts"]
    return "HIGH" if c["breaking"] else "MEDIUM" if (c["logic"] or c["removed"] or r["dependencies"]) else "LOW"


# ---------------------------------------------------------------- outputs
def write_outputs(out, r):
    write_text(os.path.join(out, "report.md"), render_md(r))
    data = json.dumps(r, separators=(",", ":")).replace("<", "\\u003c")  # safe inside <script>
    title = html.escape(f"JAR Compare · {r['old']['file']} → {r['new']['file']}")
    page = HTML.replace("__TITLE__", title).replace("__DATA__", data)
    write_text(os.path.join(out, "report.html"), page)


def render_cmd(a):
    r = json.loads(read_text(os.path.join(a.dir, "report.json")))
    if a.summary:
        text = read_text(a.summary)
        try:
            s = json.loads(text)
        except json.JSONDecodeError:
            # common slip: a lone backslash (e.g. a Windows path or "A\B") inside a string
            s = json.loads(re.sub(r'\\(?![\\/"bfnrtu])', r"\\\\", text))
        if s.get("verdict") not in ("SAFE TO SHIP", "REVIEW NEEDED", "BREAKING"):
            sys.exit("summary.json: verdict must be SAFE TO SHIP, REVIEW NEEDED or BREAKING")
        r["analysis"] = {"verdict": s["verdict"], "reason": s.get("reason", ""), "summary": s.get("summary", ""),
                         "notable": s.get("notable", [])}
        write_text(os.path.join(a.dir, "report.json"), json.dumps(r))
    write_outputs(a.dir, r)
    print("Rendered", os.path.join(a.dir, "report.html"))


def md_tbl(rows, cols):
    if not rows:
        return "_None._\n"
    s = "| " + " | ".join(h for h, _ in cols) + " |\n|" + "---|" * len(cols) + "\n"
    for x in rows:
        s += "| " + " | ".join(str(f(x)).replace("|", "\\|") for _, f in cols) + " |\n"
    return s


def md_list(items, cap=200):
    if not items:
        return "_None._\n"
    return "".join(f"- `{i}`\n" for i in items[:cap]) + (f"- … and {len(items) - cap} more\n" if len(items) > cap else "")


def render_md(r):
    c, o, n, an = r["counts"], r["old"], r["new"], r.get("analysis")
    E = r["entries"]
    by = lambda *cs: [e for e in E if e["cat"] in cs]
    summary = an["summary"] + ("\n\n**Notable logic changes**\n" + "".join(f"- {x}\n" for x in an["notable"]) if an and an["notable"] else "") if an else "<!-- SUMMARY: not yet written -->"
    verdict = f"**{an['verdict']}** — {an['reason']}" if an else "<!-- VERDICT: not yet written -->"
    jt = lambda d: ", ".join(f"Java {k}: {v}" for k, v in sorted(d.items())) or "–"
    return f"""# JAR Comparison Report

**Old:** `{o['file']}` · **New:** `{n['file']}`
**Generated:** {r['generated']} · **Decompiler:** {r['decompiler']} · Interactive view: `report.html`

## 1. Summary
{summary}

## 2. Verdict
{verdict}
**Automated risk level:** {risk(r)}

## 3. At a glance
| Metric | Count |
|---|---|
| Classes with logic changes | {c['logic']} |
| Classes changed (bytecode only) | {c['bytecode']} |
| Classes added / removed | {c['added']} / {c['removed']} |
| Breaking API changes | {c['breaking']} |
| Resources changed / added / removed | {c['res-changed']} / {c['res-added']} / {c['res-removed']} |
| Unchanged entries | {c['unchanged_entries']} |

## 4. Breaking API changes
{md_tbl(r['breaking'], [("Class", lambda x: f"`{x['class']}`"), ("Removed / changed member", lambda x: f"`{x['member']}`")])}
## 5. Changed classes
{md_tbl(by('logic', 'bytecode'), [("Class", lambda x: f"`{x['name']}`" + (f" (in `{x['container']}`)" if x['container'] else "")), ("Change", lambda x: "logic" if x['cat'] == 'logic' else "bytecode-only"), ("Lines +/−", lambda x: f"+{x['plus']} / −{x['minus']}"), ("Java", lambda x: x['java'][0] if x['java'][0] == x['java'][1] else f"{x['java'][0]} → {x['java'][1]}")])}
**New public API**
{md_list([f"{x['class']}: {x['member']}" for x in r['additions']])}
## 6. Added and removed classes
**Added ({c['added']})**
{md_list([e['name'] for e in by('added')])}
**Removed ({c['removed']})**
{md_list([e['name'] for e in by('removed')])}
## 7. Build metadata
**Manifest changes**
{md_tbl(r['manifest'], [("Key", lambda x: f"`{x['key']}`"), ("Old", lambda x: x['old'] or "–"), ("New", lambda x: x['new'] or "–")])}
**Bundled dependency versions**
{md_tbl(r['dependencies'], [("Artifact", lambda x: f"`{x['artifact']}`"), ("Old", lambda x: x['old'] or "–"), ("New", lambda x: x['new'] or "–")])}
**Class file targets:** old — {jt(o['targets'])}; new — {jt(n['targets'])}

## 8. Nested JARs
**Changed**
{md_list(r['nested']['changed'])}**Added**
{md_list(r['nested']['added'])}**Removed**
{md_list(r['nested']['removed'])}
## 9. Resources
**Changed**
{md_list([e['name'] for e in by('res-changed')])}**Added**
{md_list([e['name'] for e in by('res-added')])}**Removed**
{md_list([e['name'] for e in by('res-removed')])}
## 10. Files and integrity
| | Old | New |
|---|---|---|
| File | `{o['file']}` | `{n['file']}` |
| Size | {o['size']:,} bytes | {n['size']:,} bytes |
| Entries | {o['entries']} | {n['entries']} |
| SHA-256 | `{o['sha256']}` | `{n['sha256']}` |

_Analysis ran locally with javap{" and CFR" if r['decompiler'] == "CFR" else ""}; no JAR content was sent to any external service._
"""


HTML = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; connect-src 'none'; form-action 'none'; base-uri 'none'">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>
:root{--bg:#fbfbfa;--panel:#fff;--line:#e6e4df;--text:#1f1e1c;--dim:#6f6c66;--accent:#3b5bdb;
--add:#e6f4ea;--addS:#b7e1c1;--del:#fce8e6;--delS:#f5b8b1;--hunk:#f1f0ec;--k:#a3245c;--s:#2a7a3b;--c:#8a877f;--n:#b35c00;--t:#2457a6;--a:#7a4cc2;
--logic:#c2410c;--byte:#7a7a7a;--added:#15803d;--removed:#b91c1c;--res:#2457a6;--brk:#b91c1c}
[data-theme=dark]{--bg:#161615;--panel:#1e1e1c;--line:#33322f;--text:#e8e6e1;--dim:#9a978f;--accent:#8ea2ff;
--add:#16301f;--addS:#245c35;--del:#3a1d1b;--delS:#6e2c27;--hunk:#252523;--k:#ff8fb8;--s:#8fd19e;--c:#85827b;--n:#ffb46b;--t:#8ab4ff;--a:#c9a4ff;
--logic:#fb923c;--byte:#a3a3a3;--added:#4ade80;--removed:#f87171;--res:#8ab4ff;--brk:#f87171}
[hidden]{display:none!important}*{box-sizing:border-box}html,body{margin:0;height:100%}
body{font:14px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--text);display:flex;flex-direction:column}
code,.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12.5px}
header{display:flex;align-items:center;gap:14px;padding:10px 18px;border-bottom:1px solid var(--line);background:var(--panel)}
header h1{font-size:15px;margin:0;font-weight:650;letter-spacing:.2px}
header .files{color:var(--dim);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pill{padding:3px 10px;border-radius:999px;font-weight:650;font-size:12px;white-space:nowrap;border:1px solid currentColor}
.v-SAFE{color:var(--added)}.v-REVIEW{color:var(--logic)}.v-BREAKING{color:var(--brk)}
.sp{flex:1}
button{font:inherit;color:inherit;background:var(--panel);border:1px solid var(--line);border-radius:6px;padding:4px 10px;cursor:pointer}
button:hover{border-color:var(--dim)}button.on{background:var(--text);color:var(--panel);border-color:var(--text)}
nav.tabs{display:flex;gap:2px;padding:0 18px;border-bottom:1px solid var(--line);background:var(--panel)}
nav.tabs button{border:0;border-bottom:2px solid transparent;border-radius:0;padding:9px 12px;background:none;color:var(--dim)}
nav.tabs button.on{color:var(--text);border-bottom-color:var(--accent);background:none}
main{flex:1;min-height:0;display:flex}
#changes aside{width:340px;min-width:240px;border-right:1px solid var(--line);display:flex;flex-direction:column;background:var(--panel)}
#q{margin:12px 12px 8px;padding:7px 10px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--text);font:inherit}
.chips{display:flex;flex-wrap:wrap;gap:6px;padding:0 12px 10px;border-bottom:1px solid var(--line)}
.chip{font-size:12px;padding:2px 9px;border-radius:999px}
.chip b{font-weight:600;margin-left:3px;color:var(--dim)}.chip.on b{color:inherit}
#list{overflow:auto;flex:1}
.item{display:flex;align-items:center;gap:8px;padding:6px 12px;cursor:pointer;border-left:3px solid transparent}
.item:hover{background:var(--hunk)}.item.sel{background:var(--hunk);border-left-color:var(--accent)}
.badge{width:18px;height:18px;border-radius:4px;display:inline-grid;place-items:center;font:700 11px ui-monospace,monospace;color:#fff;flex:none}
.b-logic{background:var(--logic)}.b-bytecode{background:var(--byte)}.b-added,.b-res-added{background:var(--added)}.b-removed,.b-res-removed{background:var(--removed)}.b-res-changed{background:var(--res)}
.nm{flex:1;min-width:0}.nm .nn{display:block;font-weight:560;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.nm .pp{display:block;font-size:11.5px;color:var(--dim);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.st{font:12px ui-monospace,monospace;white-space:nowrap}.st .a{color:var(--added)}.st .d{color:var(--removed)}
.warn{color:var(--brk);font-weight:700}
.group{padding:10px 12px 4px;font-size:11px;font-weight:650;text-transform:uppercase;letter-spacing:.6px;color:var(--dim)}
#viewer{flex:1;min-width:0;display:flex;flex-direction:column}
.vh{display:flex;align-items:center;gap:10px;padding:10px 16px;border-bottom:1px solid var(--line);background:var(--panel);flex-wrap:wrap}
.vh .vt{font-weight:650;word-break:break-all}.vh .vc{color:var(--dim);font-size:12px}
.notice{margin:10px 16px 0;padding:8px 12px;border-radius:6px;border:1px solid var(--line);background:var(--panel);font-size:13px}
.notice.brk{border-color:var(--brk)}.notice ul{margin:4px 0 0;padding-left:18px}
.code{flex:1;overflow:auto;margin-top:10px;border-top:1px solid var(--line)}
table.d{border-collapse:collapse;width:100%;table-layout:fixed}
table.d td{padding:0 8px;vertical-align:top;white-space:pre-wrap;word-break:break-all;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12.5px;line-height:1.55}
td.ln{width:52px;text-align:right;color:var(--dim);user-select:none;padding-right:10px!important;font-size:11.5px!important}
td.del{background:var(--del)}td.add{background:var(--add)}td.lnd{background:var(--del)}td.lna{background:var(--add)}
td.emp{background:repeating-linear-gradient(135deg,transparent 0 6px,var(--hunk) 6px 7px)}
td.sep{border-left:1px solid var(--line)}
mark.x{background:var(--delS);color:inherit;border-radius:2px}td.add mark.x{background:var(--addS)}
tr.fold td{background:var(--hunk);color:var(--dim);cursor:pointer;text-align:center;font-family:system-ui,sans-serif;font-size:12px;padding:3px}
tr.fold:hover td{color:var(--text)}
.tk{color:var(--k);font-weight:560}.ts{color:var(--s)}.tc{color:var(--c);font-style:italic}.tn{color:var(--n)}.tt{color:var(--t)}.ta{color:var(--a)}
.empty{margin:auto;color:var(--dim);text-align:center;padding:40px}
#report{overflow:auto;display:block}
.wrap{max-width:1050px;margin:0 auto;padding:22px 24px 60px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:16px 18px;margin-bottom:16px}
.card h2{font-size:15px;margin:0 0 10px}
.verdict{display:flex;gap:12px;align-items:center;margin-bottom:10px}.verdict .pill{font-size:13px;padding:4px 12px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px}
.stat{border:1px solid var(--line);border-radius:8px;padding:10px 12px;cursor:pointer}.stat:hover{border-color:var(--dim)}
.stat .v{font-size:22px;font-weight:650}.stat .l{color:var(--dim);font-size:12px}
table.t{border-collapse:collapse;width:100%}table.t th,table.t td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top}
table.t th{font-size:12px;color:var(--dim);font-weight:600}
a.lnk{color:var(--accent);cursor:pointer;text-decoration:none}a.lnk:hover{text-decoration:underline}
.muted{color:var(--dim)}.foot{color:var(--dim);font-size:12px;text-align:center;margin-top:24px}
kbd{font:11px ui-monospace,monospace;border:1px solid var(--line);border-bottom-width:2px;border-radius:4px;padding:0 4px}
</style></head><body>
<header><h1>JAR Compare</h1><span class="files mono" id="files"></span><span class="sp"></span><span id="vpill"></span>
<button id="theme" title="Toggle light/dark theme">Theme</button></header>
<nav class="tabs"><button data-tab="changes" class="on" id="tabC">Changes</button><button data-tab="report">Report</button></nav>
<main id="changes"><aside><input id="q" placeholder="Filter by class or path…" autocomplete="off"><div class="chips" id="chips"></div><div id="list"></div></aside>
<section id="viewer"><div class="empty">Select a file on the left.</div></section></main>
<main id="report" hidden><div class="wrap" id="rep"></div></main>
<script id="data" type="application/json">__DATA__</script>
<script>
(function(){
"use strict";
const D=JSON.parse(document.getElementById('data').textContent);
const $=(s,e=document)=>e.querySelector(s);
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const store={get(k){try{return localStorage.getItem(k)}catch(e){return null}},set(k,v){try{localStorage.setItem(k,v)}catch(e){}}};
const CAT={logic:['M','Modified (logic)'],bytecode:['B','Bytecode only'],added:['A','Added class'],removed:['D','Removed class'],
 'res-changed':['R','Resource changed'],'res-added':['A','Resource added'],'res-removed':['D','Resource removed']};
const ORDER=['logic','removed','added','bytecode','res-changed','res-added','res-removed'];
const FILTERS=[['all','All',e=>true],['breaking','Breaking',e=>e.breaking.length],['logic','Logic',e=>e.cat==='logic'],
 ['added','Added',e=>e.cat==='added'],['removed','Removed',e=>e.cat==='removed'],['bytecode','Bytecode only',e=>e.cat==='bytecode'],
 ['res','Resources',e=>e.kind==='resource']];
let filter='all',query='',cur=null,split=store.get('jc.split')!=='0',full=false,opened=new Set();
const byId={};D.entries.forEach(e=>byId[e.id]=e);
D.entries.sort((a,b)=>ORDER.indexOf(a.cat)-ORDER.indexOf(b.cat)||a.name.localeCompare(b.name));

// theme
const prefersDark=window.matchMedia&&matchMedia('(prefers-color-scheme: dark)').matches;
function setTheme(t){document.documentElement.dataset.theme=t;store.set('jc.theme',t)}
setTheme(store.get('jc.theme')||(prefersDark?'dark':'light'));
$('#theme').onclick=()=>setTheme(document.documentElement.dataset.theme==='dark'?'light':'dark');

// header
$('#files').textContent=D.old.file+'  →  '+D.new.file;
const an=D.analysis;
const vText=an?an.verdict:('Risk: '+({HIGH:'High',MEDIUM:'Medium',LOW:'Low'})[risk()]);
const vCls=an?('v-'+an.verdict.split(' ')[0]):({HIGH:'v-BREAKING',MEDIUM:'v-REVIEW',LOW:'v-SAFE'})[risk()];
$('#vpill').innerHTML='<span class="pill '+vCls+'" title="'+esc(an?an.reason:'Automated estimate; no analyst verdict yet')+'">'+esc(vText)+'</span>';
function risk(){const c=D.counts;return c.breaking?'HIGH':(c.logic||c.removed||D.dependencies.length)?'MEDIUM':'LOW'}
$('#tabC').textContent='Changes ('+D.entries.length+')';

// tabs
document.querySelectorAll('nav.tabs button').forEach(b=>b.onclick=()=>tab(b.dataset.tab));
function tab(t){document.querySelectorAll('nav.tabs button').forEach(b=>b.classList.toggle('on',b.dataset.tab===t));
 $('#changes').hidden=t!=='changes';$('#report').hidden=t!=='report'}

// sidebar
function visible(){const f=FILTERS.find(x=>x[0]===filter)[2];const q=query.toLowerCase();
 return D.entries.filter(e=>f(e)&&(!q||(e.name+' '+e.container).toLowerCase().includes(q)))}
function chips(){$('#chips').innerHTML=FILTERS.map(([k,l,f])=>{const n=D.entries.filter(f).length;
 return (n||k==='all')?'<button class="chip'+(k===filter?' on':'')+'" data-f="'+k+'">'+l+'<b>'+n+'</b></button>':''}).join('');
 document.querySelectorAll('.chip').forEach(b=>b.onclick=()=>{filter=b.dataset.f;chips();list()})}
function list(){const v=visible();let html='',last=null;
 for(const e of v){const g=e.kind==='resource'?'Resources':CAT[e.cat][1].replace(' class','')+(e.kind==='class'?' classes':'');
  if(g!==last){html+='<div class="group">'+esc(g)+'</div>';last=g}
  const nm=e.kind==='class'?e.name.split('.').pop():e.name.split('/').pop();
  const pth=e.kind==='class'?e.name.split('.').slice(0,-1).join('.')+(e.container?'  ·  '+e.container:''):e.name;
  html+='<div class="item'+(cur&&cur.id===e.id?' sel':'')+'" data-id="'+e.id+'"><span class="badge b-'+e.cat+'">'+CAT[e.cat][0]+'</span>'+
   '<span class="nm"><span class="nn">'+esc(nm)+(e.breaking.length?' <span class="warn" title="Breaking API change">⚠</span>':'')+'</span><span class="pp">'+esc(pth||'(default package)')+'</span></span>'+
   '<span class="st">'+(e.rows&&(e.plus||e.minus||e.cat!=='bytecode')?'<span class="a">+'+e.plus+'</span> <span class="d">−'+e.minus+'</span>':'')+'</span></div>'}
 $('#list').innerHTML=html||'<div class="empty">No matches.</div>';
 document.querySelectorAll('.item').forEach(d=>d.onclick=()=>open(d.dataset.id))}
$('#q').oninput=e=>{query=e.target.value;list()};

// syntax highlighting
const KW=new Set('abstract assert boolean break byte case catch char class const continue default do double else enum extends final finally float for goto if implements import instanceof int interface long native new package private protected public return short static strictfp super switch synchronized this throw throws transient try void volatile while var record sealed permits yield true false null'.split(' '));
const TOK=/(\/\/.*$|\/\*.*?(?:\*\/|$)|^\s*\*.*$)|("(?:[^"\\]|\\.)*"?|'(?:[^'\\]|\\.)*'?)|(@[A-Za-z_][\w.]*)|\b(0x[0-9a-fA-F_]+[lL]?|\d[\d_]*(?:\.\d+)?[lLfFdD]?)\b|([A-Za-z_$][\w$]*)/g;
function hl(s,lang){if(lang!=='java'||s.length>2000)return esc(s);let o='',last=0,m;TOK.lastIndex=0;
 while((m=TOK.exec(s))){o+=esc(s.slice(last,m.index));const t=m[0];
  o+=m[1]?'<span class="tc">'+esc(t)+'</span>':m[2]?'<span class="ts">'+esc(t)+'</span>':m[3]?'<span class="ta">'+esc(t)+'</span>':
     m[4]?'<span class="tn">'+t+'</span>':KW.has(t)?'<span class="tk">'+t+'</span>':/^[A-Z]/.test(t)?'<span class="tt">'+esc(t)+'</span>':esc(t);
  last=TOK.lastIndex}
 return o+esc(s.slice(last))}
function pair(a,b,lang){let p=0;const n=Math.min(a.length,b.length);while(p<n&&a[p]===b[p])p++;
 let s=0;while(s<n-p&&a[a.length-1-s]===b[b.length-1-s])s++;
 while(p>0&&/\w/.test(a[p-1]))p--;
 const f=(x)=>{const mid=x.slice(p,x.length-s);return hl(x.slice(0,p),lang)+(mid?'<mark class="x">'+hl(mid,lang)+'</mark>':'')+hl(x.slice(x.length-s),lang)};
 return (a.trim()===b.trim()||!a.trim()||!b.trim())?[hl(a,lang),hl(b,lang)]:[f(a),f(b)]}

// viewer
function open(id,push){const e=byId[id];if(!e)return;cur=e;full=false;opened=new Set();
 document.querySelectorAll('.item').forEach(d=>d.classList.toggle('sel',d.dataset.id===id));
 const it=document.querySelector('.item.sel');if(it)it.scrollIntoView({block:'nearest'});
 if(push!==false)history.replaceState(null,'','#'+id);tab('changes');draw()}
function draw(){const e=cur,v=$('#viewer');
 let h='<div class="vh"><span class="badge b-'+e.cat+'">'+CAT[e.cat][0]+'</span><span class="vt mono">'+esc(e.name)+'</span>'+
  (e.container?'<span class="vc">in '+esc(e.container)+'</span>':'')+'<span class="vc">'+CAT[e.cat][1]+'</span>'+
  (e.rows?'<span class="st"><span class="a">+'+e.plus+'</span> <span class="d">−'+e.minus+'</span></span>':'')+
  (e.java&&e.java[0]!==e.java[1]&&e.java[0]!=='?'&&e.java[1]!=='?'?'<span class="vc">Java '+e.java[0]+' → '+e.java[1]+'</span>':'')+
  '<span class="sp"></span>'+(e.rows&&e.old&&e.new?'<button id="bs" class="'+(split?'on':'')+'">Split</button><button id="bu" class="'+(split?'':'on')+'">Unified</button><button id="bf" class="'+(full?'on':'')+'">Full file</button>':'')+
  '<button id="bp" title="Previous (k)">↑</button><button id="bn" title="Next (j)">↓</button></div>';
 if(e.breaking.length)h+='<div class="notice brk"><b class="warn">⚠ Breaking API change</b> — callers compiled against the old JAR may fail:<ul>'+e.breaking.map(x=>'<li><code>'+esc(x)+'</code></li>').join('')+'</ul></div>';
 if(e.cat==='bytecode')h+='<div class="notice">The class file changed but its bytecode instructions are identical — only debug info, variable names or constant ordering differ (a rebuild). '+(e.plus||e.minus?'Differences below are decompiler artefacts.':'The decompiled source is identical.')+'</div>';
 if(e.lang==='javap')h+='<div class="notice">No decompiler was available, so this shows <code>javap</code> disassembly instead of Java source.</div>';
 if(e.note)h+='<div class="notice">'+esc(e.note)+'</div>';
 h+='<div class="code">'+(e.rows?table(e):'')+'</div>';v.innerHTML=h;
 const b=(id,f)=>{const x=$('#'+id);if(x)x.onclick=f};
 b('bs',()=>{split=true;store.set('jc.split','1');draw()});b('bu',()=>{split=false;store.set('jc.split','0');draw()});
 b('bf',()=>{full=!full;draw()});b('bp',()=>step(-1));b('bn',()=>step(1));
 v.querySelectorAll('tr.fold').forEach(r=>r.onclick=()=>{opened.add(+r.dataset.s);draw()})}
function table(e){const R=e.rows,O=e.old||[],N=e.new||[],L=e.lang,C=4,n=R.length;
 const one=!e.old||!e.new; // added/removed: show whole file
 const show=new Uint8Array(n);
 if(full||one||!R.some(r=>r[0]!=='='))show.fill(1);else{for(let i=0;i<n;i++)if(R[i][0]!=='=')for(let j=Math.max(0,i-C);j<=Math.min(n-1,i+C);j++)show[j]=1}
 let h='<table class="d">'+(split&&!one?'<colgroup><col style="width:52px"><col><col style="width:52px"><col></colgroup>':(one?'<colgroup><col style="width:52px"><col></colgroup>':'<colgroup><col style="width:52px"><col style="width:52px"><col></colgroup>'));
 let i=0;
 while(i<n){
  if(!show[i]){let j=i;while(j<n&&!show[j])j++;
   if(opened.has(i)){for(let k=i;k<j;k++)h+=row(R[k]);}else h+='<tr class="fold" data-s="'+i+'"><td colspan="4">⋯ Show '+(j-i)+' unchanged line'+(j-i>1?'s':'')+'</td></tr>';
   i=j;continue}
  h+=row(R[i]);i++}
 return h+'</table>';
 function row(r){const [op,a,b]=r,x=a?O[a-1]:'',y=b?N[b-1]:'';
  if(split&&!one){
   if(op==='=')return '<tr><td class="ln">'+a+'</td><td>'+hl(x,L)+'</td><td class="ln sep">'+b+'</td><td>'+hl(y,L)+'</td></tr>';
   if(op==='~'){const [p,q]=pair(x,y,L);return '<tr><td class="ln lnd">'+a+'</td><td class="del">'+p+'</td><td class="ln lna sep">'+b+'</td><td class="add">'+q+'</td></tr>'}
   if(op==='-')return '<tr><td class="ln lnd">'+a+'</td><td class="del">'+hl(x,L)+'</td><td class="ln emp sep"></td><td class="emp"></td></tr>';
   return '<tr><td class="ln emp"></td><td class="emp"></td><td class="ln lna sep">'+b+'</td><td class="add">'+hl(y,L)+'</td></tr>'}
  if(one)return op==='-'?'<tr><td class="ln lnd">'+a+'</td><td class="del">'+hl(x,L)+'</td></tr>':'<tr><td class="ln lna">'+b+'</td><td class="add">'+hl(y,L)+'</td></tr>';
  if(op==='=')return '<tr><td class="ln">'+a+'</td><td class="ln">'+b+'</td><td>'+hl(x,L)+'</td></tr>';
  if(op==='~'){const [p,q]=pair(x,y,L);return '<tr><td class="ln lnd">'+a+'</td><td class="ln lnd"></td><td class="del">'+p+'</td></tr><tr><td class="ln lna"></td><td class="ln lna">'+b+'</td><td class="add">'+q+'</td></tr>'}
  if(op==='-')return '<tr><td class="ln lnd">'+a+'</td><td class="ln lnd"></td><td class="del">'+hl(x,L)+'</td></tr>';
  return '<tr><td class="ln lna"></td><td class="ln lna">'+b+'</td><td class="add">'+hl(y,L)+'</td></tr>'}}
function step(d){const v=visible();if(!v.length)return;let i=cur?v.findIndex(e=>e.id===cur.id):-1;i=Math.max(0,Math.min(v.length-1,i+d));open(v[i].id)}
document.addEventListener('keydown',ev=>{if(ev.target.tagName==='INPUT')return;if(ev.key==='j')step(1);else if(ev.key==='k')step(-1);else if(ev.key==='/'){ev.preventDefault();$('#q').focus()}});

// report tab
function report(){const c=D.counts,o=D.old,n=D.new;
 const t=(rows,cols)=>rows.length?'<table class="t"><tr>'+cols.map(c=>'<th>'+c[0]+'</th>').join('')+'</tr>'+rows.map(r=>'<tr>'+cols.map(c=>'<td>'+c[1](r)+'</td>').join('')+'</tr>').join('')+'</table>':'<p class="muted">None.</p>';
 const lst=a=>a.length?'<ul>'+a.map(x=>'<li><code>'+esc(x)+'</code></li>').join('')+'</ul>':'<p class="muted">None.</p>';
 const link=(id,txt)=>'<a class="lnk" data-go="'+id+'">'+esc(txt)+'</a>';
 const tg=d=>Object.keys(d).sort().map(k=>'Java '+k+': '+d[k]).join(', ')||'–';
 let h='<div class="card"><div class="verdict"><span class="pill '+vCls+'">'+esc(vText)+'</span>'+(an?'<span>'+esc(an.reason)+'</span>':'<span class="muted">Automated estimate. No written verdict yet.</span>')+'</div>'+
  (an&&an.summary?'<p>'+esc(an.summary)+'</p>':'')+(an&&an.notable&&an.notable.length?'<b>Notable changes</b><ul>'+an.notable.map(x=>'<li>'+esc(x)+'</li>').join('')+'</ul>':'')+'</div>';
 const st=[['logic',c.logic,'Logic changes'],['breaking',c.breaking,'Breaking API'],['added',c.added,'Classes added'],['removed',c.removed,'Classes removed'],['bytecode',c.bytecode,'Bytecode only'],['res',c['res-changed']+c['res-added']+c['res-removed'],'Resources'],['all',c.unchanged_entries,'Unchanged entries']];
 h+='<div class="card"><h2>At a glance</h2><div class="grid">'+st.map(s=>'<div class="stat" data-f="'+s[0]+'"><div class="v">'+s[1]+'</div><div class="l">'+s[2]+'</div></div>').join('')+'</div></div>';
 h+='<div class="card"><h2>Breaking API changes</h2>'+t(D.breaking,[['Class',r=>link(r.id,r.class)],['Removed / changed member',r=>'<code>'+esc(r.member)+'</code>']])+'</div>';
 h+='<div class="card"><h2>New public API</h2>'+t(D.additions,[['Class',r=>'<code>'+esc(r.class)+'</code>'],['Member',r=>'<code>'+esc(r.member)+'</code>']])+'</div>';
 h+='<div class="card"><h2>Build metadata</h2><b>Manifest</b>'+t(D.manifest,[['Key',r=>'<code>'+esc(r.key)+'</code>'],['Old',r=>esc(r.old||'–')],['New',r=>esc(r.new||'–')]])+
  '<br><b>Bundled dependency versions</b>'+t(D.dependencies,[['Artifact',r=>'<code>'+esc(r.artifact)+'</code>'],['Old',r=>esc(r.old||'–')],['New',r=>esc(r.new||'–')]])+
  '<p><b>Class file targets</b> — old: '+tg(o.targets)+' · new: '+tg(n.targets)+'</p></div>';
 h+='<div class="card"><h2>Nested JARs</h2><b>Changed</b>'+lst(D.nested.changed)+'<b>Added</b>'+lst(D.nested.added)+'<b>Removed</b>'+lst(D.nested.removed)+'</div>';
 h+='<div class="card"><h2>Files and integrity</h2>'+t([['File',o.file,n.file],['Size',o.size.toLocaleString()+' bytes',n.size.toLocaleString()+' bytes'],['Entries',o.entries,n.entries],['SHA-256',o.sha256,n.sha256]],[['',r=>r[0]],['Old',r=>'<code>'+esc(r[1])+'</code>'],['New',r=>'<code>'+esc(r[2])+'</code>']])+
  '<p class="muted">Generated '+esc(D.generated)+' · Decompiler: '+esc(D.decompiler)+'</p></div>';
 h+='<p class="foot">Analysis ran locally. This page cannot make network requests (blocked by its Content-Security-Policy). Keys: <kbd>j</kbd>/<kbd>k</kbd> next/previous file, <kbd>/</kbd> search.</p>';
 $('#rep').innerHTML=h;
 document.querySelectorAll('[data-go]').forEach(a=>a.onclick=()=>open(a.dataset.go));
 document.querySelectorAll('.stat').forEach(s=>s.onclick=()=>{filter=s.dataset.f;chips();list();tab('changes');const v=visible();if(v.length)open(v[0].id)})}

chips();list();report();
const start=location.hash.slice(1);
if(byId[start])open(start,false);else if(D.entries.length){const f=D.entries.find(e=>e.breaking.length)||D.entries[0];open(f.id,false)}
else{$('#viewer').innerHTML='<div class="empty">'+(D.identical?'The two files are byte-for-byte identical.':'No differences found.')+'</div>'}
if(an)tab('report');
})();
</script></body></html>
"""


JAVA = JAVAP = None


def open_cmd(a):
    """Open report.html in the default browser (Windows, macOS, Linux)."""
    import pathlib, webbrowser
    path = pathlib.Path(a.dir)
    if path.is_dir():
        path = path / "report.html"
    if not path.is_file():
        sys.exit(f"Report not found: {path}")
    path = path.resolve()
    try:
        if sys.platform.startswith("win"):
            os.startfile(str(path))  # noqa: S606 - opens with the user's default handler
            ok = True
        else:
            ok = webbrowser.open(path.as_uri())
    except OSError:
        ok = False
    if not ok:
        sys.exit(f"Could not open a browser here. Open this file manually: {path}")
    print("Opened", path)


def default_cfr():
    base = os.environ.get("JARCMP_CACHE") or os.path.join(os.path.expanduser("~"), ".cache", "jar-compare")
    return os.path.join(base, "cfr-0.152.jar")


def fetch_cfr(a):
    dst = a.dest or default_cfr()
    if os.path.isfile(dst):
        with open(dst, "rb") as f:
            if sha(f.read()) == CFR_SHA256:
                print(dst)
                return
    os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
    try:
        with urllib.request.urlopen(CFR_URL, timeout=90) as resp:
            data = resp.read()
    except Exception as e:  # noqa: BLE001 - report any download failure plainly
        sys.exit(f"Could not download CFR ({e}). Compare will fall back to javap disassembly (--no-cfr).")
    if sha(data) != CFR_SHA256:
        sys.exit("Downloaded CFR does not match the pinned SHA-256; refusing to use it.")
    tmp = dst + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, dst)
    print(dst)


def main():
    if hasattr(sys.stdout, "reconfigure"):  # Windows consoles default to a legacy code page
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Compare two JAR files and write report.html / report.md.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch-cfr", help="download and verify the CFR decompiler (once)")
    f.add_argument("--dest", help=f"where to store it (default: {default_cfr()})")
    c = sub.add_parser("compare", help="compare OLD and NEW")
    c.add_argument("old"); c.add_argument("new")
    c.add_argument("--out", required=True)
    g = c.add_mutually_exclusive_group()
    g.add_argument("--cfr", help="CFR jar (default: the one fetch-cfr stored, if present)")
    g.add_argument("--no-cfr", action="store_true", help="skip decompiling; show javap disassembly")
    r = sub.add_parser("render", help="re-render report.html/.md, optionally adding summary.json")
    r.add_argument("dir"); r.add_argument("--summary")
    o = sub.add_parser("open", help="open report.html in the default browser")
    o.add_argument("dir", help="report folder or report.html path")
    a = ap.parse_args()
    {"fetch-cfr": fetch_cfr, "compare": compare, "render": render_cmd, "open": open_cmd}[a.cmd](a)


if __name__ == "__main__":
    main()
