package tv.plurx.cifleet.core.model

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.JsonElement

/** A session that holds, requests or decides something (cifleet/claims.py `valid_holder`). */
@Serializable
data class Holder(
    val login: String,
    val harness: String? = null,
    val session: String? = null,
    val effort: String? = null,
)

/** Who decided a request, with the role they acted as (cifleet/controller.py). */
@Serializable
data class Decider(
    val login: String? = null,
    val harness: String? = null,
    val session: String? = null,
    val effort: String? = null,
    /** `as` on the wire, for example `controller`. */
    @SerialName("as") val role: String? = null,
    val epoch: Long? = null,
)

/** A host claim or change intent (cifleet/claims.py `_row`; `active_claims` returns a shorter form). */
@Serializable
data class Claim(
    val id: String,
    /** `host` or `intent`. */
    val kind: String,
    val state: String? = null,
    val purpose: String? = null,
    val disruptive: Boolean? = null,
    @SerialName("outside_bytes") val outsideBytes: Long? = null,
    val approval: String? = null,
    @SerialName("action_id") val actionID: String? = null,
    @SerialName("created_at") val createdAt: Long? = null,
    @SerialName("renewed_at") val renewedAt: Long? = null,
    @SerialName("expires_at") val expiresAt: Long? = null,
    @SerialName("ended_at") val endedAt: Long? = null,
    @SerialName("ended_by") val endedBy: String? = null,
    @SerialName("end_reason") val endReason: String? = null,
    val version: Long? = null,
    val resources: List<String>? = null,
    val need: Need? = null,
    val holder: Holder? = null,
    /** `{until, by, reason}` once the controller shortened it. */
    val capped: JsonElement? = null,
) {
    @Serializable
    data class Need(
        @SerialName("memory_mib") val memoryMiB: Long? = null,
        val cpus: Long? = null,
    )
}

/** The controller lease (cifleet/controller.py `_role_view`); only `state` and `epoch` exist when vacant. */
@Serializable
data class ControllerRole(
    /** `held` or `vacant`. */
    val state: String,
    val holder: Holder? = null,
    @SerialName("taken_at") val takenAt: Long? = null,
    @SerialName("heartbeat_at") val heartbeatAt: Long? = null,
    @SerialName("heartbeat_due_at") val heartbeatDueAt: Long? = null,
    @SerialName("lapses_at") val lapsesAt: Long? = null,
    @SerialName("held_for") val heldFor: Long? = null,
    val timeout: Long? = null,
    val epoch: Long? = null,
)

/** The controller inbox counters (cifleet/controller.py). */
@Serializable
data class ControllerInboxCounts(
    val pending: Long? = null,
    val queued: Long? = null,
    @SerialName("latest_seq") val latestSeq: Long? = null,
)

/** A request to the controller: a question or an intent awaiting a decision (cifleet/controller.py `_public`). */
@Serializable
data class FleetRequest(
    val id: String,
    val seq: Long? = null,
    /** `intent`, `question`, ... */
    val kind: String,
    /** `pending`, `queued`, `approved`, ... */
    val state: String,
    val requester: Holder? = null,
    val resources: List<String>? = null,
    val summary: String? = null,
    val detail: JsonElement? = null,
    val conflicts: List<Conflict>? = null,
    val outcome: JsonElement? = null,
    val reason: String? = null,
    @SerialName("decided_by") val decidedBy: Decider? = null,
    @SerialName("action_id") val actionID: String? = null,
    @SerialName("created_at") val createdAt: Long? = null,
    @SerialName("expires_at") val expiresAt: Long? = null,
    @SerialName("decided_at") val decidedAt: Long? = null,
) {
    /** A live hold the request would collide with (cifleet/controller.py). */
    @Serializable
    data class Conflict(
        val id: String,
        val kind: String? = null,
        val resources: List<String>? = null,
        val holder: Holder? = null,
        @SerialName("expires_at") val expiresAt: Long? = null,
        val text: String? = null,
    )
}

/** `GET /api/claims` and `GET /api/intents`: live and recently ended holds (cifleet/claims_api.py). */
@Serializable
data class ClaimsView(
    @SerialName("schema_version") val schemaVersion: Long? = null,
    val now: Long? = null,
    val active: List<Claim>,
    val ended: List<Claim>? = null,
)

