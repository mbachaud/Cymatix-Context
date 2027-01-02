package com.cymatixcontext.sensors.watch

import android.content.Context
import android.os.SystemClock
import androidx.health.services.client.HealthServices
import androidx.health.services.client.PassiveListenerService
import androidx.health.services.client.data.DataPointContainer
import androidx.health.services.client.data.DataType
import androidx.health.services.client.data.PassiveListenerConfig
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.PeriodicWorkRequest
import androidx.work.WorkManager
import androidx.work.Worker
import androidx.work.WorkerParameters
import com.cymatixcontext.sensors.Link
import com.cymatixcontext.sensors.Reading
import com.cymatixcontext.sensors.Store
import com.google.android.gms.tasks.Tasks
import com.google.android.gms.wearable.CapabilityClient
import com.google.android.gms.wearable.MessageEvent
import com.google.android.gms.wearable.Wearable
import com.google.android.gms.wearable.WearableListenerService
import org.json.JSONObject
import java.time.Instant
import java.util.concurrent.TimeUnit

object Watch {
    fun store(context: Context) = Store.of(context, "watch")

    fun schedule(context: Context) {
        val work = PeriodicWorkRequest.Builder(Collect::class.java, 15, TimeUnit.MINUTES).build()
        WorkManager.getInstance(context)
            .enqueueUniquePeriodicWork("collect", ExistingPeriodicWorkPolicy.KEEP, work)
    }

    /** Health Services delivers in batches, without keeping the app awake. It
     *  forgets this when the watch restarts, so every [Collect] asks again. */
    fun listen(context: Context) {
        val client = HealthServices.getClient(context).passiveMonitoringClient
        val can = client.getCapabilitiesAsync().get(20, TimeUnit.SECONDS)
            .supportedDataTypesPassiveMonitoring
        val wanted = setOf(
            DataType.HEART_RATE_BPM, DataType.STEPS, DataType.FLOORS, DataType.CALORIES,
        ).filter { it in can }.toSet()
        val config = PassiveListenerConfig.builder().setDataTypes(wanted).build()
        client.setPassiveListenerServiceAsync(Passive::class.java, config).get(20, TimeUnit.SECONDS)
    }

    /** Hands a message to the phone, if one is in reach. A mock build, which has
     *  no data layer, puts its own here. */
    @Volatile
    var toPhone: (Context, ByteArray) -> Unit = ::overDataLayer

    /** Sends one batch. The next goes when this one is [confirmed]. */
    fun send(context: Context) {
        val batch = store(context).outbox("phone")
        if (batch.getJSONArray("texts").length() == 0) return
        toPhone(context, batch.toString().toByteArray())
    }

    fun confirmed(context: Context, answer: ByteArray) {
        store(context).confirm("phone", JSONObject(String(answer)).getLong("upto"))
        send(context)
    }

    private fun overDataLayer(context: Context, message: ByteArray) {
        val phones = Tasks.await(
            Wearable.getCapabilityClient(context)
                .getCapability(Link.PHONE, CapabilityClient.FILTER_REACHABLE),
            20, TimeUnit.SECONDS,
        ).nodes
        val phone = phones.firstOrNull { it.isNearby } ?: phones.firstOrNull() ?: return
        val sent = Wearable.getMessageClient(context).sendMessage(phone.id, Link.TEXTS, message)
        Tasks.await(sent, 20, TimeUnit.SECONDS)
    }
}

class Collect(context: Context, work: WorkerParameters) : Worker(context, work) {
    override fun doWork(): Result {
        // One part that fails, such as a phone out of reach, stops no other.
        val parts = listOf<() -> Unit>(
            { Watch.listen(applicationContext) },
            { Watch.store(applicationContext).summarize(all = false) },
            { Watch.send(applicationContext) },
        )
        for (part in parts) {
            try {
                part()
            } catch (e: Exception) {
                android.util.Log.w("Cymatix", "left for the next time", e)
            }
        }
        return Result.success()
    }
}

class Passive : PassiveListenerService() {
    override fun onNewDataPointsReceived(dataPoints: DataPointContainer) {
        val boot = Instant.ofEpochMilli(System.currentTimeMillis() - SystemClock.elapsedRealtime())
        // Whole seconds: the moment of the start is not exact to the millisecond.
        fun seconds(at: Instant) = at.epochSecond.toDouble()
        val readings = mutableListOf<Reading>()
        for (point in dataPoints.getData(DataType.HEART_RATE_BPM)) {
            // Zero while it is not on the wrist.
            if (point.value > 0) {
                readings += Reading("heart_rate", seconds(point.getTimeInstant(boot)), point.value)
            }
        }
        for (point in dataPoints.getData(DataType.STEPS)) {
            readings += Reading("steps", seconds(point.getEndInstant(boot)), point.value.toDouble())
        }
        for (point in dataPoints.getData(DataType.FLOORS)) {
            readings += Reading("floors", seconds(point.getEndInstant(boot)), point.value)
        }
        for (point in dataPoints.getData(DataType.CALORIES)) {
            readings += Reading("calories", seconds(point.getEndInstant(boot)), point.value)
        }
        Watch.store(this).record(readings)
    }
}

/** Runs on a thread of its own, also when the app is closed. */
class FromPhone : WearableListenerService() {
    override fun onMessageReceived(event: MessageEvent) {
        if (event.path != Link.CONFIRM) return
        try {
            Watch.confirmed(this, event.data)
        } catch (e: Exception) {
            android.util.Log.w("Cymatix", "the phone could not be answered", e)
        }
    }
}
