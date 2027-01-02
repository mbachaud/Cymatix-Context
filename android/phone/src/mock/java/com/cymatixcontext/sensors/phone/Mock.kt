package com.cymatixcontext.sensors.phone

import com.cymatixcontext.sensors.Controls
import java.io.DataInputStream
import java.io.DataOutputStream
import java.net.InetAddress
import java.net.ServerSocket
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.concurrent.thread

/** The other end of the mock of the watch. */
class Mock : Controls() {
    private val losesAnswer = AtomicBoolean()

    override fun onCreate(): Boolean {
        val context = context!!.applicationContext
        thread(isDaemon = true) {
            // `adb forward` arrives on this address; nothing else can.
            val server = ServerSocket(11_470, 4, InetAddress.getByName("127.0.0.1"))
            while (true) {
                val socket = server.accept()
                try {
                    socket.soTimeout = 20_000
                    socket.use {
                        val from = DataInputStream(it.getInputStream())
                        val length = from.readInt()
                        check(length in 1..100 * 1024) { "a message of $length bytes" }
                        val message = ByteArray(length).also(from::readFully)
                        val answer = Phone.fromWatch(context, message)
                        if (!losesAnswer.getAndSet(false)) {
                            DataOutputStream(it.getOutputStream()).run {
                                writeInt(answer.size)
                                write(answer)
                                flush()
                            }
                        }
                    }
                } catch (e: Exception) {
                    android.util.Log.w("Cymatix", "the mock watch was not answered", e)
                }
            }
        }
        return true
    }

    override fun control(what: String, with: String): String {
        val context = context!!.applicationContext
        val store = Phone.store(context)
        return when (what) {
            "collect" -> Phone.collect(context).let { "done" }
            "summarize" -> store.summarize(all = true).let { "done" }
            "pair" -> Phone.pair(context, with).let { "done" }
            "send_home" -> {
                Phone.sendHome(context)
                Phone.homeResult(context).orEmpty()
            }
            "lose_answer" -> losesAnswer.set(true).let { "done" }
            "ask" -> store.ask(with).joinToString(" | ").replace('\n', ' ')
            "status" -> store.status().toString()
            else -> "nothing is called $what"
        }
    }
}
