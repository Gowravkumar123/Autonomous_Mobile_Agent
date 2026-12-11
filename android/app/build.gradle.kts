plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "com.quantumleap.agent"
    compileSdk = 34

    defaultConfig {
        applicationId = "com.quantumleap.agent"
        minSdk = 26          // AccessibilityService gesture dispatch needs API 24+; 26 for safety
        targetSdk = 34
        // Phones are ARM: skip the x86/MIPS copies of the speech engine (~20 MB smaller).
        ndk { abiFilters += listOf("arm64-v8a", "armeabi-v7a") }
        versionCode = 1
        versionName = "0.1.0"

        // Points at the on-prem backend. The phone must be on a network that can
        // route to this IP. (Emulator-to-host would be 10.0.2.2 instead.)
        // Override for testing against a local backend (e.g. via `adb reverse tcp:8033
        // tcp:8033`):  gradle assembleDebug -PbackendHost=127.0.0.1:8033
        val backendHost = (project.findProperty("backendHost") as String?) ?: "37.27.53.14:8033"
        buildConfigField("String", "BACKEND_WS_URL", "\"ws://$backendHost\"")
        buildConfigField("String", "BACKEND_HTTP_URL", "\"http://$backendHost\"")
    }

    buildFeatures {
        buildConfig = true
        viewBinding = true
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions {
        jvmTarget = "17"
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("com.google.android.material:material:1.12.0")
    implementation("androidx.lifecycle:lifecycle-runtime-ktx:2.8.6")

    // Camera: "take a photo in 5 seconds" / "record a 10 second video" (CameraX).
    implementation("androidx.camera:camera-core:1.3.4")
    implementation("androidx.camera:camera-camera2:1.3.4")
    implementation("androidx.camera:camera-lifecycle:1.3.4")
    implementation("androidx.camera:camera-video:1.3.4")
    implementation("androidx.camera:camera-view:1.3.4")

    // Networking (OkHttp carries the WebSocket client)
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.8.1")

    // On-device wake word ("Hey Zoro" / built-in "Jarvis") — needs a free Picovoice key.
    implementation("ai.picovoice:porcupine-android:3.0.1")
    // "Hey Zoro" - free offline wake word (same Vosk model as the desktop app).
    implementation("com.alphacephei:vosk-android:0.3.47@aar")
    implementation("net.java.dev.jna:jna:5.13.0@aar")

    // JSON parsing/serialization uses org.json, which ships with the Android SDK.
}
