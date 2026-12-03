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
- The only network use allowed is downloading the CFR decompiler binary (step 2), which sends nothing about the JARs.
- Deliver the HTML as a file. Do not publish it as a hosted artifact or upload it anywhere unless the user explicitly asks for a link.
- If the user needs the files never to leave their own computer, tell them in one line to run this skill locally (Claude Code or the desktop app with a local folder).

## Steps

1. **Stage the inputs.** Work out which file is OLD and which is NEW (ask if the names and versions don't make it clear). Copy each into its own new, empty directory, e.g. `~/jarcmp-in/old/` and `~/jarcmp-in/new/`. Treat them as untrusted and never run code from them.

2. **Get CFR (once per session).**
   ```bash
   mkdir -p ~/tools && cd ~/tools && { [ -f cfr.jar ] || curl -sL --max-time 60 -o cfr.jar https://github.com/leibnitz27/cfr/releases/download/0.152/cfr-0.152.jar; }
   echo "f686e8f3ded377d7bc87d216a90e9e9512df4156e75b06c655a16648ae8765b2  cfr.jar" | sha256sum -c -
   ```
   If the download or the checksum fails, delete `cfr.jar` and run without `--cfr`. The viewer then shows `javap` disassembly instead of Java source; say so in the summary. Java and `javap` must be present (`which javap`); install a JDK if they're missing.

3. **Locate the script.** It ships with this skill at `scripts/compare_jars.py` (next to this SKILL.md). Below, `$SKILL_DIR` means this skill's directory. Run it from there; don't copy it into the input directories.

4. **Compare:**
   ```bash
   python3 -I "$SKILL_DIR/scripts/compare_jars.py" compare OLD.jar NEW.jar --out ~/jarcmp-out/<old>-vs-<new> --cfr ~/tools/cfr.jar
   ```
   This prints counts and writes `report.json`, `report.html` and `report.md`. Expect about 10–15 s for a release of ~1,000 classes.

5. **Analyse.** Read `report.md` for the overview. Use `report.json` for detail: `entries[]` has each changed class or resource with its `cat` (logic / bytecode / added / removed / res-*), decompiled `old`/`new` line arrays and `breaking` members. Read the source of every `logic` entry (if there are more than ~30, prioritise breaking ones, public API packages and the largest `plus`/`minus`), plus the changed config resources. Look for changed behaviour, new exceptions, security-relevant changes (auth, crypto, deserialization, network, file paths, reflection), changed defaults, Java target bumps and dependency upgrades. Ignore `bytecode` entries beyond noting them, since they are rebuilds.

6. **Write the verdict** to `summary.json` next to the report:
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
   ```bash
   python3 -I "$SKILL_DIR/scripts/compare_jars.py" render ~/jarcmp-out/<old>-vs-<new> --summary ~/jarcmp-out/<old>-vs-<new>/summary.json
   ```
   The HTML opens on the Report tab once a verdict is present.

7. **Deliver.** Give the user `report.html` and `report.md`: send them as files if your environment can (in Claude's apps, use the file-sending tool), otherwise give their paths. In the reply, give the verdict and the 1–3 most important changes in a few lines, and mention that the HTML opens in any browser and works offline. Don't repeat the report. Don't change the report's layout or section order: the consistency is the point.

## Notes
- Classes are grouped by top-level class (inner classes are included in their outer class), like the web app.
- Nested JARs (Spring Boot `BOOT-INF/lib`, WAR `WEB-INF/lib`) are expanded recursively. Versioned names like `dep-1.0.jar` → `dep-1.1.jar` are paired as an upgrade.
- **bytecode-only:** the class file differs but its `javap -c` instructions are identical (debug info, variable names, constant-pool order). That's a rebuild, not a code change.
- **Breaking API:** only for classes that were public before: public or protected members (from `javap -protected`) present in OLD but missing or changed in NEW, the class becoming non-public, a lost superclass or interface, or the whole public class removed. Package-private classes that become public are listed as additions.
- Identical files: say so in one line and still deliver the report.
- Limits: refuses entries over 200 MB or archives over 2 GB (zip-bomb guard). Shows at most 20,000 lines per source and decompiles at most 400 added or removed classes per side.
- Large reports (many MB) are fine. The HTML is a single file with the data embedded.
