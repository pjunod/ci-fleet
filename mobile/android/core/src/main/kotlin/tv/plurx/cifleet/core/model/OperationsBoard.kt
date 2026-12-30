package tv.plurx.cifleet.core.model

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import tv.plurx.cifleet.core.text.Format
import tv.plurx.cifleet.core.text.Span

/** `GET /api/actions`: the recorded actions, newest first (cifleet/operations_api.py). */
@Serializable
data class ActionsPage(
    @SerialName("schema_version") val schemaVersion: Long? = null,
    @SerialName("journal_complete") val journalComplete: Boolean? = null,
    val actions: List<Action>,
    val truncated: Boolean? = null,
)

/** `GET /api/recovery/resources`: the guarded recoveries registered on the collector. */
@Serializable
data class RecoveryResources(
    val resources: List<Resource>,
    @SerialName("verification_error") val verificationError: String? = null,
    @SerialName("recovery_error") val recoveryError: String? = null,
) {
    @Serializable
    data class Resource(
        @SerialName("resource_id") val resourceID: String,
        val name: String? = null,
        val operation: String? = null,
        val qualification: String? = null,
    )
}

/**
 * The tablet's Operations list (png/AndroidTabletOps.png): the incidents that need a person, the
 * ones only worth a look, and the controls lately sent.
 *
 * The first group is the attention view's (one row per pool, across repositories, with the jobs it
 * holds); every other open incident is "also worth a look". Nothing is judged here that the
 * collector has not judged: a row's mark and tone are the attention item's, or the incident's severity.
 */
class OperationsBoard(operations: OperationsView, attention: Attention?, private val snapshot: Snapshot?, byJobs: Boolean = true) {
    class Row(
        /** The incident it opens. */
        val incidentID: String,
        val glyph: String,
        val tone: String,
        /** "Offline pool" */
        val name: String,
        /** "ci-nonvoter-store": a pool, an agent or a host, set in the monospaced face. */
        val subject: String,
        /** Jobs it holds now. */
        val jobs: Long,
        val since: Long?,
        private val line: (Long?) -> String,
    ) {
        /** "3 jobs · 14 min · worker3", against the collector's clock. */
        fun detail(now: Long?): String = line(now)
    }

    val needsPerson: List<Row>
    val worthALook: List<Row>

    /** Why an empty list is not a clean bill: what the collector could not see. Null when it saw everything. */
    val caveat: String?

    init {
        val incidents = operations.incidents.associateBy { it.incidentID }
        val items = (attention?.items ?: emptyList()).filter { it.target?.route == "incident" }
        val held = items.flatMap { it.incidentIDs ?: listOf(it.id) }.toSet()
        val first = items.mapNotNull { item ->
            val incident = incidents[item.target?.id ?: item.id] ?: return@mapNotNull null
            row(incident, item)
        }
        val rest = operations.incidents.filter { it.incidentID !in held }.map { row(it, null) }
        fun ordered(rows: List<Row>) = if (byJobs) rows.sortedByDescending { it.jobs } else rows.sortedBy { it.since ?: Long.MAX_VALUE }
        needsPerson = ordered(first)
        worthALook = ordered(rest)

        val silent = attention?.sources?.silent ?: emptyList()
        val incomplete = operations.coverage["complete"].bool == false || operations.observationStale == true
        caveat = if (silent.isEmpty() && !incomplete) {
            null
        } else {
            "An empty, stale or incomplete page is not a healthy-fleet verdict." +
                if (silent.isEmpty()) "" else " ${silent.joinToString(", ")} ${if (silent.size == 1) "is" else "are"} not reporting, so " +
                    "${if (silent.size == 1) "its" else "their"} rows may be missing."
        }
    }

    private fun row(incident: Incident, item: Attention.Item?): Row {
        val labels = incident.resource["labels"].array?.mapNotNull { it.string }
        val subject = labels?.let { Format.pool(it) }?.takeIf { it.isNotEmpty() }
            ?: incident.resource["agent"].string ?: incident.resource["host"].string ?: ""
        val jobs = item?.jobIDs?.size?.toLong() ?: incident.impact["ready_jobs"].long ?: 0L
        val since = item?.since ?: incident.firstSeenAt
        fun age(now: Long?, from: Long?, precise: Boolean = false) = if (now == null || from == null) "–" else Span.text(now - from, precise)
        fun counted(count: Long) = "$count ${if (count == 1L) "job" else "jobs"}"
        val line: (Long?) -> String = when (incident.kind) {
            "pool_offline" -> { now ->
                // The hosts its runners are on: where to look.
                val names = snapshot?.pools?.firstOrNull { it.name == item?.pool }?.runners ?: emptyList()
                val hosts = (snapshot?.runners ?: emptyList()).filter { it.name in names }.mapNotNull { it.alias }.distinct()
                (listOf(counted(jobs), age(now, since)) + hosts).joinToString(" · ")
            }
            "agent_silent" -> { now -> "server receive age ${age(now, incident.evidence["last_received_at"].long, precise = true)}" }
            "capacity_single_host" -> { _ ->
                val hosts = incident.evidence["physical_hosts"].array?.mapNotNull { it.string } ?: emptyList()
                listOf(if (hosts.size == 1) "only ${hosts[0]} is eligible" else "one physical host is eligible", "${counted(jobs)} now").joinToString(" · ")
            }
            "unclaimed_activity" -> { now ->
                "${incident.resource["kind"].string ?: "activity"} matching no CI job and no claim · " +
                    age(now, incident.evidence["unattributed_since"].long ?: since)
            }
            else -> { now -> listOfNotNull(incident.severity, age(now, since)).joinToString(" · ") }
        }
        val blocking = incident.severity == "blocking"
        return Row(
            incident.incidentID, item?.glyph ?: if (blocking) "diamond" else "triangle", item?.tone ?: "orange",
            kindName(incident.kind), subject, jobs, since, line,
        )
    }

    companion object {
        /** "Offline pool": an incident's kind as the renderings word it. */
        fun kindName(kind: String): String = mapOf(
            "pool_offline" to "Offline pool", "agent_silent" to "Agent silence", "capacity_single_host" to "Single physical host",
            "unclaimed_activity" to "Unclaimed activity", "pool_saturated" to "Saturated pool",
        )[kind] ?: kind.replace("_", " ").replaceFirstChar(Char::uppercase)

        /** What opened an incident of this kind, in a few words. */
        fun opening(kind: String): String = mapOf(
            "pool_offline" to "pool online count reached 0", "agent_silent" to "the agent stopped reporting",
            "capacity_single_host" to "the lane was left with one physical host",
            "unclaimed_activity" to "activity matched no CI job and no claim",
        )[kind] ?: kind.replace("_", " ")

        /**
         * The controls sent in the last `window` seconds, newest first. Coordination's own records
         * (claims, requests, the controller role) are listed under Coordination, not here.
         */
        fun recent(actions: List<Action>, now: Long?, window: Long = 86_400): List<Action> =
            actions.filter { it.transport != "coordination" && (now == null || (it.createdAt ?: 0) >= now - window) }
    }
}
