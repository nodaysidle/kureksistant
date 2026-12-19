# Preserve line numbers for readable crash stack traces.
-keepattributes SourceFile,LineNumberTable

# OkHttp / Okio optional JVM TLS providers not bundled on Android.
# OkHttp 4.12.0 ships its own consumer keep rules for core runtime reflection.
-dontwarn javax.annotation.**
-dontwarn org.codehaus.mojo.animal_sniffer.IgnoreJRERequirement
-dontwarn org.conscrypt.**
-dontwarn org.bouncycastle.**
-dontwarn org.openjsse.**
