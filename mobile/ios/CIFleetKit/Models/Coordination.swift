import Foundation

/// A session that holds, requests or decides something (cifleet/claims.py `valid_holder`).
public struct Holder: Codable, Equatable, Sendable {
    public var login: String
    public var harness: String?
    public var session: String?
    public var effort: String?
}

/// Who decided a request, with the role they acted as (cifleet/controller.py).
public struct Decider: Codable, Equatable, Sendable {
    public var login: String?
    public var harness: String?
    public var session: String?
    public var effort: String?
    /// `as` on the wire, for example `controller`.
    public var role: String?
    public var epoch: Int?

    enum CodingKeys: String, CodingKey {
        case login, harness, session, effort, epoch
        case role = "as"
    }
}

/// A host claim or change intent (cifleet/claims.py `_row`; `active_claims` returns a shorter form).
public struct Claim: Codable, Equatable, Identifiable, Sendable {
    public var id: String
    /// `host` or `intent`.
    public var kind: String
    public var state: String?
    public var purpose: String?
    public var disruptive: Bool?
    public var outsideBytes: Int?
    public var approval: String?
    public var actionID: String?
    public var createdAt: Int?
    public var renewedAt: Int?
    public var expiresAt: Int?
    public var endedAt: Int?
    public var endedBy: String?
    public var endReason: String?
    public var version: Int?
    public var resources: [String]?
    public var need: Need?
    public var holder: Holder?
    /// `{until, by, reason}` once the controller shortened it.
    public var capped: JSONValue?

    enum CodingKeys: String, CodingKey {
        case id, kind, state, purpose, disruptive, approval, version, resources, need, holder, capped
        case outsideBytes = "outside_bytes"
        case actionID = "action_id"
        case createdAt = "created_at"
        case renewedAt = "renewed_at"
        case expiresAt = "expires_at"
        case endedAt = "ended_at"
        case endedBy = "ended_by"
        case endReason = "end_reason"
    }

    public struct Need: Codable, Equatable, Sendable {
        public var memoryMiB: Int?
        public var cpus: Int?

        enum CodingKeys: String, CodingKey {
            case cpus
            case memoryMiB = "memory_mib"
        }
    }
}

/// The controller lease (cifleet/controller.py `_role_view`); only `state` and `epoch` exist when vacant.
public struct ControllerRole: Codable, Equatable, Sendable {
    /// `held` or `vacant`.
    public var state: String
    public var holder: Holder?
    public var takenAt: Int?
    public var heartbeatAt: Int?
    public var heartbeatDueAt: Int?
    public var lapsesAt: Int?
    public var heldFor: Int?
    public var timeout: Int?
    public var epoch: Int?

    enum CodingKeys: String, CodingKey {
        case state, holder, timeout, epoch
        case takenAt = "taken_at"
        case heartbeatAt = "heartbeat_at"
        case heartbeatDueAt = "heartbeat_due_at"
        case lapsesAt = "lapses_at"
        case heldFor = "held_for"
    }
}

/// The controller inbox counters (cifleet/controller.py).
public struct ControllerInboxCounts: Codable, Equatable, Sendable {
    public var pending: Int?
    public var queued: Int?
    public var latestSeq: Int?

    enum CodingKeys: String, CodingKey {
        case pending, queued
        case latestSeq = "latest_seq"
    }
}

/// A request to the controller: a question or an intent awaiting a decision (cifleet/controller.py `_public`).
public struct FleetRequest: Codable, Equatable, Identifiable, Sendable {
    public var id: String
    public var seq: Int?
    /// `intent`, `question`, ...
    public var kind: String
    /// `pending`, `queued`, `approved`, ...
    public var state: String
    public var requester: Holder?
    public var resources: [String]?
    public var summary: String?
    public var detail: JSONValue?
    public var conflicts: [Conflict]?
    public var outcome: JSONValue?
    public var reason: String?
    public var decidedBy: Decider?
    public var actionID: String?
    public var createdAt: Int?
    public var expiresAt: Int?
    public var decidedAt: Int?

    enum CodingKeys: String, CodingKey {
        case id, seq, kind, state, requester, resources, summary, detail, conflicts, outcome, reason
        case decidedBy = "decided_by"
        case actionID = "action_id"
        case createdAt = "created_at"
        case expiresAt = "expires_at"
        case decidedAt = "decided_at"
    }

