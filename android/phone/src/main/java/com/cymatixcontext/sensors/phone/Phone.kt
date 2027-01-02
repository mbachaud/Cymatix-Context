package com.cymatixcontext.sensors.phone

import android.content.Context
import android.hardware.Sensor
import android.hardware.SensorEvent
import android.hardware.SensorEventListener
import android.hardware.SensorManager
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.os.BatteryManager
import android.os.Handler
import android.os.HandlerThread
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.PeriodicWorkRequest
import androidx.work.WorkManager
import androidx.work.Worker
import androidx.work.WorkerParameters
import com.cymatixcontext.sensors.Link
import com.cymatixcontext.sensors.Reading
import com.cymatixcontext.sensors.Store
import com.google.android.gms.tasks.Tasks
import com.google.android.gms.wearable.MessageEvent
import com.google.android.gms.wearable.Wearable
import com.google.android.gms.wearable.WearableListenerService
import org.json.JSONObject
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit

object Phone {
    fun store(context: Context) = Store.of(context, "phone")

    private fun notes(context: Context) =
        context.applicationContext.getSharedPreferences("phone", Context.MODE_PRIVATE)

    fun pairing(context: Context): String? = notes(context).getString("pairing", null)

    /** A new computer has nothing yet, so it gets everything. */
    fun pair(context: Context, link: String) {
        store(context).addressOf(link)
        store(context).forget("home")
        notes(context).edit().putString("pairing", link).remove("home_result").commit()
    }

    fun homeResult(context: Context): String? = notes(context).getString("home_result", null)

    fun schedule(context: Context) {
        val work = PeriodicWorkRequest.Builder(Collect::class.java, 15, TimeUnit.MINUTES).build()
        WorkManager.getInstance(context)
            .enqueueUniquePeriodicWork("collect", ExistingPeriodicWorkPolicy.KEEP, work)
    }

    /** One look at the sensors of the phone. */
    fun collect(context: Context) {
        val now = System.currentTimeMillis() / 1000.0
        val readings = mutableListOf<Reading>()
        val seen = look(context)
        seen[Sensor.TYPE_PRESSURE]?.let { readings += Reading("pressure", now, it) }
        seen[Sensor.TYPE_LIGHT]?.let { readings += Reading("light", now, it) }
        seen[Sensor.TYPE_STEP_COUNTER]?.let { total ->
            // It counts since the phone was started.
            val last = notes(context).getFloat("steps", -1f).toDouble()
            notes(context).edit().putFloat("steps", total.toFloat()).commit()
            val steps = if (total >= last) total - last else total
            if (last >= 0 && steps > 0) readings += Reading("steps", now, steps)
        }
        val battery = context.getSystemService(BatteryManager::class.java)
            .getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY)
        if (battery in 0..100) readings += Reading("battery", now, battery.toDouble())
        store(context).record(readings)
    }

    private fun look(context: Context): Map<Int, Double> {
        val sensors = context.getSystemService(SensorManager::class.java)
        val seen = ConcurrentHashMap<Int, Double>()
        val listener = object : SensorEventListener {
            override fun onSensorChanged(event: SensorEvent) {
                seen[event.sensor.type] = event.values[0].toDouble()
            }

            override fun onAccuracyChanged(sensor: Sensor, accuracy: Int) = Unit
        }
        val thread = HandlerThread("sensors").apply { start() }
        try {
            // Without the permission for steps that sensor only stays silent.
            val wanted = listOf(Sensor.TYPE_PRESSURE, Sensor.TYPE_LIGHT, Sensor.TYPE_STEP_COUNTER)
                .mapNotNull { sensors.getDefaultSensor(it) }
                .filter {
                    sensors.registerListener(
                        listener, it, SensorManager.SENSOR_DELAY_NORMAL, Handler(thread.looper),
                    )
                }
            val until = System.nanoTime() + TimeUnit.SECONDS.toNanos(4)
            while (seen.size < wanted.size && System.nanoTime() < until) Thread.sleep(100)
        } finally {
            sensors.unregisterListener(listener)
            thread.quitSafely()
        }
        return seen
    }

    /** Stores a batch of the watch and returns what confirms it. */
    fun fromWatch(context: Context, message: ByteArray): ByteArray =
        store(context).receive(JSONObject(String(message))).toString().toByteArray()

    private fun onWifi(context: Context): Boolean {
        val networks = context.getSystemService(ConnectivityManager::class.java)
        val now = networks.getNetworkCapabilities(networks.activeNetwork) ?: return false
        return now.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) ||
            now.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET)
    }

    /** Away from home nobody at that address has the key, so nothing is confirmed
     *  and the texts wait. */
    @Synchronized
    fun sendHome(context: Context) {
        val link = pairing(context) ?: return
        val time = android.text.format.DateFormat.getTimeFormat(context).format(java.util.Date())
        val result = try {
            if (onWifi(context)) "sent ${store(context).pushHome(link)} at $time"
            else "waiting for Wi-Fi at $time"
        } catch (e: IllegalStateException) {
            "not reached at $time: ${e.message}"
        }
        notes(context).edit().putString("home_result", result).commit()
    }
}

class Collect(context: Context, work: WorkerParameters) : Worker(context, work) {
    override fun doWork(): Result {
        Phone.collect(applicationContext)
        Phone.store(applicationContext).summarize(all = false)
        Phone.sendHome(applicationContext)
        return Result.success()
    }
}

/** Runs on a thread of its own, also when the app is closed. */
class FromWatch : WearableListenerService() {
    override fun onMessageReceived(event: MessageEvent) {
        if (event.path != Link.TEXTS) return
        // A batch that fails is not confirmed, and comes again.
        try {
            val answer = Wearable.getMessageClient(this).sendMessage(
                event.sourceNodeId, Link.CONFIRM, Phone.fromWatch(this, event.data),
            )
            Tasks.await(answer, 10, TimeUnit.SECONDS)
        } catch (e: Exception) {
            android.util.Log.w("Cymatix", "a batch from the watch was not stored", e)
        }
    }
}
