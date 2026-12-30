package tv.plurx.cifleet.core.model

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.JsonElement

// The models behind More's read lists. Every field a screen does not strictly need is optional, and
// keys the collector adds later are ignored.

// MARK: - Pull requests (cifleet/prs.py `slim`, as carried in `/api/snapshot` `prs`)

@Serializable
data class PullRequest(
    val repo: String? = null,
    val number: Long? = null,
    val title: String? = null,
    @SerialName("head_ref") val headRef: String? = null,
    @SerialName("base_ref") val baseRef: String? = null,
    val sha: String? = null,
    val author: String? = null,
    val owner: String? = null,
    @SerialName("updated_ts") val updatedTS: Long? = null,
    @SerialName("created_ts") val createdTS: Long? = null,
    /** True a conflict, false clean, null not known (a draft, or still being checked). */
    val conflict: Boolean? = null,
    val draft: Boolean? = null,
    /**
     * `failed`, `unsatisfiable`, `offline`, `conflict`, `review`, `missing`, `unknown`, `running`,
     * `no_checks`, `ready`, `draft_green`.
     */
    val state: String? = null,
    /** `attention`, `ci` or `ready`. */
    val group: String? = null,
    val checks: Checks? = null,
    val counts: Map<String, Long>? = null,
    @SerialName("jobs_total") val jobsTotal: Long? = null,
    val eta: Long? = null,
    val missing: List<String>? = null,
    val approvals: Approvals? = null,
    val stages: Long? = null,
    val efforts: List<Effort>? = null,
    @SerialName("effort_state") val effortState: String? = null,
) {
    val attribution get() = Snapshot.EffortAttribution(efforts, effortState)
    val id: String get() = "${repo ?: ""}#${number ?: 0}"

    @Serializable
    data class Effort(val id: String, val url: String? = null)

    @Serializable
    data class Checks(
        val source: String? = null,
        val passed: Long? = null,
        val total: Long? = null,
        val failed: Long? = null,
        val green: Boolean? = null,
    )

    @Serializable
    data class Approvals(
        val required: Long? = null,
        val given: Long? = null,
    )
}

// MARK: - Capacity (`/api/capacity`)

@Serializable
data class CapacityView(
    val available: Boolean? = null,
    val current: Boolean? = null,
    val error: String? = null,
    @SerialName("observed_at") val observedAt: Long? = null,
    @SerialName("server_now") val serverNow: Long? = null,
    @SerialName("window_days") val windowDays: Long? = null,
    val totals: Totals? = null,
    val burden: Burden? = null,
    val coverage: JsonElement? = null,
    val nonadditive: String? = null,
    /** Host -> its slot use per hour over the last day, sampled each minute (first page of selectors only). */
    @SerialName("host_hours") val hostHours: Map<String, List<HostHour>>? = null,
    val items: List<Item>,
    @SerialName("total_matches") val totalMatches: Long? = null,
    val truncated: Boolean? = null,
) {
    /** One hour of a host's slots: the share busy (null when it offered none) and the minutes all were. */
    @Serializable
    data class HostHour(
        val hour: Long,
        val busy: Double? = null,
        @SerialName("full_minutes") val fullMinutes: Long? = null,
        @SerialName("sampled_minutes") val sampledMinutes: Long? = null,
    )

    @Serializable
    data class Totals(
        val registered: Long? = null,
        @SerialName("online_registrations") val onlineRegistrations: Long? = null,
        @SerialName("observed_service_slots") val observedServiceSlots: Long? = null,
        @SerialName("qualified_service_slots") val qualifiedServiceSlots: Long? = null,
        @SerialName("known_busy_slots") val knownBusySlots: Long? = null,
        @SerialName("known_free_slots") val knownFreeSlots: Long? = null,
        @SerialName("occupancy_unknown_slots") val occupancyUnknownSlots: Long? = null,
    )

    @Serializable
    data class Burden(
        val quality: String? = null,
        @SerialName("sampled_ready_job_seconds") val sampledReadyJobSeconds: Long? = null,
        @SerialName("monitoring_span_seconds") val monitoringSpanSeconds: Long? = null,
        val interpretation: String? = null,
    )

    /** One selector: the labels a job asks for, in one repository. */
    @Serializable
    data class Item(
        @SerialName("selector_key") val selectorKey: String,
        val repo: String? = null,
        val labels: List<String>? = null,
        val registered: Long? = null,
        @SerialName("online_registrations") val onlineRegistrations: Long? = null,
        @SerialName("observed_service_slots") val observedServiceSlots: Long? = null,
        @SerialName("known_busy_slots") val knownBusySlots: Long? = null,
        @SerialName("known_free_slots") val knownFreeSlots: Long? = null,
        @SerialName("ready_jobs_observed") val readyJobsObserved: Long? = null,
        @SerialName("ready_jobs_uncertain") val readyJobsUncertain: Long? = null,
        /** The physical hosts the collector can place behind the selector, and the first few by name. */
        @SerialName("known_physical_hosts") val knownPhysicalHosts: Long? = null,
        /** Of those, the hosts with a qualified runner online now. */
        @SerialName("qualified_online_physical_hosts") val qualifiedOnlinePhysicalHosts: Long? = null,
        /** Registrations whose physical host the collector cannot name. */
        @SerialName("unknown_physical_resources") val unknownPhysicalResources: Long? = null,
        @SerialName("host_excerpt") val hostExcerpt: List<String>? = null,
        val forecast: String? = null,
        val gaps: List<String>? = null,
        val current: Boolean? = null,
        val recommendation: Recommendation? = null,
    ) {
        val id: String get() = selectorKey
    }

    @Serializable
    data class Recommendation(
        val category: String? = null,
        @SerialName("next_step") val nextStep: String? = null,
        val executable: Boolean? = null,
    )
}

