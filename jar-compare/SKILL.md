---
name: jar-compare
description: Compare two Java JAR files (releases, builds, vendor patches) locally and produce an interactive HTML diff report plus a Markdown report with a verdict.
---

# JAR Compare

Use this whenever the user wants to know what changed between two JAR/WAR/EAR files: release checks, dependency upgrades, vendor patches, "are these two builds the same?". Every run produces the same outputs:

- **report.html**: a self-contained interactive viewer like the jar-compare web app. It has a sidebar of changed classes with filters and search, a side-by-side or unified Java diff with syntax highlighting, collapsible unchanged code, keyboard navigation (j/k, /), light and dark themes, and a Report tab with the verdict, breaking API changes, manifest, dependencies, nested JARs and file hashes. Its Content-Security-Policy blocks all network requests.
- **report.md**: the same findings as a fixed 10-section Markdown report, for tickets and PRs.

## Privacy rules (always)
- JAR contents stay in the local workspace. Never paste class names, source or file contents into web search, WebFetch, external sites or online decompilers (including the jar-compare GitHub Pages site).
- The only network use allowed is `fetch-cfr` (step 3), which downloads the CFR decompiler binary and sends nothing about the JARs.
- Deliver the HTML as a file. Do not publish it as a hosted artifact or upload it anywhere unless the user explicitly asks for a link.
- If the user needs the files never to leave their own computer, tell them in one line to run this skill locally (Claude Code or the desktop app with a local folder).

## Steps

Commands below use `PY` for the Python launcher and `$SKILL_DIR` for this skill's folder (the one containing this SKILL.md):
- **Windows:** `PY` = `py -3`. Plain `python3` is often only a Microsoft Store alias, and `python` may be missing. Commands work in PowerShell, cmd or Git Bash; quote paths with spaces.
- **macOS / Linux:** `PY` = `python3`.

The script is at `$SKILL_DIR/scripts/compare_jars.py`. Always run it with `-I`. All of its file handling is UTF-8 on every OS, so you don't need `-X utf8` or code-page workarounds.

1. **Check prerequisites.** `PY --version` must be 3.10 or newer, and `javap -version` must work (it needs a JDK, not just a JRE). If `javap` is missing, ask the user to install a JDK (e.g. Temurin 17+) and put its `bin` folder on PATH.

2. **Stage the inputs.** Work out which file is OLD and which is NEW (ask if the names and versions don't make it clear). Treat both as untrusted and never run code from them. You can compare them where they are; the script only reads them.

3. **Get CFR (once per machine):**
   ```
   PY -I "$SKILL_DIR/scripts/compare_jars.py" fetch-cfr
   ```
   This downloads CFR 0.152 from its official GitHub release, verifies a pinned SHA-256, caches it in `~/.cache/jar-compare/` and prints the path. Later runs reuse it. If the download fails, continue: `compare` falls back to `javap` disassembly. Say so in the summary.

4. **Compare:**
   ```
   PY -I "$SKILL_DIR/scripts/compare_jars.py" compare OLD.jar NEW.jar --out <out-dir>
   ```
   Use an output folder such as `~/jarcmp-out/<old>-vs-<new>`. CFR is picked up from the cache automatically; pass `--cfr PATH` or `--no-cfr` to override. This prints counts and writes `report.json`, `report.html` and `report.md`. Expect about 10–15 s for ~1,000 changed classes; huge JARs (200 MB, 70k entries) are fine because only changed classes are decompiled.

5. **Analyse.** Read `report.md` for the overview. Use `report.json` for detail: `entries[]` has each changed class or resource with its `cat` (logic / bytecode / added / removed / res-*), decompiled `old`/`new` line arrays and `breaking` members. Read the source of every `logic` entry (if there are more than ~30, prioritise breaking ones, public API packages and the largest `plus`/`minus`), plus the changed config resources. Look for changed behaviour, new exceptions, security-relevant changes (auth, crypto, deserialization, network, file paths, reflection), changed defaults, Java target bumps and dependency upgrades. Ignore `bytecode` entries beyond noting them, since they are rebuilds. Timestamp-only changes in files like `build-info.properties` are noise: mention them in one line.

6. **Write the verdict** to `<out-dir>/summary.json`. Create it with a JSON serializer (e.g. a short `PY` snippet using `json.dump`), not by hand, so backslashes and quotes inside the text are escaped correctly:
   ```json
   {"verdict": "SAFE TO SHIP | REVIEW NEEDED | BREAKING",
    "reason": "one line",
    "summary": "2–4 plain-language sentences: what changed and why it matters; name key classes/methods",
    "notable": ["3–8 short bullets of the most important concrete changes"]}
   ```
   Pick the verdict with these rules:
   - **SAFE TO SHIP:** only bytecode-only changes, trivial resource changes, or purely additive API.
   - **REVIEW NEEDED:** logic changes, dependency upgrades, changed config defaults or a raised Java target, but no removed public API that callers use.
   - **BREAKING:** public or protected API removed or changed in classes callers can use. If the breaks are only in internal, impl or shaded packages, use REVIEW NEEDED and say why.

   Then render:
   ```
   PY -I "$SKILL_DIR/scripts/compare_jars.py" render <out-dir> --summary <out-dir>/summary.json
   ```
   The HTML opens on the Report tab once a verdict is present.

7. **Report back.** In the reply, give the verdict and the 1–3 most important changes in a few lines, plus where `report.html` and `report.md` are. If your environment can send files to the user (e.g. Claude's apps), attach both. Don't repeat the whole report, and don't change the report's layout or section order: the consistency is the point.

8. **Offer to open the report.** Ask the user whether they want to open the interactive report now. Use a multiple-choice question tool if you have one (options: "Open report", "Not now"); otherwise ask in one line. If they say yes, run:
   ```
   PY -I "$SKILL_DIR/scripts/compare_jars.py" open <out-dir>
   ```
   This opens `report.html` in their default browser (Windows, macOS, Linux). If it prints "Could not open a browser here" (for example in a cloud or remote session), tell them the file path, or attach the file if you can, and say it opens offline in any browser. Don't open it without asking.

## Notes
- Classes are grouped by top-level class (inner classes are included in their outer class), like the web app.
- Nested JARs (Spring Boot `BOOT-INF/lib`, WAR `WEB-INF/lib`) are expanded recursively. Versioned names like `dep-1.0.jar` → `dep-1.1.jar` are paired as an upgrade.
- **bytecode-only:** the class file differs but its `javap -c` instructions are identical (debug info, variable names, constant-pool order). That's a rebuild, not a code change.
- **Breaking API:** only for classes that were public before: public or protected members (from `javap -protected`) present in OLD but missing or changed in NEW, the class becoming non-public, a lost superclass or interface, or the whole public class removed. Package-private classes that become public are listed as additions.
- Identical files: say so in one line and still deliver the report.
- Limits: refuses entries over 200 MB or archives over 2 GB (zip-bomb guard). Shows at most 20,000 lines per source and decompiles at most 400 added or removed classes per side.
- Large reports (many MB) are fine. The HTML is a single file with the data embedded.
