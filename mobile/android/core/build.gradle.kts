plugins {
    alias(libs.plugins.android.library)
    alias(libs.plugins.kotlin.serialization)
}

android {
    namespace = "tv.plurx.cifleet.core"
    compileSdk = 37

    defaultConfig {
        minSdk = 33
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    testOptions {
        unitTests.all {
            // The contract fixtures the collector's own test keeps current (tools/mobile-contract).
            it.systemProperty("cifleet.fixtures", rootProject.file("../contract/fixtures").absolutePath)
            // The app's manifest and resources, for what they say about the data this module keeps (DeviceBoundDataTest).
            it.systemProperty("cifleet.app.main", rootProject.file("app/src/main").absolutePath)
        }
    }
}

dependencies {
    api(libs.kotlinx.coroutines.android)
    api(libs.kotlinx.serialization.json)
    implementation(libs.okhttp)
    implementation(libs.datastore.preferences)
    implementation(libs.androidx.biometric)
    // The prompt is shown on a FragmentActivity; biometric alone brings a Fragment too old for the
    // activity result API the app asks its permission with.
    api(libs.androidx.fragment)

    testImplementation(libs.junit)
    testImplementation(libs.kotlin.test.junit)
    testImplementation(libs.kotlinx.coroutines.test)
}