/** `/api/overflow`: the AWS overflow scaler's last status. */
@Serializable
data class OverflowStatus(
    /** `missing` when the scaler has sent no status. */
    val state: String? = null,
    val live: Boolean? = null,
    val reason: String? = null,
    val age: Long? = null,
    val now: Long? = null,
    /** The host the scaler says it runs on; null from a scaler that predates saying. */
    val host: String? = null,
    /** The scaler's pools; absent when it has sent no status. `liveVMs` is null when the status is not live. */
    val pools: List<Pool>? = null,
    /** The VMs the scaler has open, each with what it is doing. */
    val vms: List<VM>? = null,
    val config: Config? = null,
    val spend: Spend? = null,
    val paused: Boolean? = null,
) {
    @Serializable
    data class Pool(
        val name: String,
        /** The lanes this pool's VMs serve. */
        val labels: List<String>? = null,
        @SerialName("live_vms") val liveVMs: Long? = null,
        @SerialName("max_vms") val maxVMs: Long? = null,
    ) {
        val id: String get() = name
    }

    @Serializable
    data class VM(
        val pool: String? = null,
        val type: String? = null,
        val spot: Boolean? = null,
        /** `busy`, `ready` (idle), or a phase on the way up or down. */
        val state: String? = null,
        @SerialName("idle_since") val idleSince: Double? = null,
    )

    @Serializable
    data class Config(
        /** Seconds an idle VM is kept before the scaler stops it. */
        @SerialName("idle_limit_s") val idleLimit: Long? = null,
        @SerialName("monthly_ceiling_vm_hours") val monthlyCeiling: Double? = null,
    )

    /** VM-hours this calendar month against the month's ceiling. */
    @Serializable
    data class Spend(
        @SerialName("vm_hours") val vmHours: Double? = null,
        val ceiling: Double? = null,
    )
}

/** The recovery supervisor's policy (`/api/supervisor`): whether anything is recovered without a person. */
@Serializable
data class SupervisorView(
    val policy: Policy? = null,
) {
    @Serializable
    data class Policy(
        /** `observe`, `manual` or `guarded`. */
        val mode: String? = null,
    )
}

// MARK: - Lane (`/api/lane`)

@Serializable
data class LaneView(
    val now: Long? = null,
    val mode: Mode? = null,
    val controller: Controller? = null,
    val kpis: KPIs? = null,
    val active: List<Request>? = null,
    val last24h: List<Hour>? = null,
    val built: Built? = null,
    @SerialName("batch_counts") val batchCounts: Map<String, Long>? = null,
    val error: String? = null,
    val fresh: Boolean? = null,
) {
    @Serializable
    data class Mode(
        val mode: String? = null,
        val paused: Boolean? = null,
        val by: String? = null,
        val at: Long? = null,
    )

    @Serializable
    data class Controller(
        val state: String? = null,
        val explanation: String? = null,
    )

    @Serializable
    data class KPIs(
        @SerialName("heavy_runs") val heavyRuns: Long? = null,
        @SerialName("unrequested_runs") val unrequestedRuns: Long? = null,
        @SerialName("passed_prs") val passedPRs: Long? = null,
        @SerialName("landed_prs") val landedPRs: Long? = null,
        @SerialName("runs_per_merged_pr") val runsPerMergedPR: Double? = null,
        @SerialName("shadow_runs") val shadowRuns: Long? = null,
        @SerialName("shadow_solo") val shadowSolo: Long? = null,
        @SerialName("wasted_24h") val wasted24h: Long? = null,
        @SerialName("requests_24h") val requests24h: Long? = null,
        @SerialName("needs_you") val needsYou: Long? = null,
    )

    /** A lane request (cifleet/lane.py `public`). */
    @Serializable
    data class Request(
        val id: Long? = null,
        val repo: String? = null,
        val pr: Long? = null,
        val head: String? = null,
        val state: String? = null,
        @SerialName("state_at") val stateAt: Long? = null,
        @SerialName("requested_at") val requestedAt: Long? = null,
        val title: String? = null,
        val reason: String? = null,
        @SerialName("batch_id") val batchID: Long? = null,
    )

    @Serializable
    data class Hour(
        val hour: Long? = null,
        val requests: Long? = null,
        val engaged: Long? = null,
        val saved: Long? = null,
    )

    @Serializable
    data class Built(
        @SerialName("batch_execution") val batchExecution: Boolean? = null,
        val why: String? = null,
    )
}

