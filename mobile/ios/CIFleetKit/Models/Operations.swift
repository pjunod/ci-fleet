import Foundation

/// An incident row (cifleet/operations_api.py), as listed by `/api/operations`, `/api/incidents` and `/api/incidents/{id}`.
public struct Incident: Codable, Equatable, Identifiable, Sendable {
    public var incidentID: String
    public var fingerprint: String?
    public var episode: Int?
    public var previousIncidentID: String?
    public var kind: String
    public var lifecycle: String?
    public var severity: String?
    public var evidenceQuality: String?
    public var detectorVersion: String?
    public var confirmedGeneration: Int?
    public var firstSeenAt: Int?
    public var lastConfirmedAt: Int?
    public var lastEvaluatedAt: Int?
    public var clearedAt: Int?
    public var clearReason: String?
    public var version: Int?
    public var evidenceHash: String?
    public var scope: JSONValue?
    public var resource: JSONValue?
    public var evidence: JSONValue?
    public var impact: JSONValue?

    public var id: String { incidentID }

    enum CodingKeys: String, CodingKey {
        case kind, lifecycle, severity, episode, fingerprint, version, scope, resource, evidence, impact
        case incidentID = "incident_id"
        case previousIncidentID = "previous_incident_id"
        case evidenceQuality = "evidence_quality"
        case detectorVersion = "detector_version"
        case confirmedGeneration = "confirmed_generation"
        case firstSeenAt = "first_seen_at"
        case lastConfirmedAt = "last_confirmed_at"
        case lastEvaluatedAt = "last_evaluated_at"
        case clearedAt = "cleared_at"
        case clearReason = "clear_reason"
        case evidenceHash = "evidence_hash"
    }
}

/// An operator or coordination action (cifleet/operations_api.py), from `/api/actions/{id}` and incident detail.
public struct Action: Codable, Equatable, Identifiable, Sendable {
    public var actionID: String
    public var incidentID: String?
    public var commandID: String?
    public var actor: String?
    public var origin: String?
    public var action: String?
    public var transport: String?
    public var state: String
    public var version: Int?
    public var protection: String?
    public var createdAt: Int?
    public var updatedAt: Int?
    public var target: JSONValue?
    public var evidence: JSONValue?
    public var verification: JSONValue?
    public var resolution: JSONValue?

    public var id: String { actionID }

    enum CodingKeys: String, CodingKey {
        case actor, origin, action, transport, state, version, protection, target, evidence, verification, resolution
        case actionID = "action_id"
        case incidentID = "incident_id"
        case commandID = "command_id"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
    }
}

/// One journal entry (cifleet/operations_api.py), from `/api/journal`.
public struct JournalEvent: Codable, Equatable, Identifiable, Sendable {
    public var seq: Int
    public var eventID: String
    public var incidentID: String?
    public var actionID: String?
    public var commandID: String?
    public var kind: String
    public var observedAt: Int?
    public var sourceAt: Int?
    public var sourceKind: String?
    public var sourceID: String?
    public var actor: String?
    public var payloadVersion: Int?
    public var payload: JSONValue?

    public var id: Int { seq }

    enum CodingKeys: String, CodingKey {
        case seq, kind, actor, payload
        case eventID = "event_id"
        case incidentID = "incident_id"
        case actionID = "action_id"
        case commandID = "command_id"
        case observedAt = "observed_at"
        case sourceAt = "source_at"
        case sourceKind = "source_kind"
        case sourceID = "source_id"
        case payloadVersion = "payload_version"
    }
}

/// `GET /api/operations`: open incidents with source health and aggregates (cifleet/operations_api.py `operations`).
public struct OperationsView: Codable, Equatable, Sendable {
    public var schemaVersion: Int?
    public var journalWatermark: Int?
    public var journalComplete: Bool?
    public var retentionDays: Int?
    public var observationID: String?
    public var committedAt: Int?
    public var collectorGeneration: Int?
    public var observationStale: Bool?
    public var coverage: JSONValue?
    public var sources: [String: SourceStatus]?
    public var sourcesTotal: Int?
    public var sourcesTruncated: Bool?
    public var incidents: [Incident]
    public var total: Int?
    public var truncated: Bool?
    public var currentEvidenceChanges: Bool?
    public var aggregates: Aggregates?
    public var counts: Counts?
    public var storage: JSONValue?

    enum CodingKeys: String, CodingKey {
        case coverage, sources, incidents, total, truncated, aggregates, counts, storage
        case schemaVersion = "schema_version"
        case journalWatermark = "journal_watermark"
        case journalComplete = "journal_complete"
        case retentionDays = "retention_days"
        case observationID = "observation_id"
        case committedAt = "committed_at"
        case collectorGeneration = "collector_generation"
        case observationStale = "observation_stale"
        case sourcesTotal = "sources_total"
        case sourcesTruncated = "sources_truncated"
        case currentEvidenceChanges = "current_evidence_changes"
    }

