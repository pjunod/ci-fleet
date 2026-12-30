package tv.plurx.cifleet.core.model

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.JsonElement

/** An incident row (cifleet/operations_api.py), as listed by `/api/operations`, `/api/incidents` and `/api/incidents/{id}`. */
@Serializable
data class Incident(
    @SerialName("incident_id") val incidentID: String,
    val fingerprint: String? = null,
    val episode: Long? = null,
    @SerialName("previous_incident_id") val previousIncidentID: String? = null,
    val kind: String,
    val lifecycle: String? = null,
    val severity: String? = null,
    @SerialName("evidence_quality") val evidenceQuality: String? = null,
    @SerialName("detector_version") val detectorVersion: String? = null,
    @SerialName("confirmed_generation") val confirmedGeneration: Long? = null,
    @SerialName("first_seen_at") val firstSeenAt: Long? = null,
    @SerialName("last_confirmed_at") val lastConfirmedAt: Long? = null,
    @SerialName("last_evaluated_at") val lastEvaluatedAt: Long? = null,
    @SerialName("cleared_at") val clearedAt: Long? = null,
    @SerialName("clear_reason") val clearReason: String? = null,
    val version: Long? = null,
    @SerialName("evidence_hash") val evidenceHash: String? = null,
    val scope: JsonElement? = null,
    val resource: JsonElement? = null,
    val evidence: JsonElement? = null,
    val impact: JsonElement? = null,
) {
    val id: String get() = incidentID
}

/** An operator or coordination action (cifleet/operations_api.py), from `/api/actions/{id}` and incident detail. */
@Serializable
data class Action(
    @SerialName("action_id") val actionID: String,
    @SerialName("incident_id") val incidentID: String? = null,
    @SerialName("command_id") val commandID: String? = null,
    val actor: String? = null,
    val origin: String? = null,
    val action: String? = null,
    val transport: String? = null,
    val state: String,
    val version: Long? = null,
    val protection: String? = null,
    @SerialName("created_at") val createdAt: Long? = null,
    @SerialName("updated_at") val updatedAt: Long? = null,
    val target: JsonElement? = null,
    val evidence: JsonElement? = null,
    val verification: JsonElement? = null,
    val resolution: JsonElement? = null,
) {
    val id: String get() = actionID
}

/** One journal entry (cifleet/operations_api.py), from `/api/journal`. */
@Serializable
data class JournalEvent(
    val seq: Long,
    @SerialName("event_id") val eventID: String,
    @SerialName("incident_id") val incidentID: String? = null,
    @SerialName("action_id") val actionID: String? = null,
    @SerialName("command_id") val commandID: String? = null,
    val kind: String,
    @SerialName("observed_at") val observedAt: Long? = null,
    @SerialName("source_at") val sourceAt: Long? = null,
    @SerialName("source_kind") val sourceKind: String? = null,
    @SerialName("source_id") val sourceID: String? = null,
    val actor: String? = null,
    @SerialName("payload_version") val payloadVersion: Long? = null,
    val payload: JsonElement? = null,
) {
    val id: Long get() = seq
}

