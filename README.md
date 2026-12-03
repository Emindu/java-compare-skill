# jar-compare skill for Claude

A Claude skill that compares two Java JAR files (releases, builds, vendor patches) **locally** and produces:

- **`report.html`**: an interactive, self-contained diff viewer. It has a sidebar of changed classes with filters and search, side-by-side or unified Java diffs with syntax highlighting, collapsible unchanged code, and light and dark themes.
- **`report.md`**: the same findings as a fixed 10-section Markdown report for tickets and PRs.
- A **verdict** written by Claude after reading the actual code changes: `SAFE TO SHIP`, `REVIEW NEEDED` or `BREAKING`, with a plain-language summary.

Inspired by the in-browser [JAR Compare](https://emindu.github.io/jar-compare/) web app, with an analysis layer on top.

![Diff view](docs/screenshot-diff.png)

| Report tab | Dark theme |
|---|---|
| ![Report](docs/screenshot-report.png) | ![Dark](docs/screenshot-dark.png) |

Try it without installing: download [`examples/sample-report.html`](examples/sample-report.html) and open it in a browser.

## What it detects

| | |
|---|---|
| **Logic changes** | Classes whose bytecode instructions changed, shown as decompiled Java diffs (CFR) |
| **Rebuild-only changes** | Class files that differ only in debug info, variable names or constant-pool order, flagged so they don't hide real changes |
| **Breaking API changes** | Public or protected members removed or changed, classes no longer public, lost supertypes, removed public classes |
| **New API** | Added public or protected members and classes |
| **Nested JARs** | Spring Boot `BOOT-INF/lib`, WAR `WEB-INF/lib`, recursively; `dep-1.0.jar` → `dep-1.1.jar` is paired as an upgrade |
| **Build metadata** | Manifest changes, bundled Maven dependency versions, Java class-file targets |
| **Resources** | Text diffs for config files and properties; size and hash for binaries |

## Install

**Claude apps (claude.ai / desktop):** download `jar-compare.zip` from the [latest release](https://github.com/Emindu/java-compare-skill/releases/latest) (or zip the `jar-compare/` folder yourself) and upload it as a custom skill in Claude's settings.

**Claude Code:** copy the skill folder into your skills directory:

```bash
git clone https://github.com/Emindu/java-compare-skill.git
cp -r java-compare-skill/jar-compare ~/.claude/skills/        # personal
# or: cp -r java-compare-skill/jar-compare .claude/skills/    # per project
```

On Windows, the personal skills folder is `%USERPROFILE%\.claude\skills\`.

**Requirements:** Windows, macOS or Linux, with Python 3.10+ and a JDK (`java`, `javap` on PATH). The CFR decompiler is downloaded once by `fetch-cfr` from its [official GitHub release](https://github.com/leibnitz27/cfr/releases/tag/0.152), verified against a pinned SHA-256 and cached in `~/.cache/jar-compare/`. Without it, the skill falls back to `javap` disassembly.

## Use

Attach or point Claude at two JARs and ask, for example:

> Compare app-2.3.0.jar with app-2.4.0.jar. Is it safe to upgrade?

When it's done, Claude gives you the verdict and asks whether to open the interactive report in your browser.

You can also run the script on its own, with no Claude involved. Use `py -3` on Windows and `python3` on macOS/Linux:

```bash
py -3 -I jar-compare/scripts/compare_jars.py fetch-cfr                          # once
py -3 -I jar-compare/scripts/compare_jars.py compare old.jar new.jar --out out
py -3 -I jar-compare/scripts/compare_jars.py open out                           # opens report.html
```

To add a verdict yourself, write `summary.json` (`verdict`, `reason`, `summary`, `notable`) and run `compare_jars.py render out --summary out/summary.json`.

## Privacy

- `compare`, `render` and `open` make **no network calls**. They read the two files and run `javap` and CFR locally. Only `fetch-cfr` touches the network, to download the decompiler itself.
- `report.html` carries a strict Content-Security-Policy (`default-src 'none'`, `connect-src 'none'`), so opening it **cannot send anything anywhere**. It has no CDNs, fonts or trackers.
- The skill tells Claude never to put JAR contents into web searches or online tools.
- In Claude's cloud apps, files you attach are uploaded to your Claude workspace. For code that must never leave your machine, use the skill in **Claude Code** or the desktop app with a local folder.

## Safety guards

Archive entries are never extracted using their own paths, which blocks zip-slip. The script refuses entries over 200 MB or archives that expand past 2 GB (zip bombs), and it never runs code from the inputs.

## Tests

```bash
python3 tests/run_tests.py            # uses the cached CFR if fetch-cfr has run
python3 tests/run_tests.py --no-cfr   # javap fallback
```

CI runs them on Windows, macOS and Linux. The tests build two fixture JARs with known differences and check that each one is detected: the logic change, the rebuild-only class, the added and removed classes, breaking API, the manifest change, the nested dependency upgrade, the config diff, the CSP, verdict rendering and identical inputs.

## License

MIT. See [LICENSE](LICENSE). CFR is MIT-licensed and is downloaded at runtime, not redistributed.
