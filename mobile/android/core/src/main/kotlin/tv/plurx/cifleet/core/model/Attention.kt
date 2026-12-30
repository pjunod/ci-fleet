package tv.plurx.cifleet.core.model

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import tv.plurx.cifleet.core.push.ActionActivity

/**
 * `GET /api/attention`: what needs a person now (cifleet/attention.py).
 *
 * Only `items`, `in_flight` and `waiting` shapes the screens cannot draw without are required.
 * Every other field is optional and unknown keys are ignored, so a collector that adds a field
 * never breaks a shipped app; one that removes or retypes a required field fails the contract tests.
 */
@Serializable
data class Attention(
    val schema: Long? = null,
    /**
     * When the collector built the snapshot this was reduced from. Absent from the validator:
     * read it from `Reading.generated`, which also covers a 304.
     */
    val generated: Long? = null,
    /** The forge answered the collector's last poll and the snapshot is recent. */
    val fresh: Boolean? = null,
    /** Sources the collector could not read; their counts are `null`, never zero. */
    val unavailable: List<String>? = null,
    val sources: Sources? = null,
    val counts: Counts? = null,
    val items: List<Item>,
    @SerialName("in_flight") val inFlight: List<InFlight>,
    /** `actor` when the read named an operator, `all` otherwise. */
    @SerialName("in_flight_scope") val inFlightScope: String? = null,
    val waiting: Waiting,
    /** One row per host, worst first. Absent from a collector that predates it. */
    val hosts: List<HostState>? = null,
    /** When Operations last committed the evidence its incidents rest on. */
    @SerialName("committed_at") val committedAt: Long? = null,
    /** Whether notifications reach the registered devices. Absent from a collector without push. */
    val push: PushHealth? = null,
) {
    @Serializable
    data class Sources(
        val expected: Long? = null,
        val reporting: Long? = null,
        val silent: List<String>? = null,
    )

    @Serializable
    data class Counts(
        val attention: Long? = null,
        val incidents: Long? = null,
        @SerialName("incidents_other") val incidentsOther: Long? = null,
        @SerialName("jobs_waiting") val jobsWaiting: Long? = null,
        val requests: Long? = null,
    )

    @Serializable
    data class Target(
        val route: String,
        val id: String,
    )

    @Serializable
    data class Item(
        val id: String,
        val kind: String,
        val severity: String? = null,
        val glyph: String? = null,
        val tone: String? = null,
        val title: String,
        val detail: String? = null,
        val since: Long? = null,
        val quality: String? = null,
        val notify: Boolean? = null,
        val interruption: String? = null,
        val target: Target? = null,
        @SerialName("incident_ids") val incidentIDs: List<String>? = null,
        /** The pool a selector item is about, and the waiting jobs it holds. */
        val pool: String? = null,
        @SerialName("job_ids") val jobIDs: List<Long>? = null,
        /** The one control its owner offers that would clear it. */
        val control: Control? = null,
        /** The item as a statement of what is wrong, for the screen about it alone. */
        val headline: String? = null,
    )

    @Serializable
    data class Control(
        val action: String,
        val target: String,
        val runner: String? = null,
        val title: String? = null,
    )

    /**
     * A host's state word, mark and rank, and the facts behind the word (`detail`, joined with a
     * middle dot). `claims` and `waitingChanges` are null when the ledger or inbox was not read.
     */
    @Serializable
    data class HostState(
        val name: String,
        val alias: String? = null,
        val cloud: Boolean? = null,
        val state: String,
        val label: String,
        val glyph: String? = null,
        val tone: String? = null,
        val rank: Long? = null,
        val observed: Boolean? = null,
        val claims: Long? = null,
        @SerialName("waiting_changes") val waitingChanges: Long? = null,
        val runners: Long? = null,
        @SerialName("busy_runners") val busyRunners: Long? = null,
        val detail: List<String>? = null,
    ) {
        val id: String get() = name
    }

    @Serializable
    data class InFlight(
        @SerialName("action_id") val actionID: String,
        @SerialName("short_id") val shortID: String? = null,
        val action: String? = null,
        val target: String? = null,
        val host: String? = null,
        val actor: String? = null,
        val title: String,
        val state: String? = null,
        @SerialName("state_text") val stateText: String? = null,
        val detail: String? = null,
        val glyph: String? = null,
        val tone: String? = null,
        @SerialName("requested_at") val requestedAt: Long? = null,
        /** What the lock screen shows of it: the ongoing notification's state, as the notifier also sends it. */
        val activity: ActionActivity? = null,
        /** The job the runner is busy with, which a drain waits for. */
        @SerialName("busy_job") val busyJob: BusyJob? = null,
    ) {
        val id: String get() = actionID
    }

    @Serializable
    data class BusyJob(
        @SerialName("job_id") val jobID: Long? = null,
        val name: String,
        val started: Long? = null,
        val p50: Long? = null,
    )

    @Serializable
    data class Waiting(
        val total: Long,
        @SerialName("needs_person") val needsPerson: Long? = null,
        @SerialName("by_class") val byClass: List<ClassCount>,
        val jobs: List<Job>,
        val truncated: Boolean? = null,
    )

    @Serializable
    data class ClassCount(
        @SerialName("class") val kind: String,
        val label: String,
        val count: Long,
        val tone: String? = null,
    ) {
        val id: String get() = kind
    }

    @Serializable
    data class Job(
        @SerialName("job_id") val jobID: Long,
        @SerialName("run_id") val runID: Long? = null,
        val name: String,
        val repo: String? = null,
        val pr: String? = null,
        val pool: String? = null,
        @SerialName("class") val kind: String,
        val label: String? = null,
        val tone: String? = null,
        val glyph: String? = null,
        @SerialName("needs_person") val needsPerson: Boolean? = null,
        /** The instant it became ready; the wait is the collector's clock minus this. */
        val since: Long? = null,
        val why: String? = null,
        /** What the verdict means, and what to do about it. */
        val headline: String? = null,
        val advice: String? = null,
    ) {
        val id: Long get() = jobID
    }
}
