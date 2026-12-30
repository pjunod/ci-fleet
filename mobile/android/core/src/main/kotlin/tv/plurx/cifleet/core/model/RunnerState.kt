package tv.plurx.cifleet.core.model

import java.util.TimeZone
import tv.plurx.cifleet.core.text.Format

/**
 * The one state word a runner has, from what its owner and the forge report. The order is the
 * order of the checks: a drain not confirmed outranks everything, because the runner can still
 * take a job.
 */
enum class RunnerState(val raw: String) {
    drainRequested("drainRequested"),
    drained("drained"),
    offline("offline"),
    busy("busy"),
    idle("idle");

    /** Where it sorts on a host: what a person may have to act on first. */
    val rank: Long
        get() = when (this) {
            drainRequested -> 0
            offline -> 1
            busy -> 2
            idle -> 3
            drained -> 4
        }

    val label: String
        get() = when (this) {
            drainRequested -> "drain requested"
            drained -> "drained"
            offline -> "offline"
            busy -> "online, busy"
            idle -> "online, idle"
        }

    companion object {
        /** `RunnerState(rawValue:)`: the case with this raw value, or null. */
        fun fromRaw(raw: String): RunnerState? = entries.firstOrNull { it.raw == raw }

        /** The state of a runner, from what its owner and the forge report. */
        operator fun invoke(runner: Snapshot.Runner): RunnerState = when {
            runner.draining == true -> drainRequested
            runner.paused == true -> drained
            runner.online != true -> offline
            (runner.busy ?: 0) > 0 -> busy
            else -> idle
        }
    }
}

val Snapshot.Runner.state: RunnerState get() = RunnerState(this)

/** "Watchdog declined its last start at 09:03: insufficient host memory.", while that refusal stands. */
fun Snapshot.Runner.deferral(zone: TimeZone = TimeZone.getDefault()): String? {
    val deferred = startDeferred ?: return null
    return "Watchdog declined its last start" +
        (deferred.at?.let { " at ${Format.clock(it, zone = zone)}" } ?: "") +
        (deferred.reason?.let { ": $it" } ?: "") + "."
}

/** How it is run, as a person finds it on the host: "Incus VM plurx-heavy-60", "systemd unit". */
val Snapshot.Runner.form: String?
    get() = when (val kind = kind) {
        "incus" -> vm?.let { "Incus VM $it" } ?: "Incus VM"
        "systemd" -> "systemd unit"
        "launchd" -> "launchd service"
        "standby" -> "standby"
        else -> kind
    }
