import Foundation

// `GET /api/releases` (cifleet/releases.py `view()` and `_app()`): each app's test builds. Every field
// a screen does not strictly need is optional, and keys the collector adds later are ignored.

public struct ReleasesView: Codable, Equatable, Sendable {
    public var generated: Int
    public var configured: Bool?
    public var signing: Signing
    public var testers: Testers?
    public var apps: [ReleaseApp]

    public struct Signing: Codable, Equatable, Sendable {
        /// `online`, `silent` or `never`.
        public var state: String
        public var seenAt: Int?
        public var lane: [LaneRow]?

        enum CodingKeys: String, CodingKey {
            case state, lane
            case seenAt = "seen_at"
        }
    }

    public struct LaneRow: Codable, Equatable, Sendable {
        public var name: String?
        /// `running` or `queued`.
        public var state: String?
    }

    public struct Testers: Codable, Equatable, Sendable {
        /// When Apple was last asked who has which build.
        public var checked: Int?
    }
}

public struct ReleaseApp: Codable, Equatable, Identifiable, Sendable {
    public var id: String
    public var name: String
    public var buildable: Bool?
    public var blocked: String?
    public var canRebuild: Bool?
    public var error: String?
    public var platforms: [Platform]
    public var head: String?
    /// At most 200 of `waitingCount`.
    public var waiting: [Change]?
    public var waitingCount: Int?
    public var oldestAt: Int?
    public var builds: [Build]?
    public var nextAt: Int?
    /// `automatic` and `external`, each only where the app has that step.
    public var pauses: [String: Pause]?
    public var main: Main?
    public var building: Run?
    public var request: Request?
    public var lastRequest: Request?
    public var failure: Failure?

    enum CodingKeys: String, CodingKey {
        case id, name, buildable, blocked, error, platforms, head, waiting, builds, pauses, main, building, request, failure
        case canRebuild = "can_rebuild"
        case waitingCount = "waiting_count"
        case oldestAt = "oldest_at"
        case nextAt = "next_at"
        case lastRequest = "last_request"
    }

    public struct Platform: Codable, Equatable, Identifiable, Sendable {
        /// `ios`, `tvos` or `android`.
        public var id: String
        /// `waiting`, `failed`, `current` or `unknown`.
        public var state: String?
        /// The upload records and main were read lately; false also beside `failed`.
        public var known: Bool?
        public var waiting: Int?
        public var version: String?
        /// Nil until an upload of this platform is on record.
        public var build: Int?
        public var at: Int?
        public var testers: String?

        /// Built before, and nobody knows what was merged since. A failed platform can be this too.
        public var isUnsure: Bool { build != nil && (waiting ?? 0) == 0 && (known == false || state == "unknown") }
    }

    public struct Change: Codable, Equatable, Identifiable, Sendable {
        public var sha: String
        public var pr: Int?
        public var title: String
        public var at: Int?
        public var platforms: [String]?
        public var url: String?

        public var id: String { sha }
    }

    public struct Build: Codable, Equatable, Identifiable, Sendable {
        public var build: Int
        public var at: Int?
        /// Each platform in the upload, with the build before it there; nil for the first on record.
        public var platforms: [String: Int?]
        public var changes: [Change]?
        /// How many went in; `changes` lists at most 100 of them.
        public var changeCount: Int?
        /// The platforms all its changes are of, listed or not.
        public var touched: [String]?

        enum CodingKeys: String, CodingKey {
            case build, at, platforms, changes, touched
            case changeCount = "change_count"
        }

        public var id: String { "\(build) \(at ?? 0)" }

        public init(from decoder: Decoder) throws {
            let values = try decoder.container(keyedBy: CodingKeys.self)
            build = try values.decode(Int.self, forKey: .build)
            at = try values.decodeIfPresent(Int.self, forKey: .at)
            platforms = try values.decodeIfPresent([String: Int?].self, forKey: .platforms) ?? [:]
            changes = try values.decodeIfPresent([Change].self, forKey: .changes)
            touched = try values.decodeIfPresent([String].self, forKey: .touched)
            changeCount = try values.decodeIfPresent(Int.self, forKey: .changeCount)
        }
    }

    public struct Pause: Codable, Equatable, Sendable {
        /// `on`, `pausing`, `paused` or `resuming`.
        public var state: String
        public var actor: String?
        public var reason: String?

        /// A pause was asked for, whether or not the signing Mac has confirmed it.
        public var isPaused: Bool { state == "paused" || state == "pausing" }
    }

    public struct Main: Codable, Equatable, Sendable {
        public var sha: String?
        /// `success`, `failure`, `pending` or `none`.
        public var state: String?
        public var failing: [String]?
    }

    public struct Run: Codable, Equatable, Sendable {
        public var started: Int?
        public var created: Int?
    }

    public struct Request: Codable, Equatable, Sendable {
        public var id: Int
        /// `queued`, `running`, `confirming`, and once over `uploaded`, `failed`, `expired`,
        /// `unconfirmed` or `cancelled`.
        public var state: String
        public var actor: String?
        public var stateAt: Int?
        public var detail: String?

        enum CodingKeys: String, CodingKey {
            case id, state, actor, detail
            case stateAt = "state_at"
        }
    }

    public struct Failure: Codable, Equatable, Sendable {
        public var at: Int?
        public var line: String?
        public var url: String?
        public var platforms: [String]
    }
}
