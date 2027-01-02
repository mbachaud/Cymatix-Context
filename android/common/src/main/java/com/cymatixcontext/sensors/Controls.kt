package com.cymatixcontext.sensors

import android.content.ContentProvider
import android.content.ContentValues
import android.net.Uri
import android.os.Bundle

/** What a mock build lets `adb shell content call` do. No other build has it in
 *  its manifest. */
abstract class Controls : ContentProvider() {
    abstract fun control(what: String, with: String): String

    final override fun call(method: String, arg: String?, extras: Bundle?) = Bundle().apply {
        val answer = try {
            control(method, arg.orEmpty())
        } catch (e: Exception) {
            "failed: ${e.message ?: e}"
        }
        putString("answer", answer)
    }

    final override fun query(
        uri: Uri, columns: Array<String>?, where: String?, values: Array<String>?, order: String?,
    ) = null

    final override fun getType(uri: Uri) = null
    final override fun insert(uri: Uri, values: ContentValues?) = null
    final override fun delete(uri: Uri, where: String?, values: Array<String>?) = 0
    final override fun update(
        uri: Uri, new: ContentValues?, where: String?, values: Array<String>?,
    ) = 0
}
