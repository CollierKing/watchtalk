import java.util.Properties

plugins {
    alias(libs.plugins.android.application)
    alias(libs.plugins.kotlin.android)
    alias(libs.plugins.kotlin.compose)
    alias(libs.plugins.kotlin.serialization)
}

val appVersionName = providers.gradleProperty("VERSION_NAME").getOrElse("0.1.0")
val gitCommitCount: Int = try {
    val process = ProcessBuilder("git", "rev-list", "--count", "HEAD")
        .directory(rootProject.projectDir)
        .redirectErrorStream(true)
        .start()
    val output = process.inputStream.bufferedReader().readText().trim()
    if (process.waitFor() == 0) output.toIntOrNull()?.coerceAtLeast(1) ?: 1 else 1
} catch (_: Exception) {
    1
}

val serverLocalProps = Properties().apply {
    val file = rootProject.file("server.local.properties")
    if (file.isFile) {
        file.inputStream().use { load(it) }
    }
}

fun buildConfigString(value: String): String {
    val escaped = value.replace("\\", "\\\\").replace("\"", "\\\"")
    return "\"$escaped\""
}

fun localServerValue(key: String): String =
    buildConfigString(serverLocalProps.getProperty(key, "").trim())

val keystorePath = System.getenv("WEAROS_KEYSTORE_PATH")?.takeIf { it.isNotBlank() && File(it).isFile }
val keystorePassword = System.getenv("WEAROS_KEYSTORE_PASSWORD")?.takeIf { it.isNotBlank() }
val keyAliasValue = System.getenv("WEAROS_KEY_ALIAS")?.takeIf { it.isNotBlank() }
val keyPasswordValue = System.getenv("WEAROS_KEY_PASSWORD")?.takeIf { it.isNotBlank() }
val hasReleaseKeystore =
    keystorePath != null && keystorePassword != null && keyAliasValue != null && keyPasswordValue != null

android {
    namespace = "com.watchtalk.wear"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.watchtalk.wear"
        minSdk = 30
        targetSdk = 35
        versionCode = gitCommitCount
        versionName = appVersionName

        buildConfigField("String", "PREFILL_SERVER_URL", localServerValue("WATCHTALK_SERVER_URL"))
        buildConfigField("String", "PREFILL_SERVER_TOKEN", localServerValue("WATCHTALK_SERVER_TOKEN"))
        buildConfigField("String", "PREFILL_TUNNEL_URL", localServerValue("WATCHTALK_TUNNEL_URL"))
        buildConfigField("String", "PREFILL_ACCESS_CLIENT_ID", localServerValue("WATCHTALK_ACCESS_CLIENT_ID"))
        buildConfigField("String", "PREFILL_ACCESS_CLIENT_SECRET", localServerValue("WATCHTALK_ACCESS_CLIENT_SECRET"))
    }

    signingConfigs {
        if (hasReleaseKeystore) {
            create("release") {
                storeFile = File(keystorePath!!)
                storePassword = keystorePassword
                keyAlias = keyAliasValue
                keyPassword = keyPasswordValue
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            signingConfig = if (hasReleaseKeystore) {
                signingConfigs.getByName("release")
            } else {
                signingConfigs.getByName("debug")
            }
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }

    buildFeatures {
        compose = true
        buildConfig = true
    }

    packaging {
        resources {
            excludes += "/META-INF/{AL2.0,LGPL2.1}"
        }
    }

    testOptions {
        unitTests.isReturnDefaultValues = true
    }
}

dependencies {
    implementation(libs.androidx.core.ktx)
    implementation(libs.androidx.activity.compose)
    implementation(libs.androidx.lifecycle.runtime.ktx)
    implementation(libs.androidx.lifecycle.runtime.compose)
    implementation(libs.androidx.lifecycle.viewmodel.compose)

    implementation(platform(libs.androidx.compose.bom))
    implementation(libs.androidx.compose.ui)
    implementation(libs.androidx.compose.ui.tooling.preview)
    implementation(libs.androidx.compose.material.icons)

    implementation(libs.androidx.wear.compose.material)
    implementation(libs.androidx.wear.compose.foundation)
    implementation(libs.androidx.wear.compose.navigation)
    implementation(libs.androidx.wear.input)
    implementation(libs.androidx.wear.complications)

    implementation(libs.okhttp)
    implementation(libs.kotlinx.serialization.json)
    implementation(libs.kotlinx.coroutines.android)
    implementation(libs.concentus)

    testImplementation(libs.junit)
    testImplementation(libs.kotlinx.coroutines.test)
    testImplementation(libs.okhttp.mockwebserver)
}
