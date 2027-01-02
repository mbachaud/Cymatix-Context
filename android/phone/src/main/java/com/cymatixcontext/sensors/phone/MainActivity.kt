package com.cymatixcontext.sensors.phone

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.content.Intent
import android.content.res.Configuration
import android.os.Bundle
import android.view.WindowInsets
import android.view.WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import java.util.concurrent.Executors

class MainActivity : Activity() {
    private val work = Executors.newSingleThreadExecutor()
    private lateinit var status: TextView
    private lateinit var answer: TextView

    override fun onCreate(state: Bundle?) {
        super.onCreate(state)
        status = TextView(this)
        answer = TextView(this).apply { setTextIsSelectable(true) }
        val question = EditText(this).apply {
            hint = "How many steps did I take today?"
            setSingleLine()
        }
        val page = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            val edge = (16 * resources.displayMetrics.density).toInt()
            setPadding(edge, edge, edge, edge)
            addView(status)
            addView(button("Update now") { update() })
            addView(button("Pair with computer") { askForCode() })
            addView(question)
            addView(button("Ask") { ask(question.text.toString()) })
            addView(answer)
        }
        setContentView(
            ScrollView(this).apply {
                addView(page)
                setOnApplyWindowInsetsListener { view, insets ->
                    val bars = insets.getInsets(
                        WindowInsets.Type.systemBars() or WindowInsets.Type.ime(),
                    )
                    view.setPadding(bars.left, bars.top, bars.right, bars.bottom)
                    insets
                }
            },
        )
        // Dark signs on a light page; the theme leaves them white.
        val night = resources.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK
        val light = if (night == Configuration.UI_MODE_NIGHT_YES) 0 else APPEARANCE_LIGHT_STATUS_BARS
        window.insetsController?.setSystemBarsAppearance(light, APPEARANCE_LIGHT_STATUS_BARS)
        requestPermissions(arrayOf(Manifest.permission.ACTIVITY_RECOGNITION), 1)
        Phone.schedule(this)
        if (state == null) pairFrom(intent)
        show("")
    }

    /** The watch may send at any time. */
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
            status.postDelayed(this, 5_000)
        }
    }

    override fun onResume() {
        super.onResume()
        status.postDelayed(refresh, 5_000)
    }

    override fun onPause() {
        status.removeCallbacks(refresh)
        super.onPause()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        pairFrom(intent)
    }

    override fun onDestroy() {
        work.shutdown()
        super.onDestroy()
    }

    private fun button(text: String, action: () -> Unit) = Button(this).apply {
        this.text = text
        setOnClickListener { action() }
    }

    /** Does it beside the screen and shows what comes of it. */
    private fun show(text: String, action: () -> String? = { null }) {
        answer.text = text
        work.execute {
            val result = try {
                action()
            } catch (e: Exception) {
                e.message ?: e.toString()
            }
            val now = try {
                describe()
            } catch (e: Exception) {
                e.message ?: e.toString()
            }
            runOnUiThread {
                status.text = now
                answer.text = result ?: ""
            }
        }
    }

    private fun describe(): String {
        val status = Phone.store(this).status()
        val link = Phone.pairing(this)
        val home = when {
            link == null -> "not paired"
            else -> Phone.store(this).addressOf(link) + "\n" +
                (Phone.homeResult(this) ?: "nothing sent yet")
        }
        return "Summaries, with those of the watch: ${status.getInt("texts")}\n" +
            "Readings of this phone: ${status.getInt("readings")}\nComputer: $home\n"
    }

    private fun update() = show("Updating…") {
        Phone.collect(this)
        Phone.store(this).summarize(all = true)
        Phone.sendHome(this)
        null
    }

    private fun ask(question: String) {
        if (question.isBlank()) return
        show("Searching…") {
            val started = System.nanoTime()
            val found = Phone.store(this).ask(question)
            val took = (System.nanoTime() - started) / 1_000_000
            if (found.isEmpty()) "Nothing found ($took ms)"
            else found.joinToString("\n\n") + "\n\n$took ms"
        }
    }

    private fun askForCode() {
        val code = EditText(this).apply { hint = "cymatix://pair?…" }
        AlertDialog.Builder(this)
            .setTitle("Pairing code from cymatix-home")
            .setMessage("Scan the QR code with the camera app, or paste the code here.")
            .setView(code)
            .setPositiveButton("Next") { _, _ -> confirm(code.text.toString().trim()) }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private fun pairFrom(intent: Intent) {
        if (intent.action == Intent.ACTION_VIEW) intent.dataString?.let { confirm(it) }
    }

    /** Any web page can open a pairing link, so a person has to agree. */
    private fun confirm(link: String) {
        work.execute {
            val address = try {
                Phone.store(this).addressOf(link)
            } catch (e: Exception) {
                null
            }
            runOnUiThread {
                val dialog = AlertDialog.Builder(this)
                if (address == null) {
                    dialog.setMessage("This is not a pairing code.").setPositiveButton("OK", null)
                } else {
                    dialog.setTitle("Send health data to $address?")
                        .setMessage(
                            "All summaries of this phone and the watch will go to this " +
                                "computer. Agree only if you just made this code on it.",
                        )
                        .setPositiveButton("Send") { _, _ ->
                            show("Pairing…") {
                                Phone.pair(this, link)
                                Phone.sendHome(this)
                                null
                            }
                        }
                        .setNegativeButton("Cancel", null)
                }
                if (!isFinishing) dialog.show()
            }
        }
    }
}
