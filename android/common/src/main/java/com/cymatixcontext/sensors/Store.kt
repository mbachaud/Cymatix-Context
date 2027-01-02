package com.cymatixcontext.sensors

import android.content.Context
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.TimeZone

class Reading(val kind: String, val atSeconds: Double, val value: Double)

/** The store of this device. Every call may take a while: not for the main thread. */
class Store private constructor() {
    private fun call(what: String, with: JSONObject = JSONObject()): JSONObject {
        val answer = JSONObject(Native.call(what, with.toString()))
        if (answer.has("error")) throw IllegalStateException(answer.getString("error"))
        return answer
    }

    private fun offset() = TimeZone.getDefault().getOffset(System.currentTimeMillis()) / 1000

    fun record(readings: List<Reading>): Int {
        val list = JSONArray()
        for (reading in readings) {
            if (!reading.value.isFinite()) continue
            list.put(
                JSONObject()
                    .put("kind", reading.kind)
                    .put("at", reading.atSeconds)
                    .put("value", reading.value),
            )
        }
        return call("record", JSONObject().put("readings", list).put("offset_s", offset())).getInt("new")
    }

    /** With [all], also the hour and the day that are not over. */
    fun summarize(all: Boolean) {
        call("summarize", JSONObject().put("all", all))
    }

    fun outbox(peer: String) = call("outbox", JSONObject().put("peer", peer))

    fun confirm(peer: String, upto: Long) {
        call("confirm", JSONObject().put("peer", peer).put("upto", upto))
    }

    fun forget(peer: String) {
        call("forget", JSONObject().put("peer", peer))
    }

    fun receive(batch: JSONObject) = call("receive", batch)

    /** The address in a pairing code. Throws when it is none. */
    fun addressOf(link: String): String =
        call("check_pairing", JSONObject().put("link", link)).getString("address")

    fun pushHome(link: String) = call("push_home", JSONObject().put("link", link)).getInt("sent")

    fun status() = call("status")

    /** The texts found, best first. */
    fun ask(question: String): List<String> {
        val answer = call("ask", JSONObject().put("question", question).put("offset_s", offset()))
        val found = mutableListOf<Pair<Double, String>>()
        for (group in listOf("verified", "stale_risk")) {
            val items = answer.optJSONArray(group) ?: continue
            for (i in 0 until items.length()) {
                val item = items.getJSONObject(i)
                found += item.optDouble("relevance_score", 0.0) to item.getString("content")
            }
        }
        return found.sortedByDescending { it.first }.map { it.second }
    }

    companion object {
        private var store: Store? = null

        @Synchronized
        fun of(context: Context, device: String): Store = store ?: Store().also {
            val folder = File(context.applicationContext.noBackupFilesDir, "cymatix")
            it.call("open", JSONObject().put("folder", folder.path).put("device", device))
            store = it
        }
    }
}
