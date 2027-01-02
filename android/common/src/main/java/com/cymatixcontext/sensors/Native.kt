package com.cymatixcontext.sensors

/** The engine, `rust/mobile/src/android.rs`. */
internal object Native {
    init {
        System.loadLibrary("cymatix_mobile")
    }

    @JvmStatic
    external fun call(what: String, with: String): String
}
