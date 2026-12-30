package tv.plurx.cifleet.core.model

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.JsonElement

/**
 * `GET /api/snapshot`: the fleet as the collector last read it (cifleet/fleet.py `build_snapshot`).
 *
 * Only the lists the Fleet screens draw (`hosts`, `runners`, `jobs`, `pools`) are required.
 * `activity`, `prs`, `finished`, `finished_page` and `audit` are kept as raw JSON.
 */
@Serializable
data class Snapshot(
    val generated: Long? = null,
    val age: Long? = null,
    val fresh: Boolean? = null,
    val forge: Forge? = null,
    val counts: Counts? = null,
    /** Waiting jobs by class (`blocked`, `offline_only`, `busy`, ...). */
    val classes: Map<String, Long>? = null,
    @SerialName("oldest_wait") val oldestWait: Long? = null,
    val alerts: List<Alert>? = null,
    val hosts: List<Host>,
    val runners: List<Runner>,
    val jobs: Jobs,
    val pools: List<Pool>,
    val drift: List<Drift>? = null,
    val activity: JsonElement? = null,
    val prs: List<PullRequest>? = null,
    val finished: JsonElement? = null,
    @SerialName("finished_page") val finishedPage: JsonElement? = null,
    val audit: JsonElement? = null,
    /** Agent reports keyed by host or guest name. */
    val agents: Map<String, Agent>? = null,
    val overflow: Overflow? = null,
    @SerialName("pr_efforts") val prEfforts: Map<String, EffortAttribution>? = null,
) {
    @Serializable
    data class EffortAttribution(
        val efforts: List<PullRequest.Effort>? = null,
        @SerialName("effort_state") val state: String? = null,
    )

    fun attribution(repo: String?, number: Long?): EffortAttribution? {
        if (repo == null || repo.split('/').size != 2 || number == null || number <= 0) return null
        val pr = prs.orEmpty().firstOrNull { it.repo.equals(repo, ignoreCase = true) && it.number == number }
        if (pr != null && (pr.efforts != null || pr.effortState != null)) return pr.attribution
        return prEfforts?.get("${repo.lowercase()}#$number")
    }

    /**
     * What is known of a pause: who the owner's marker names, the drain the journal holds for it
     * (null when the marker was not written through the collector), and when the collector saw the
     * stop confirmed (null while it reads draining, or when the collector did not watch it happen).
     */
    @Serializable
    data class Pause(
        val by: String? = null,
        val reason: String? = null,
        val at: Long? = null,
        @SerialName("action_id") val actionID: String? = null,
        @SerialName("confirmed_at") val confirmedAt: Long? = null,
        /** False when the journal could not be read: `reason`, `at` and `actionID` are then unknown, not absent. */
        val journal: Boolean? = null,
        /** What the owning agent answered to the drain: where it wrote the marker. */
        val receipt: String? = null,
    )

    @Serializable
    data class StartDeferred(
        /** When the watchdog run that declined it finished. */
        val at: Long? = null,
        val reason: String? = null,
    )

    @Serializable
    data class Forge(
        val ok: Boolean? = null,
        val error: String? = null,
        val version: String? = null,
        val url: String? = null,
        val org: String? = null,
        val repo: String? = null,
        @SerialName("repo_url") val repoURL: String? = null,
        val repos: List<Repo>? = null,
        @SerialName("org_error") val orgError: String? = null,
        @SerialName("runner_scope") val runnerScope: String? = null,
        @SerialName("queue_scope") val queueScope: String? = null,
        @SerialName("source_head") val sourceHead: String? = null,
        @SerialName("api_calls") val apiCalls: Long? = null,
        @SerialName("poll_seconds") val pollSeconds: Double? = null,
    )

    @Serializable
    data class Repo(
        val name: String,
        val watched: Boolean? = null,
        @SerialName("source_head") val sourceHead: String? = null,
        val error: String? = null,
        @SerialName("pulls_error") val pullsError: String? = null,
        @SerialName("pulls_loaded") val pullsLoaded: Boolean? = null,
    ) {
        val id: String get() = name
    }

    @Serializable
    data class Counts(
        val registered: Long? = null,
        val online: Long? = null,
        val offline: Long? = null,
        val busy: Long? = null,
        val running: Long? = null,
        val waiting: Long? = null,
        val blocked: Long? = null,
        val unsatisfiable: Long? = null,
        val drift: Long? = null,
        val stale: Long? = null,
        val agents: Long? = null,
        val prs: Long? = null,
        @SerialName("prs_attention") val prsAttention: Long? = null,
        @SerialName("unclaimed_activity") val unclaimedActivity: Long? = null,
    )

    @Serializable
    data class Alert(
        val severity: String? = null,
        val kind: String,
        val pool: String? = null,
        val registered: Long? = null,
        @SerialName("next_schedule") val nextSchedule: Long? = null,
    )

    @Serializable
    data class Host(
        val name: String,
        val alias: String? = null,
        val voter: Boolean? = null,
        val cloud: Boolean? = null,
        val runners: List<String>? = null,
        @SerialName("host_names") val hostNames: List<String>? = null,
        @SerialName("reporting_agents") val reportingAgents: List<String>? = null,
        @SerialName("metrics_agent") val metricsAgent: String? = null,
        @SerialName("agent_age") val agentAge: Long? = null,
        val metrics: Metrics? = null,
        val vms: List<VM>? = null,
        val watchdog: JsonElement? = null,
    ) {
        val id: String get() = name
    }

    @Serializable
    data class Metrics(
        @SerialName("mem_total") val memTotal: Long? = null,
        @SerialName("cpu_cores") val cpuCores: Long? = null,
        @SerialName("mem_used") val memUsed: MemUsed? = null,
    )

    @Serializable
    data class MemUsed(
        val ci: Long? = null,
        val plurx: Long? = null,
        val other: Long? = null,
    )

    @Serializable
    data class VM(
        val name: String,
        val status: String? = null,
        val controls: List<String>? = null,
    ) {
        val id: String get() = name
    }

    @Serializable
    data class Usage(
        val rss: Long? = null,
        @SerialName("mem_cap") val memCap: Long? = null,
    )

    @Serializable
    data class Runner(
        val id: Long,
        val name: String,
        val scope: String? = null,
        @SerialName("scope_repo") val scopeRepo: String? = null,
        val neutral: String? = null,
        val cloud: Boolean? = null,
        val uuid: String? = null,
        val host: String? = null,
        val alias: String? = null,
        val voter: Boolean? = null,
        val labels: List<String>? = null,
        @SerialName("labels_state") val labelsState: String? = null,
        val status: String? = null,
        val online: Boolean? = null,
        @SerialName("expected_offline") val expectedOffline: Boolean? = null,
        val paused: Boolean? = null,
        val draining: Boolean? = null,
        val version: String? = null,
        val capacity: Long? = null,
        val busy: Long? = null,
        val tasks: List<Long>? = null,
        @SerialName("idle_since") val idleSince: Long? = null,
        @SerialName("offline_reason") val offlineReason: String? = null,
        val agent: String? = null,
        val controls: List<String>? = null,
        val hygiene: JsonElement? = null,
        val execution: JsonElement? = null,
        val usage: Usage? = null,
        val shutdown: JsonElement? = null,
        @SerialName("restart_pending") val restartPending: JsonElement? = null,
        val reconfiguring: Boolean? = null,
        /** How it is run (`incus`, `systemd`, `launchd`), and the VM it is when it is one. */
        val kind: String? = null,
        val vm: String? = null,
        /** Present while the owner's pause marker stands. */
        val pause: Pause? = null,
        /** The host watchdog's last refusal to start this runner's stopped VM, while it stands. */
        @SerialName("start_deferred") val startDeferred: StartDeferred? = null,
    )

    @Serializable
    data class Jobs(
        val running: List<Job>,
        val waiting: List<Job>,
        val blocked: List<Job>,
    )

    /** A job in any of the three lists; the waiting and blocked ones carry `kind` and `reason`. */
    @Serializable
    data class Job(
        @SerialName("job_id") val jobID: Long,
        val repo: String? = null,
        @SerialName("repo_id") val repoID: Long? = null,
        val attempt: Long? = null,
        @SerialName("task_id") val taskID: Long? = null,
        val name: String,
        @SerialName("runs_on") val runsOn: List<String>? = null,
        val pool: String? = null,
        @SerialName("run_id") val runID: Long? = null,
        @SerialName("run_index") val runIndex: Long? = null,
        @SerialName("run_status") val runStatus: String? = null,
        val workflow: String? = null,
        val pr: String? = null,
        val title: String? = null,
        val needs: List<String>? = null,
        // Running.
        val runner: String? = null,
        val host: String? = null,
        val started: Long? = null,
        val elapsed: Long? = null,
        @SerialName("elapsed_exact") val elapsedExact: Boolean? = null,
        val p50: Long? = null,
        val usage: Usage? = null,
        val attributed: Boolean? = null,
        @SerialName("runner_uuid") val runnerUUID: String? = null,
        // Waiting and blocked.
        val ready: Long? = null,
        @SerialName("ready_exact") val readyExact: Boolean? = null,
        @SerialName("waiting_observed") val waitingObserved: Long? = null,
        @SerialName("wait_from") val waitFrom: Long? = null,
        @SerialName("wait_exact") val waitExact: Boolean? = null,
        val waited: Long? = null,
        @SerialName("class") val kind: String? = null,
        val reason: String? = null,
        val flags: List<String>? = null,
        val notes: List<String>? = null,
        val eligible: List<String>? = null,
        val offline: List<OfflineRunner>? = null,
        val busy: List<BusyRunner>? = null,
        val eta: Long? = null,
    ) {
        val id: Long get() = jobID
    }

    @Serializable
    data class OfflineRunner(
        val runner: String,
        val reason: String? = null,
    )

    @Serializable
    data class BusyRunner(
        val runner: String,
        val job: String? = null,
        val eta: Long? = null,
    )

    @Serializable
    data class Pool(
        val name: String,
        val labels: List<String>? = null,
        @SerialName("used_by") val usedBy: List<String>? = null,
        val repos: List<String>? = null,
        val runners: List<String>? = null,
        val registered: Long? = null,
        val online: Long? = null,
        @SerialName("online_slots") val onlineSlots: Long? = null,
        @SerialName("busy_slots") val busySlots: Long? = null,
        val busy: Long? = null,
        val free: Long? = null,
        val waiting: Long? = null,
        @SerialName("oldest_wait") val oldestWait: Long? = null,
        @SerialName("next_schedule") val nextSchedule: Long? = null,
        val requested: Boolean? = null,
        val unsatisfiable: Boolean? = null,
        @SerialName("on_demand_repos") val onDemandRepos: List<String>? = null,
        val stats: JsonElement? = null,
    ) {
        val id: String get() = name
    }

    @Serializable
    data class Drift(
        val severity: String? = null,
        val kind: String,
        val title: String,
        val runners: List<String>? = null,
        /** Host names (`names` drift) or host detail objects, depending on the kind. */
        val hosts: JsonElement? = null,
        val ledger: String? = null,
        @SerialName("next_schedule") val nextSchedule: Long? = null,
        val fix: String? = null,
    )

    @Serializable
    data class Agent(
        val host: String? = null,
        /** `host` or `guest`. */
        val role: String? = null,
        val age: Long? = null,
    )

    @Serializable
    data class Overflow(
        val state: String? = null,
        val live: Boolean? = null,
        val reason: String? = null,
        val age: Long? = null,
        val runners: JsonElement? = null,
        /** Per waiting job id. */
        val jobs: Map<String, OverflowJob>? = null,
    )

    @Serializable
    data class OverflowJob(
        val cloud: JsonElement? = null,
        val text: String? = null,
    )
}
