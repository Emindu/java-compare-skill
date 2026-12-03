#!/usr/bin/env bash
# Builds two small JARs (app-1.0.jar, app-1.1.jar) with known differences into the given directory.
set -euo pipefail
T="${1:?usage: make_fixtures.sh OUT_DIR}"; mkdir -p "$T"; cd "$T"
w(){ mkdir -p "$(dirname "$1")"; printf '%s\n' "$2" > "$1"; }
for v in 1 2; do mkdir -p v$v/src/com/acme v$v/out v$v/dep/src/org/dep v$v/dep/out; done
w v1/src/com/acme/Calc.java 'package com.acme; public class Calc { public int add(int a,int b){return a+b;} public int sub(int a,int b){return a-b;} }'
w v1/src/com/acme/Util.java 'package com.acme; public class Util { public static String hi(){return "hi";} }'
w v1/src/com/acme/Same.java 'package com.acme; public class Same { public int x(){ int y=3; return y*2;} }'
w v1/dep/src/org/dep/Dep.java 'package org.dep; public class Dep { public static int v(){return 1;} }'
w v2/src/com/acme/Calc.java 'package com.acme; public class Calc { public int add(int a,int b){ if(a<0) throw new IllegalArgumentException(); return a+b;} public long sub(long a,long b){return a-b;} public int mul(int a,int b){return a*b;} }'
w v2/src/com/acme/Helper.java 'package com.acme; public class Helper { public static void run(){} }'
cp v1/src/com/acme/Same.java v2/src/com/acme/Same.java
w v2/dep/src/org/dep/Dep.java 'package org.dep; public class Dep { public static int v(){return 2;} }'
javac -g -d v1/out v1/src/com/acme/*.java
javac -g:none -d v2/out v2/src/com/acme/*.java     # same source for Same, different debug info
for v in 1 2; do
  javac -d v$v/dep/out v$v/dep/src/org/dep/Dep.java
  mkdir -p v$v/dep/out/META-INF/maven/org.dep/dep
  printf 'groupId=org.dep\nartifactId=dep\nversion=1.%s\n' $((v-1)) > v$v/dep/out/META-INF/maven/org.dep/dep/pom.properties
  mkdir -p v$v/out/lib; (cd v$v/dep/out && jar cf ../../out/lib/dep-1.$((v-1)).jar .)
  printf 'mode=%s\ntimeout=30\n' "$([ $v = 1 ] && echo fast || echo safe)" > v$v/out/config.properties
  head -c $((100*v)) /dev/zero | tr '\0' 'x' > v$v/out/logo.bin
  printf 'Implementation-Version: 1.%s\nMain-Class: com.acme.Calc\n' $((v-1)) > v$v/man.mf
  (cd v$v/out && jar cfm ../../app-1.$((v-1)).jar ../man.mf .)
done
echo "Built $T/app-1.0.jar and $T/app-1.1.jar"