// MARK: - Scheduler (`/api/scheduler`)

@Serializable
data class SchedulerView(
    val configured: Boolean,
    val repo: String? = null,
    val received: Long? = null,
    val now: Long? = null,
    /** The controller's last report; null before it has reported. */
    val controller: Controller? = null,
) {
    @Serializable
    data class Controller(
        val mode: String? = null,
        val generation: Long? = null,
        val hosts: List<Host>? = null,
        val lease: Lease? = null,
        val decision: Decision? = null,
        @SerialName("queue_status") val queueStatus: QueueStatus? = null,
    )

    @Serializable
    data class Host(
        val name: String,
        val enabled: Boolean? = null,
        val enrolled: Boolean? = null,
        /** `none`, `draining` or `drained`. */
        val drain: String? = null,
        /** `reachable`, `unavailable`, `unverified` or `busy`. */
        val health: String? = null,
        val available: Vector? = null,
        val reserved: Vector? = null,
        @SerialName("valid_until") val validUntil: Long? = null,
    ) {
        val id: String get() = name
    }

    @Serializable
    data class Vector(
        val vcpus: Long? = null,
        @SerialName("memory_mib") val memoryMiB: Long? = null,
        @SerialName("disk_bytes") val diskBytes: Long? = null,
    )

    @Serializable
    data class Lease(
        val phase: String? = null,
    )

    @Serializable
    data class Decision(
        val status: String? = null,
        val repo: String? = null,
        val host: String? = null,
    )

    @Serializable
    data class QueueStatus(
        @SerialName("observed_at") val observedAt: Long? = null,
        val attempts: List<Attempt>? = null,
    )

    /** `state` is `waiting`, `no_capacity` or `yielded`. */
    @Serializable
    data class Attempt(
        val state: String? = null,
    )
}

// MARK: - Failures (`/api/failures`, cifleet/failures.py `summarize`)

@Serializable
data class FailuresView(
    val generated: Long? = null,
    val days: Long? = null,
    val total: Long? = null,
    @SerialName("by_side") val bySide: Map<String, Long>? = null,
    val causes: List<Cause>? = null,
    val truncated: Boolean? = null,
    val recent: List<Row>? = null,
    /** Failed jobs whose logs are not read yet. */
    val pending: Long? = null,
    /** The earliest the ledger holds. */
    val oldest: Long? = null,
) {
    @Serializable
    data class Cause(
        val cause: String,
        val title: String? = null,
        val side: String? = null,
        val count: Long? = null,
        val first: Long? = null,
        val last: Long? = null,
        val runners: List<RunnerCount>? = null,
        val example: Example? = null,
    ) {
        val id: String get() = cause
    }

    @Serializable
    data class RunnerCount(
        val runner: String,
        val count: Long? = null,
    )

    @Serializable
    data class Example(
        val repo: String? = null,
        val name: String? = null,
        val runner: String? = null,
        val step: String? = null,
        val line: String? = null,
    )

    @Serializable
    data class Row(
        @SerialName("task_id") val taskID: Long,
        val repo: String? = null,
        val name: String? = null,
        val runner: String? = null,
        val stopped: Long? = null,
        val cause: String? = null,
        val side: String? = null,
        val step: String? = null,
        val line: String? = null,
    ) {
        val id: Long get() = taskID
    }
}

// MARK: - Catalog (`/api/catalog`)

@Serializable
data class CatalogView(
    val revision: Long? = null,
    val repo: String? = null,
    val branch: String? = null,
    val repos: List<String>? = null,
    val jobs: Map<String, JsonElement>? = null,
    val images: Map<String, JsonElement>? = null,
    val removed: Map<String, JsonElement>? = null,
    val editable: Boolean? = null,
)

// MARK: - Finished jobs (`/api/finished`)

/** One page of finished jobs, newest first (cifleet/collector.py `finished_page`). */
@Serializable
data class FinishedPage(
    val items: List<Item>,
    val total: Long? = null,
    val since: Long? = null,
    val until: Long? = null,
) {
    @Serializable
    data class Item(
        @SerialName("task_id") val taskID: Long,
        @SerialName("job_id") val jobID: Long? = null,
        val name: String? = null,
        val repo: String? = null,
        val runner: String? = null,
        val status: String? = null,
        val started: Long? = null,
        val stopped: Long? = null,
    ) {
        val id: Long get() = taskID
    }
}