    /// A live hold the request would collide with (cifleet/controller.py).
    public struct Conflict: Codable, Equatable, Identifiable, Sendable {
        public var id: String
        public var kind: String?
        public var resources: [String]?
        public var holder: Holder?
        public var expiresAt: Int?
        public var text: String?

        enum CodingKeys: String, CodingKey {
            case id, kind, resources, holder, text
            case expiresAt = "expires_at"
        }
    }
}

/// `GET /api/claims` and `GET /api/intents`: live and recently ended holds (cifleet/claims_api.py).
public struct ClaimsView: Codable, Equatable, Sendable {
    public var schemaVersion: Int?
    public var now: Int?
    public var active: [Claim]
    public var ended: [Claim]?

    enum CodingKeys: String, CodingKey {
        case now, active, ended
        case schemaVersion = "schema_version"
    }
}

/// `GET /api/brief`: what a session reads before touching a host (cifleet/claims_api.py).
public struct Brief: Codable, Equatable, Sendable {
    public var schemaVersion: Int?
    public var now: Int?
    public var snapshotAge: Int?
    public var hosts: [Host]
    public var claims: [Claim]?
    public var intents: [Claim]?
    public var controller: Controller?
    public var waiting: [Waiting]?
    public var waitingTotal: Int?
    public var firecracker: JSONValue?
    public var overflow: JSONValue?

    enum CodingKeys: String, CodingKey {
        case now, hosts, claims, intents, controller, waiting, firecracker, overflow
        case schemaVersion = "schema_version"
        case snapshotAge = "snapshot_age"
        case waitingTotal = "waiting_total"
    }

    public struct Host: Codable, Equatable, Identifiable, Sendable {
        public var host: String
        public var alias: String?
        public var waitingJobs: [WaitingJob]?
        public var memTotal: Int?
        public var cpus: Int?
        public var leftMemory: Int?
        public var leftCPUs: Int?
        public var blocked: JSONValue?
        public var busyRunners: [String]?
        public var pausedRunners: [String]?
        /// Claim ids held on this host.
        public var claims: [String]?
        public var overClaim: Bool?
        /// Memory the host's agent measures in use, by owner, and what claims hold there. Nil for a
        /// host whose agent reports no memory: it takes no claim and `blocked` says why.
        public var memUsed: [String: Int]?
        public var memClaimed: Int?

        public var id: String { host }

        /// Memory spoken for: measured use plus claims.
        public var memCommitted: Int? {
            guard let memUsed, let memClaimed else { return nil }
            return memUsed.values.reduce(memClaimed, +)
        }

        enum CodingKeys: String, CodingKey {
            case host, alias, cpus, blocked, claims
            case memUsed = "mem_used"
            case memClaimed = "mem_claimed"
            case waitingJobs = "waiting_jobs"
            case memTotal = "mem_total"
            case leftMemory = "left_memory"
            case leftCPUs = "left_cpus"
            case busyRunners = "busy_runners"
            case pausedRunners = "paused_runners"
            case overClaim = "over_claim"
        }
    }

    public struct WaitingJob: Codable, Equatable, Identifiable, Sendable {
        public var jobID: Int
        public var name: String
        public var repo: String?
        public var pool: String?
        public var waited: Int?

        public var id: Int { jobID }

        enum CodingKeys: String, CodingKey {
            case name, repo, pool, waited
            case jobID = "job_id"
        }
    }

    public struct Controller: Codable, Equatable, Sendable {
        public var role: ControllerRole?
        public var inbox: ControllerInboxCounts?
        public var limits: CoordinationLimits?
    }

    public struct Waiting: Codable, Equatable, Sendable {
        public var job: String
        public var repo: String?
        public var kind: String?
        public var reason: String?
        public var waited: Int?
        public var runsOn: [String]?

        enum CodingKeys: String, CodingKey {
            case job, repo, reason, waited
            case kind = "class"
            case runsOn = "runs_on"
        }
    }
}

/// `GET /api/controller`: the controller role and inbox counters (cifleet/controller.py).
public struct ControllerView: Codable, Equatable, Sendable {
    public var schemaVersion: Int?
    public var now: Int?
    public var role: ControllerRole
    public var inbox: ControllerInboxCounts?
    public var limits: CoordinationLimits?

