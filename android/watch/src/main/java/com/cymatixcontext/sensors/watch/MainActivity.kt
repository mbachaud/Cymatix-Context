package com.cymatixcontext.sensors.watch

import android.Manifest
import android.app.Activity
import android.content.pm.PackageManager
import android.os.Bundle
import android.view.Gravity
import android.widget.Button
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import java.util.concurrent.Executors

class MainActivity : Activity() {
    private val work = Executors.newSingleThreadExecutor()
    private lateinit var status: TextView

    override fun onCreate(state: Bundle?) {
        super.onCreate(state)
        status = TextView(this).apply { gravity = Gravity.CENTER }
        val page = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            // Room for the round edge.
            val edge = resources.displayMetrics.widthPixels / 7
            setPadding(edge / 2, edge, edge / 2, edge)
            addView(status)
            addView(
                Button(this@MainActivity).apply {
                    text = "Update now"
                    setOnClickListener { update() }
                },
            )
        }
        setContentView(ScrollView(this).apply { addView(page) })
        Watch.schedule(this)
        val first = arrayOf(
            Manifest.permission.BODY_SENSORS,
            Manifest.permission.ACTIVITY_RECOGNITION,
        )
        if (first.all { has(it) }) begin() else requestPermissions(first, 1)
    }

    private val refresh = object : Runnable {
        override fun run() {
            work.execute {
                val now = try {
                    describe()
                } catch (e: Exception) {
                    return@execute
                }
                runOnUiThread { status.text = now }
            }
            status.postDelayed(this, 10_000)
        }
    }

    override fun onResume() {
        super.onResume()
        status.postDelayed(refresh, 10_000)
    }

    override fun onPause() {
        status.removeCallbacks(refresh)
        super.onPause()
    }

    override fun onDestroy() {
        work.shutdown()
        super.onDestroy()
    }

    private fun has(permission: String) =
        checkSelfPermission(permission) == PackageManager.PERMISSION_GRANTED

    override fun onRequestPermissionsResult(code: Int, asked: Array<String>, given: IntArray) {
        super.onRequestPermissionsResult(code, asked, given)
        begin(mayAsk = code == 1)
    }

    /** The system allows asking for the background only after the rest. */
    private fun begin(mayAsk: Boolean = true) {
        val background = Manifest.permission.BODY_SENSORS_BACKGROUND
        if (mayAsk && has(Manifest.permission.BODY_SENSORS) && !has(background)) {
            requestPermissions(arrayOf(background), 2)
            return
        }
        show { Watch.listen(this) }
    }

    private fun update() = show {
        Watch.store(this).summarize(all = true)
        Watch.send(this)
        // The phone confirms soon after.
        Thread.sleep(1500)
    }

    private fun show(action: () -> Unit) {
        status.text = "…"
        work.execute {
            val problem = try {
                action()
                ""
            } catch (e: Exception) {
                "\n${e.message ?: e}"
            }
            val text = try {
                describe() + problem
            } catch (e: Exception) {
                e.message ?: e.toString()
            }
            runOnUiThread { status.text = text }
        }
    }

    private fun describe(): String {
        val status = Watch.store(this).status()
        val heart = status.getJSONObject("latest").optJSONObject("heart_rate")
        val waiting = status.getJSONObject("waiting").optInt("phone", status.getInt("texts"))
        return "Heart rate: ${heart?.getDouble("value")?.toInt() ?: "none yet"}\n" +
            "Readings: ${status.getInt("readings")}\n" +
            "Summaries: ${status.getInt("texts")}\n" +
            "Not on the phone yet: $waiting"
    }
}
