plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "com.cymatixcontext.sensors.watch"
    compileSdk = 36
    defaultConfig {
        // The same for both apps: the data layer asks for it.
        applicationId = "com.cymatixcontext.sensors"
        minSdk = 30
        targetSdk = 35
        versionCode = 1
        versionName = "0.1.0"
    }
    buildTypes {
        getByName("debug") { ndk { abiFilters += listOf("armeabi-v7a") } }
        getByName("release") { ndk { abiFilters += listOf("armeabi-v7a") } }
        // For emulators, which cannot be paired without a Google account: see
        // mock-chain.py. Never for a real device.
        create("mock") {
            initWith(getByName("debug"))
            matchingFallbacks += "debug"
            applicationIdSuffix = ".mock"
            ndk {
                abiFilters.clear()
                abiFilters += "x86_64"
            }
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

kotlin { compilerOptions { jvmTarget.set(org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17) } }

dependencies {
    implementation(project(":common"))
    implementation("androidx.health:health-services-client:1.0.0")
    implementation("com.google.guava:guava:33.4.8-android")
}