    public struct SourceStatus: Codable, Equatable, Sendable {
        public var communicationFresh: Bool?
        public var coverage: JSONValue?
        public var ordering: String?
        public var quality: String?
        public var receivedAt: Int?
        public var sourceAt: Int?
        public var sourceVersion: String?
        public var status: String?
        public var succeededAt: Int?
        public var ttl: Int?

        enum CodingKeys: String, CodingKey {
            case coverage, ordering, quality, status, ttl
            case communicationFresh = "communication_fresh"
            case receivedAt = "received_at"
            case sourceAt = "source_at"
            case sourceVersion = "source_version"
            case succeededAt = "succeeded_at"
        }
    }

    public struct Aggregates: Codable, Equatable, Sendable {
        public var scope: String?
        public var incidents: [IncidentCount]?
        public var actions: [ActionCount]?
        public var impact: JSONValue?
    }

    public struct IncidentCount: Codable, Equatable, Sendable {
        public var kind: String
        public var severity: String?
        public var quality: String?
        public var count: Int
    }

    public struct ActionCount: Codable, Equatable, Sendable {
        public var state: String
        public var protection: String?
        public var count: Int
    }

    public struct Counts: Codable, Equatable, Sendable {
        public var openIncidents: Int?
        public var retainedEvents: Int?
        public var retainedActions: Int?

        enum CodingKeys: String, CodingKey {
            case openIncidents = "open_incidents"
            case retainedEvents = "retained_events"
            case retainedActions = "retained_actions"
        }
    }
}

/// `GET /api/incidents`: a page of incidents (cifleet/operations_api.py `incidents`).
public struct IncidentsPage: Codable, Equatable, Sendable {
    public var schemaVersion: Int?
    public var journalWatermark: Int?
    public var journalComplete: Bool?
    public var incidents: [Incident]
    public var truncated: Bool?
    /// The cursor for the next page; absent or null on the last.
    public var nextAfter: JSONValue?
    public var currentEvidenceChanges: Bool?

    enum CodingKeys: String, CodingKey {
        case incidents, truncated
        case schemaVersion = "schema_version"
        case journalWatermark = "journal_watermark"
        case journalComplete = "journal_complete"
        case nextAfter = "next_after"
        case currentEvidenceChanges = "current_evidence_changes"
    }
}

/// `GET /api/incidents/{id}`: one incident with its actions (cifleet/operations_api.py `incident`).
public struct IncidentDetail: Codable, Equatable, Sendable {
    public var schemaVersion: Int?
    public var journalWatermark: Int?
    public var journalComplete: Bool?
    public var incident: Incident
    public var actions: [Action]?
    public var actionsTruncated: Bool?
    /// The guarded recoveries registered for a runner the incident names; empty when none is.
    public var plans: [Plan]?
    public var journalURL: String?

    enum CodingKeys: String, CodingKey {
        case incident, actions, plans
        case schemaVersion = "schema_version"
        case journalWatermark = "journal_watermark"
        case journalComplete = "journal_complete"
        case actionsTruncated = "actions_truncated"
        case journalURL = "journal_url"
    }
}

/// `GET /api/actions/{id}`: one action (cifleet/operations_api.py `action`).
extension IncidentDetail {
    public struct Plan: Codable, Equatable, Identifiable, Sendable {
        public var resourceID: String
        public var operation: String?
        public var name: String?

        public var id: String { resourceID }

        enum CodingKeys: String, CodingKey {
            case operation, name
            case resourceID = "resource_id"
        }
    }
}

public struct ActionDetail: Codable, Equatable, Sendable {
    public var schemaVersion: Int?
    public var journalWatermark: Int?
    public var journalComplete: Bool?
    public var action: Action

    enum CodingKeys: String, CodingKey {
        case action
        case schemaVersion = "schema_version"
        case journalWatermark = "journal_watermark"
        case journalComplete = "journal_complete"
    }
}

/// `GET /api/journal?action_id=...`: journal events (cifleet/operations_api.py `journal`).
public struct JournalPage: Codable, Equatable, Sendable {
    public var schemaVersion: Int?
    public var journalWatermark: Int?
    public var journalComplete: Bool?
    public var events: [JournalEvent]
    public var truncated: Bool?
    /// The cursor for the next page; absent or null on the last.
    public var nextCursor: JSONValue?
    public var frozenMaxSeq: Int?

    enum CodingKeys: String, CodingKey {
        case events, truncated
        case schemaVersion = "schema_version"
        case journalWatermark = "journal_watermark"
        case journalComplete = "journal_complete"
        case nextCursor = "next_cursor"
        case frozenMaxSeq = "frozen_max_seq"
    }
}