/** `GET /api/operations`: open incidents with source health and aggregates (cifleet/operations_api.py `operations`). */
@Serializable
data class OperationsView(
    @SerialName("schema_version") val schemaVersion: Long? = null,
    @SerialName("journal_watermark") val journalWatermark: Long? = null,
    @SerialName("journal_complete") val journalComplete: Boolean? = null,
    @SerialName("retention_days") val retentionDays: Long? = null,
    @SerialName("observation_id") val observationID: String? = null,
    @SerialName("committed_at") val committedAt: Long? = null,
    @SerialName("collector_generation") val collectorGeneration: Long? = null,
    @SerialName("observation_stale") val observationStale: Boolean? = null,
    val coverage: JsonElement? = null,
    val sources: Map<String, SourceStatus>? = null,
    @SerialName("sources_total") val sourcesTotal: Long? = null,
    @SerialName("sources_truncated") val sourcesTruncated: Boolean? = null,
    val incidents: List<Incident>,
    val total: Long? = null,
    val truncated: Boolean? = null,
    @SerialName("current_evidence_changes") val currentEvidenceChanges: Boolean? = null,
    val aggregates: Aggregates? = null,
    val counts: Counts? = null,
    val storage: JsonElement? = null,
) {
    @Serializable
    data class SourceStatus(
        @SerialName("communication_fresh") val communicationFresh: Boolean? = null,
        val coverage: JsonElement? = null,
        val ordering: String? = null,
        val quality: String? = null,
        @SerialName("received_at") val receivedAt: Long? = null,
        @SerialName("source_at") val sourceAt: Long? = null,
        @SerialName("source_version") val sourceVersion: String? = null,
        val status: String? = null,
        @SerialName("succeeded_at") val succeededAt: Long? = null,
        val ttl: Long? = null,
    )

    @Serializable
    data class Aggregates(
        val scope: String? = null,
        val incidents: List<IncidentCount>? = null,
        val actions: List<ActionCount>? = null,
        val impact: JsonElement? = null,
    )

    @Serializable
    data class IncidentCount(
        val kind: String,
        val severity: String? = null,
        val quality: String? = null,
        val count: Long,
    )

    @Serializable
    data class ActionCount(
        val state: String,
        val protection: String? = null,
        val count: Long,
    )

    @Serializable
    data class Counts(
        @SerialName("open_incidents") val openIncidents: Long? = null,
        @SerialName("retained_events") val retainedEvents: Long? = null,
        @SerialName("retained_actions") val retainedActions: Long? = null,
    )
}

/** `GET /api/incidents`: a page of incidents (cifleet/operations_api.py `incidents`). */
@Serializable
data class IncidentsPage(
    @SerialName("schema_version") val schemaVersion: Long? = null,
    @SerialName("journal_watermark") val journalWatermark: Long? = null,
    @SerialName("journal_complete") val journalComplete: Boolean? = null,
    val incidents: List<Incident>,
    val truncated: Boolean? = null,
    /** The cursor for the next page; absent or null on the last. */
    @SerialName("next_after") val nextAfter: JsonElement? = null,
    @SerialName("current_evidence_changes") val currentEvidenceChanges: Boolean? = null,
)

/** `GET /api/incidents/{id}`: one incident with its actions (cifleet/operations_api.py `incident`). */
@Serializable
data class IncidentDetail(
    @SerialName("schema_version") val schemaVersion: Long? = null,
    @SerialName("journal_watermark") val journalWatermark: Long? = null,
    @SerialName("journal_complete") val journalComplete: Boolean? = null,
    val incident: Incident,
    val actions: List<Action>? = null,
    @SerialName("actions_truncated") val actionsTruncated: Boolean? = null,
    /** The guarded recoveries registered for a runner the incident names; empty when none is. */
    val plans: List<Plan>? = null,
    @SerialName("journal_url") val journalURL: String? = null,
) {
    @Serializable
    data class Plan(
        @SerialName("resource_id") val resourceID: String,
        val operation: String? = null,
        val name: String? = null,
    ) {
        val id: String get() = resourceID
    }
}

/** `GET /api/actions/{id}`: one action (cifleet/operations_api.py `action`). */
@Serializable
data class ActionDetail(
    @SerialName("schema_version") val schemaVersion: Long? = null,
    @SerialName("journal_watermark") val journalWatermark: Long? = null,
    @SerialName("journal_complete") val journalComplete: Boolean? = null,
    val action: Action,
)

/** `GET /api/journal?action_id=...`: journal events (cifleet/operations_api.py `journal`). */
@Serializable
data class JournalPage(
    @SerialName("schema_version") val schemaVersion: Long? = null,
    @SerialName("journal_watermark") val journalWatermark: Long? = null,
    @SerialName("journal_complete") val journalComplete: Boolean? = null,
    val events: List<JournalEvent>,
    val truncated: Boolean? = null,
    /** The cursor for the next page; absent or null on the last. */
    @SerialName("next_cursor") val nextCursor: JsonElement? = null,
    @SerialName("frozen_max_seq") val frozenMaxSeq: Long? = null,
)
