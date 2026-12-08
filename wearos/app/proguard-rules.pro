# Keep kotlinx.serialization serializers
-keepattributes *Annotation*, InnerClasses
-dontnote kotlinx.serialization.AnnotationsKt
-keepclassmembers class kotlinx.serialization.json.** {
    *** Companion;
}
-keepclasseswithmembers class kotlinx.serialization.json.** {
    kotlinx.serialization.KSerializer serializer(...);
}
-keep,includedescriptorclasses class com.watchtalk.wear.**$$serializer { *; }
-keepclassmembers class com.watchtalk.wear.** {
    *** Companion;
}
-keepclasseswithmembers class com.watchtalk.wear.** {
    kotlinx.serialization.KSerializer serializer(...);
}