    enum CodingKeys: String, CodingKey {
        case now, role, inbox, limits
        case schemaVersion = "schema_version"
    }
}

/// How many holds the ledger and open requests the inbox take.
public struct CoordinationLimits: Codable, Equatable, Sendable {
    public var holds: Int?
    public var requests: Int?
}

/// `GET /api/controller/inbox`: requests awaiting the controller, and recently decided ones.
public struct ControllerInbox: Codable, Equatable, Sendable {
    public var schemaVersion: Int?
    public var now: Int?
    public var role: ControllerRole?
    public var inbox: ControllerInboxCounts?
    /// `pending` and `queued` requests, oldest first.
    public var open: [FleetRequest]
    public var ended: [FleetRequest]?

    enum CodingKeys: String, CodingKey {
        case now, role, inbox, open, ended
        case schemaVersion = "schema_version"
    }
}

/// `GET /api/requests/{id}`: one request (cifleet/controller.py).
public struct RequestDetail: Codable, Equatable, Sendable {
    public var schemaVersion: Int?
    public var now: Int?
    public var request: FleetRequest

    enum CodingKeys: String, CodingKey {
        case now, request
        case schemaVersion = "schema_version"
    }
}

/// `GET /api/access`: brokered SSH access, fleet-wide and per host (cifleet/access_api.py).
public struct AccessView: Codable, Equatable, Sendable {
    public var fleet: Mode?
    public var hosts: [Host]?

    public struct Mode: Codable, Equatable, Sendable {
        /// `off`, `detect` or `enforce`.
        public var mode: String?
        public var setBy: String?
        public var reason: String?

        enum CodingKeys: String, CodingKey {
            case mode, reason
            case setBy = "set_by"
        }
    }

    public struct Host: Codable, Equatable, Identifiable, Sendable {
        public var host: String
        public var mode: HostMode?
        public var grants: Int?
        public var agent: String?
        public var problems: [String]?

        public var id: String { host }
    }

    public struct HostMode: Codable, Equatable, Sendable {
        public var wanted: String?
        public var override: String?
    }
}

/// `GET /api/activity`: what runs on the hosts outside CI, and whether each host is observed at all.
public struct ActivityView: Codable, Equatable, Sendable {
    public var ledger: String?
    /// False when some host is not observed: no unclaimed activity listed is then not proof of none.
    public var complete: Bool?
    public var hosts: [Host]?
    public var unattributed: [Item]?
    public var generated: Int?

    public struct Host: Codable, Equatable, Identifiable, Sendable {
        public var host: String
        public var coverage: String?
        public var reason: String?

        public var id: String { host }
    }

    public struct Item: Codable, Equatable, Sendable {
        public var host: String?
        public var kind: String?
        public var user: String?
        public var name: String?
        public var command: String?
        public var unattributedSince: Int?

        enum CodingKeys: String, CodingKey {
            case host, kind, user, name, command
            case unattributedSince = "unattributed_since"
        }
    }
}

/// `GET /api/recovery/plan?resource_id=`: the guarded recovery for one resource as it stands now.
public struct RecoveryPlan: Codable, Equatable, Sendable {
    public var operation: String?
    public var effect: String?
    public var mode: String?
    public var eligible: Bool?
    public var validUntil: Int?
    public var refusals: [JSONValue]?
    /// What a start must quote back, so the collector acts only on the plan that was read.
    public var planHash: String?
    public var precondition: JSONValue?
    public var resource: JSONValue?

    enum CodingKeys: String, CodingKey {
        case operation, effect, mode, eligible, refusals, precondition, resource
        case validUntil = "valid_until"
        case planHash = "plan_hash"
    }
}

extension Fleet {
    public var access: Feed<AccessView> { feed("/api/access", name: "access") }
    public var activity: Feed<ActivityView> { feed("/api/activity", name: "activity") }

    public func recoveryPlan(_ resourceID: String) -> Feed<RecoveryPlan> {
        feed("/api/recovery/plan", query: [URLQueryItem(name: "resource_id", value: resourceID)],
             name: "the recovery plan")
    }
}
