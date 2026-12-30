import Foundation

/// `GET /api/attention`: what needs a person now (cifleet/attention.py).
///
/// Only `items`, `in_flight` and `waiting` shapes the screens cannot draw without are required.
/// Every other field is optional and unknown keys are ignored, so a collector that adds a field
/// never breaks a shipped app; one that removes or retypes a required field fails the contract tests.
public struct Attention: Codable, Equatable, Sendable {
    public var schema: Int?
    /// When the collector built the snapshot this was reduced from. Absent from the validator:
    /// read it from `Reading.generated`, which also covers a 304.
    public var generated: Int?
    /// The forge answered the collector's last poll and the snapshot is recent.
    public var fresh: Bool?
    /// Sources the collector could not read; their counts are `nil`, never zero.
    public var unavailable: [String]?
    public var sources: Sources?
    public var counts: Counts?
    public var items: [Item]
    public var inFlight: [InFlight]
    /// `actor` when the read named an operator, `all` otherwise.
    public var inFlightScope: String?
    public var waiting: Waiting
    /// One row per host, worst first. Absent from a collector that predates it.
    public var hosts: [HostState]?
    /// When Operations last committed the evidence its incidents rest on.
    public var committedAt: Int?
    /// Whether notifications reach the registered devices. Absent from a collector without push.
    public var push: PushHealth?

    enum CodingKeys: String, CodingKey {
        case schema, generated, fresh, unavailable, sources, counts, items, waiting, hosts, push
        case committedAt = "committed_at"
        case inFlight = "in_flight"
        case inFlightScope = "in_flight_scope"
    }

    public struct Sources: Codable, Equatable, Sendable {
        public var expected: Int?
        public var reporting: Int?
        public var silent: [String]?
    }

    public struct Counts: Codable, Equatable, Sendable {
        public var attention: Int?
        public var incidents: Int?
        public var incidentsOther: Int?
        public var jobsWaiting: Int?
        public var requests: Int?

        enum CodingKeys: String, CodingKey {
            case attention, incidents, requests
            case incidentsOther = "incidents_other"
            case jobsWaiting = "jobs_waiting"
        }
    }

    public struct Target: Codable, Equatable, Sendable {
        public var route: String
        public var id: String
    }

    public struct Item: Codable, Equatable, Identifiable, Sendable {
        public var id: String
        public var kind: String
        public var severity: String?
        public var glyph: String?
        public var tone: String?
        public var title: String
        public var detail: String?
        public var since: Int?
        public var quality: String?
        public var notify: Bool?
        public var interruption: String?
        public var target: Target?
        public var incidentIDs: [String]?
        /// The pool a selector item is about, and the waiting jobs it holds.
        public var pool: String?
        public var jobIDs: [Int]?
        /// The one control its owner offers that would clear it.
        public var control: Control?
        /// The item as a statement of what is wrong, for the screen about it alone.
        public var headline: String?

        enum CodingKeys: String, CodingKey {
            case id, kind, severity, glyph, tone, title, detail, since, quality, notify, interruption, target
            case pool, control, headline
            case incidentIDs = "incident_ids"
            case jobIDs = "job_ids"
        }
    }

    public struct Control: Codable, Equatable, Sendable {
        public var action: String
        public var target: String
        public var runner: String?
        public var title: String?
    }

    /// A host's state word, mark and rank, and the facts behind the word (`detail`, joined with a
    /// middle dot). `claims` and `waitingChanges` are nil when the ledger or inbox was not read.
    public struct HostState: Codable, Equatable, Identifiable, Sendable {
        public var name: String
        public var alias: String?
        public var cloud: Bool?
        public var state: String
        public var label: String
        public var glyph: String?
        public var tone: String?
        public var rank: Int?
        public var observed: Bool?
        public var claims: Int?
        public var waitingChanges: Int?
        public var runners: Int?
        public var busyRunners: Int?
        public var detail: [String]?

        public var id: String { name }

        enum CodingKeys: String, CodingKey {
            case name, alias, cloud, state, label, glyph, tone, rank, observed, claims, runners, detail
            case waitingChanges = "waiting_changes"
            case busyRunners = "busy_runners"
        }
    }

    public struct InFlight: Codable, Equatable, Identifiable, Sendable {
        public var actionID: String
        public var shortID: String?
        public var action: String?
        public var target: String?
        public var host: String?
        public var actor: String?
        public var title: String
        public var state: String?
        public var stateText: String?
        public var detail: String?
        public var glyph: String?
        public var tone: String?
        public var requestedAt: Int?
        /// What the lock screen shows of it: the Live Activity's state, as the notifier also sends it.
        public var activity: ActionActivityAttributes.ContentState?

        public var id: String { actionID }

        enum CodingKeys: String, CodingKey {
            case action, target, host, actor, title, state, detail, glyph, tone, activity
            case actionID = "action_id"
            case shortID = "short_id"
            case stateText = "state_text"
            case requestedAt = "requested_at"
        }
    }

    public struct Waiting: Codable, Equatable, Sendable {
        public var total: Int
        public var needsPerson: Int?
        public var byClass: [ClassCount]
        public var jobs: [Job]
        public var truncated: Bool?

        enum CodingKeys: String, CodingKey {
            case total, jobs, truncated
            case needsPerson = "needs_person"
            case byClass = "by_class"
        }
    }

    public struct ClassCount: Codable, Equatable, Identifiable, Sendable {
        public var kind: String
        public var label: String
        public var count: Int
        public var tone: String?

        public var id: String { kind }

        enum CodingKeys: String, CodingKey {
            case label, count, tone
            case kind = "class"
        }
    }

    public struct Job: Codable, Equatable, Identifiable, Sendable {
        public var jobID: Int
        public var runID: Int?
        public var name: String
        public var repo: String?
        public var pr: String?
        public var pool: String?
        public var kind: String
        public var label: String?
        public var tone: String?
        public var glyph: String?
        public var needsPerson: Bool?
        /// The instant it became ready; the wait is the collector's clock minus this.
        public var since: Int?
        public var why: String?
        /// What the verdict means, and what to do about it.
        public var headline: String?
        public var advice: String?

        public var id: Int { jobID }

        enum CodingKeys: String, CodingKey {
            case name, repo, pr, pool, label, tone, glyph, since, why, headline, advice
            case jobID = "job_id"
            case runID = "run_id"
            case kind = "class"
            case needsPerson = "needs_person"
        }
    }
}