/** `GET /api/brief`: what a session reads before touching a host (cifleet/claims_api.py). */
@Serializable
data class Brief(
    @SerialName("schema_version") val schemaVersion: Long? = null,
    val now: Long? = null,
    @SerialName("snapshot_age") val snapshotAge: Long? = null,
    val hosts: List<Host>,
    val claims: List<Claim>? = null,
    val intents: List<Claim>? = null,
    val controller: Controller? = null,
    val waiting: List<Waiting>? = null,
    @SerialName("waiting_total") val waitingTotal: Long? = null,
    val firecracker: JsonElement? = null,
    val overflow: JsonElement? = null,
) {
    @Serializable
    data class Host(
        val host: String,
        val alias: String? = null,
        @SerialName("waiting_jobs") val waitingJobs: List<WaitingJob>? = null,
        @SerialName("mem_total") val memTotal: Long? = null,
        val cpus: Long? = null,
        @SerialName("left_memory") val leftMemory: Long? = null,
        @SerialName("left_cpus") val leftCPUs: Long? = null,
        val blocked: JsonElement? = null,
        @SerialName("busy_runners") val busyRunners: List<String>? = null,
        @SerialName("paused_runners") val pausedRunners: List<String>? = null,
        /** Claim ids held on this host. */
        val claims: List<String>? = null,
        @SerialName("over_claim") val overClaim: Boolean? = null,
        /**
         * Memory the host's agent measures in use, by owner, and what claims hold there. Null for a
         * host whose agent reports no memory: it takes no claim and `blocked` says why.
         */
        @SerialName("mem_used") val memUsed: Map<String, Long>? = null,
        @SerialName("mem_claimed") val memClaimed: Long? = null,
    ) {
        val id: String get() = host

        /** Memory spoken for: measured use plus claims. */
        val memCommitted: Long?
            get() {
                val used = memUsed ?: return null
                val claimed = memClaimed ?: return null
                return used.values.fold(claimed) { total, value -> total + value }
            }
    }

    @Serializable
    data class WaitingJob(
        @SerialName("job_id") val jobID: Long,
        val name: String,
        val repo: String? = null,
        val pool: String? = null,
        val waited: Long? = null,
    ) {
        val id: Long get() = jobID
    }

    @Serializable
    data class Controller(
        val role: ControllerRole? = null,
        val inbox: ControllerInboxCounts? = null,
        val limits: CoordinationLimits? = null,
    )

    @Serializable
    data class Waiting(
        val job: String,
        val repo: String? = null,
        @SerialName("class") val kind: String? = null,
        val reason: String? = null,
        val waited: Long? = null,
        @SerialName("runs_on") val runsOn: List<String>? = null,
    )
}

/** `GET /api/controller`: the controller role and inbox counters (cifleet/controller.py). */
@Serializable
data class ControllerView(
    @SerialName("schema_version") val schemaVersion: Long? = null,
    val now: Long? = null,
    val role: ControllerRole,
    val inbox: ControllerInboxCounts? = null,
    val limits: CoordinationLimits? = null,
)

/** How many holds the ledger and open requests the inbox take. */
@Serializable
data class CoordinationLimits(
    val holds: Long? = null,
    val requests: Long? = null,
)

/** `GET /api/controller/inbox`: requests awaiting the controller, and recently decided ones. */
@Serializable
data class ControllerInbox(
    @SerialName("schema_version") val schemaVersion: Long? = null,
    val now: Long? = null,
    val role: ControllerRole? = null,
    val inbox: ControllerInboxCounts? = null,
    /** `pending` and `queued` requests, oldest first. */
    val open: List<FleetRequest>,
    val ended: List<FleetRequest>? = null,
)

/** `GET /api/requests/{id}`: one request (cifleet/controller.py). */
@Serializable
data class RequestDetail(
    @SerialName("schema_version") val schemaVersion: Long? = null,
    val now: Long? = null,
    val request: FleetRequest,
)

/** `GET /api/access`: brokered SSH access, fleet-wide and per host (cifleet/access_api.py). */
@Serializable
data class AccessView(
    val fleet: Mode? = null,
    val hosts: List<Host>? = null,
) {
    @Serializable
    data class Mode(
        /** `off`, `detect` or `enforce`. */
        val mode: String? = null,
        @SerialName("set_by") val setBy: String? = null,
        val reason: String? = null,
    )

    @Serializable
    data class Host(
        val host: String,
        val mode: HostMode? = null,
        val grants: Long? = null,
        val agent: String? = null,
        val problems: List<String>? = null,
    ) {
        val id: String get() = host
    }

    @Serializable
    data class HostMode(
        val wanted: String? = null,
        val override: String? = null,
    )
}

/** `GET /api/activity`: what runs on the hosts outside CI, and whether each host is observed at all. */
@Serializable
data class ActivityView(
    val ledger: String? = null,
    /** False when some host is not observed: no unclaimed activity listed is then not proof of none. */
    val complete: Boolean? = null,
    val hosts: List<Host>? = null,
    val unattributed: List<Item>? = null,
    val generated: Long? = null,
) {
    @Serializable
    data class Host(
        val host: String,
        val coverage: String? = null,
        val reason: String? = null,
    ) {
        val id: String get() = host
    }

    @Serializable
    data class Item(
        val host: String? = null,
        val kind: String? = null,
        val user: String? = null,
        val name: String? = null,
        val command: String? = null,
        @SerialName("unattributed_since") val unattributedSince: Long? = null,
    )
}

/** `GET /api/recovery/plan?resource_id=`: the guarded recovery for one resource as it stands now. */
@Serializable
data class RecoveryPlan(
    val operation: String? = null,
    val effect: String? = null,
    val mode: String? = null,
    val eligible: Boolean? = null,
    @SerialName("valid_until") val validUntil: Long? = null,
    val refusals: List<JsonElement>? = null,
    /** What a start must quote back, so the collector acts only on the plan that was read. */
    @SerialName("plan_hash") val planHash: String? = null,
    val precondition: JsonElement? = null,
    val resource: JsonElement? = null,
)
