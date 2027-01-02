package com.cymatixcontext.sensors.watch

import android.content.Context
import com.cymatixcontext.sensors.Controls
import com.cymatixcontext.sensors.Reading
import java.io.DataInputStream
import java.io.DataOutputStream
import java.net.InetSocketAddress
import java.net.Socket
import kotlin.concurrent.thread

/** In place of Bluetooth, a connection to the computer that runs the emulators,
 *  which leads on to the phone. What is sent, and what happens with it on both
 *  sides, is the same as in the real app. */
class Mock : Controls() {
    override fun onCreate(): Boolean {
        Watch.toPhone = ::overSocket
        return true
    }

    private fun overSocket(context: Context, message: ByteArray) {
        check(message.size <= 100 * 1024) { "too long for the real data layer" }
        val socket = Socket()
        // 10.0.2.2 is the computer, seen from an emulator.
        socket.connect(InetSocketAddress("10.0.2.2", 11_470), 10_000)
        socket.soTimeout = 20_000
        DataOutputStream(socket.getOutputStream()).run {
            writeInt(message.size)
            write(message)
            flush()
        }
        // The real answer comes as a message of its own, later.
        thread {
            try {
                socket.use {
                    val from = DataInputStream(it.getInputStream())
                    val answer = ByteArray(from.readInt()).also(from::readFully)
                    Watch.confirmed(context, answer)
                }
            } catch (e: Exception) {
                android.util.Log.w("Cymatix", "the mock phone did not confirm", e)
            }
        }
    }

    override fun control(what: String, with: String): String {
        val context = context!!.applicationContext
        val store = Watch.store(context)
        return when (what) {
            // `heart_rate,131,40` is 131 beats, 40 minutes ago; several with `;`.
            "readings" -> {
                val now = System.currentTimeMillis() / 1000
                val readings = with.split(';').map {
                    val (kind, value, minutes) = it.split(',')
                    Reading(kind, now - minutes.toDouble() * 60, value.toDouble())
                }
                store.record(readings).toString()
            }
            "summarize" -> store.summarize(all = true).let { "done" }
            "send" -> Watch.send(context).let { "done" }
            "ask" -> store.ask(with).joinToString(" | ").replace('\n', ' ')
            "status" -> store.status().toString()
            else -> "nothing is called $what"
        }
    }
}
