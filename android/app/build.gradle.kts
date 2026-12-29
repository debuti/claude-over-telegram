plugins { id("com.android.application") }

android {
    namespace = "cot.voice"
    compileSdk = 37
    defaultConfig {
        applicationId = "cot.voice"
        minSdk = 31  // AudioManager.setCommunicationDevice
        targetSdk = 36
        versionCode = 2
        versionName = "2.0"
    }
    packaging { jniLibs { useLegacyPackaging = true } }  // compressed: under the 50 MB a bot can send
    buildFeatures { buildConfig = true }
    buildTypes {
        debug {
            applicationIdSuffix = ".debug"
            ndk { abiFilters += listOf("arm64-v8a", "x86_64") }
        }
        release {
            // Installed by hand: signed with the debug key of the machine that builds it. Updates
            // install over each other only while that key (~/.android/debug.keystore) is the same.
            signingConfig = signingConfigs.getByName("debug")
            ndk { abiFilters += "arm64-v8a" }
        }
    }
    // It passes for a media app on Android Auto, but there is nothing to search and play.
    lint { disable += listOf("MissingIntentFilterForMediaSearch", "MissingOnPlayFromSearch") }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

dependencies {
    implementation("com.microsoft.onnxruntime:onnxruntime-android:1.32.0")
    testImplementation("com.microsoft.onnxruntime:onnxruntime:1.32.0")
    testImplementation("junit:junit:4.13.2")
}
