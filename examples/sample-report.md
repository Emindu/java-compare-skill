# JAR Comparison Report

**Old:** `app-1.0.jar` · **New:** `app-1.1.jar`
**Generated:** 2026-12-03T18:19:16 · **Decompiler:** CFR · Interactive view: `report.html`

## 1. Summary
Release 1.1 changes Calc's public API: sub now takes and returns long, and add rejects negative input with IllegalArgumentException. Util was removed and Helper added; the bundled org.dep:dep library moved from 1.0 to 1.1. config.properties switches mode from fast to safe. Same was only rebuilt.

**Notable logic changes**
- Calc.add now throws IllegalArgumentException when a < 0
- Calc.sub signature int → long (binary-incompatible)
- Default mode changed fast → safe in config.properties
- org.dep.Dep.v() now returns 2 instead of 1


## 2. Verdict
**BREAKING** — Calc.sub(int,int) and class Util were removed; callers built against 1.0 will fail at runtime.
**Automated risk level:** HIGH

## 3. At a glance
| Metric | Count |
|---|---|
| Classes with logic changes | 2 |
| Classes changed (bytecode only) | 1 |
| Classes added / removed | 1 / 1 |
| Breaking API changes | 2 |
| Resources changed / added / removed | 4 / 0 / 0 |
| Unchanged entries | 1 |

## 4. Breaking API changes
| Class | Removed / changed member |
|---|---|
| `com.acme.Calc` | `public int sub(int, int);` |
| `com.acme.Util` | `(entire public class removed)` |

## 5. Changed classes
| Class | Change | Lines +/− | Java |
|---|---|---|---|
| `com.acme.Calc` | logic | +11 / −4 | 21 |
| `com.acme.Same` | bytecode-only | +2 / −2 | 21 |
| `org.dep.Dep` (in `lib/dep-1.0.jar → dep-1.1.jar`) | logic | +1 / −1 | 21 |

**New public API**
- `com.acme.Calc: public int mul(int, int);`
- `com.acme.Calc: public long sub(long, long);`

## 6. Added and removed classes
**Added (1)**
- `com.acme.Helper`

**Removed (1)**
- `com.acme.Util`

## 7. Build metadata
**Manifest changes**
| Key | Old | New |
|---|---|---|
| `Implementation-Version` | 1.0 | 1.1 |

**Bundled dependency versions**
| Artifact | Old | New |
|---|---|---|
| `org.dep:dep` | 1.0 | 1.1 |

**Class file targets:** old — Java 21: 4; new — Java 21: 4

## 8. Nested JARs
**Changed**
- `lib/dep-1.0.jar  →  lib/dep-1.1.jar`
**Added**
_None._
**Removed**
_None._

## 9. Resources
**Changed**
- `META-INF/MANIFEST.MF`
- `config.properties`
- `lib/dep.jar!/META-INF/maven/org.dep/dep/pom.properties`
- `logo.png`
**Added**
_None._
**Removed**
_None._

## 10. Files and integrity
| | Old | New |
|---|---|---|
| File | `app-1.0.jar` | `app-1.1.jar` |
| Size | 2,813 bytes | 2,718 bytes |
| Entries | 10 | 10 |
| SHA-256 | `ed09ca2b2030ac8736d702f20cc6787256206249e8c98dc2621c8cc7723c091e` | `d0db25fac5df9a1634731c0ec952f4e3fd67bfe735f78de6a4a32f0d5ebc0cbe` |

_Analysis ran locally with javap and CFR; no JAR content was sent to any external service._
