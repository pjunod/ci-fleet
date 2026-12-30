package tv.plurx.cifleet.core.push

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import tv.plurx.cifleet.core.nav.Deeplink
import tv.plurx.cifleet.core.nav.Destination
import tv.plurx.cifleet.core.nav.Route
import tv.plurx.cifleet.core.text.Span

/**
 * What the ongoing notification shows of one control in flight (the Live Activity's counterpart).
 *
 * It is `in_flight[].activity` of `/api/attention`, key for key: the app posts the notification with
 * it, and ci-fleet-notifier sends the same keys as the `data` of an FCM `activity` message
 * (cifleet/attention.py `_activity`, every value a string), so the collector words the lock screen
 * once for both.
 */
@Serializable
data class ActionActivity(
    /** "Drain runner 60 · host2". */
    val title: String,
    /** "Requested · not confirmed stopped", "Confirmed stopped". */
    val state: String,
    /** `in_flight`, `confirmed` or `ended`. */
    val phase: String,
    @SerialName("requested_at") val requestedAt: Long? = null,
    /** The job the runner is busy with, which a drain waits for. */
    @SerialName("job_name") val jobName: String? = null,
    @SerialName("job_started") val jobStarted: Long? = null,
    @SerialName("job_p50") val jobP50: Long? = null,
) {
    val isFinal: Boolean get() = phase != "in_flight"
    val isConfirmed: Boolean get() = phase == "confirmed"

    /** The busy job's start and its usual end (p50), in seconds on the clock they were sent on; null with no job. */
    val job: Job?
        get() {
            val name = jobName ?: return null
            val started = jobStarted ?: return null
            return Job(name, started, jobP50?.let { started + it })
        }

    class Job(val name: String, val started: Long, val usualEnd: Long?) {
        val p50: Long? get() = usualEnd?.let { it - started }
    }

    /**
     * The instants moved by `seconds`: the collector's clock to this device's, so the elapsed time the
     * notification words counts from the right moment whatever the two clocks say.
     */
    fun shifted(seconds: Long): ActionActivity = copy(requestedAt = requestedAt?.plus(seconds), jobStarted = jobStarted?.plus(seconds))

    /** "heavy-test · 8 min in · usual 17 min": the job a drain waits for, against what it usually takes. */
    fun jobLine(now: Long): String? {
        val job = job ?: return null
        val parts = mutableListOf(job.name, "${Span.text(now - job.started)} in")
        job.p50?.let { parts.add("usual ${Span.text(it)}") }
        return parts.joinToString(" · ")
    }

    /** How far the job is through its usual time, 0 to 1; null when no job is known or it has no p50. */
    fun progress(now: Long): Float? {
        val job = job ?: return null
        val p50 = job.p50?.takeIf { it > 0 } ?: return null
        return ((now - job.started).toFloat() / p50).coerceIn(0f, 1f)
    }

    companion object {
        /**
         * The state an FCM `activity` message carries: every value a string, an absent one empty.
         * Null when it lacks the words a notification cannot be drawn without.
         */
        fun of(data: Map<String, String>): ActionActivity? {
            fun text(key: String): String? = data[key]?.takeIf { it.isNotEmpty() }
            return ActionActivity(
                title = text("title") ?: return null,
                state = text("state") ?: return null,
                phase = text("phase") ?: return null,
                requestedAt = text("requested_at")?.toLongOrNull(),
                jobName = text("job_name"),
                jobStarted = text("job_started")?.toLongOrNull(),
                jobP50 = text("job_p50")?.toLongOrNull(),
            )
        }
    }
}

/** Where a tap on the ongoing notification lands: the action's own screen. */
fun actionLink(actionID: String): Deeplink = Deeplink(Destination.now, listOf(Route.Action(actionID)))
