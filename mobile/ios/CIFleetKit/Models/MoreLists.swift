import Foundation

// The models behind More's read lists. Every field a screen does not strictly need is optional, and
// keys the collector adds later are ignored.

// MARK: - Pull requests (cifleet/prs.py `slim`, as carried in `/api/snapshot` `prs`)

public struct PullRequest: Codable, Equatable, Identifiable, Sendable {
    public var repo: String?
    public var number: Int?
    public var title: String?
    public var headRef: String?
    public var baseRef: String?
    public var sha: String?
    public var author: String?
    public var owner: String?
    public var updatedTS: Int?
    public var createdTS: Int?
    /// True a conflict, false clean, nil not known (a draft, or still being checked).
    public var conflict: Bool?
    public var draft: Bool?
    /// `failed`, `unsatisfiable`, `offline`, `conflict`, `review`, `missing`, `unknown`, `running`,
    /// `no_checks`, `ready`, `draft_green`.
    public var state: String?
    /// `attention`, `ci` or `ready`.
    public var group: String?
    public var checks: Checks?
    public var counts: [String: Int]?
    public var jobsTotal: Int?
    public var eta: Int?
    public var missing: [String]?
    public var approvals: Approvals?
    public var stages: Int?
    public var efforts: [Effort]?
    public var effortState: String?
    public var attribution: Snapshot.EffortAttribution { .init(efforts: efforts, state: effortState) }

    public struct Effort: Codable, Equatable, Identifiable, Sendable {
        public var id: String
        public var url: String?
    }

    public var id: String { "\(repo ?? "")#\(number ?? 0)" }

    public struct Checks: Codable, Equatable, Sendable {
        public var source: String?
        public var passed: Int?
        public var total: Int?
        public var failed: Int?
        public var green: Bool?
    }

    public struct Approvals: Codable, Equatable, Sendable {
        public var required: Int?
        public var given: Int?
    }

    enum CodingKeys: String, CodingKey {
        case repo, number, title, author, owner, conflict, draft, state, group, checks, counts, eta, missing
        case approvals, stages, sha, efforts
        case effortState = "effort_state"
        case headRef = "head_ref"
        case baseRef = "base_ref"
        case updatedTS = "updated_ts"
        case createdTS = "created_ts"
        case jobsTotal = "jobs_total"
    }
}

// MARK: - Capacity (`/api/capacity`)

public struct CapacityView: Codable, Equatable, Sendable {
    public var available: Bool?
    public var current: Bool?
    public var error: String?
    public var observedAt: Int?
    public var serverNow: Int?
    public var windowDays: Int?
    public var totals: Totals?
    public var burden: Burden?
    public var coverage: JSONValue?
    public var nonadditive: String?
    /// Host -> its slot use per hour over the last day, sampled each minute (first page of selectors only).
    public var hostHours: [String: [HostHour]]?
    public var items: [Item]
    public var totalMatches: Int?
    public var truncated: Bool?

    /// One hour of a host's slots: the share busy (nil when it offered none) and the minutes all were.
    public struct HostHour: Codable, Equatable, Sendable {
        public var hour: Int
        public var busy: Double?
        public var fullMinutes: Int?
        public var sampledMinutes: Int?

        enum CodingKeys: String, CodingKey {
            case hour, busy
            case fullMinutes = "full_minutes"
            case sampledMinutes = "sampled_minutes"
        }
    }

    public struct Totals: Codable, Equatable, Sendable {
        public var registered: Int?
        public var onlineRegistrations: Int?
        public var observedServiceSlots: Int?
        public var qualifiedServiceSlots: Int?
        public var knownBusySlots: Int?
        public var knownFreeSlots: Int?
        public var occupancyUnknownSlots: Int?

        enum CodingKeys: String, CodingKey {
            case registered
            case onlineRegistrations = "online_registrations"
            case observedServiceSlots = "observed_service_slots"
            case qualifiedServiceSlots = "qualified_service_slots"
            case knownBusySlots = "known_busy_slots"
            case knownFreeSlots = "known_free_slots"
            case occupancyUnknownSlots = "occupancy_unknown_slots"
        }
    }

    public struct Burden: Codable, Equatable, Sendable {
        public var quality: String?
        public var sampledReadyJobSeconds: Int?
        public var monitoringSpanSeconds: Int?
        public var interpretation: String?

        enum CodingKeys: String, CodingKey {
            case quality, interpretation
            case sampledReadyJobSeconds = "sampled_ready_job_seconds"
            case monitoringSpanSeconds = "monitoring_span_seconds"
        }
    }

    /// One selector: the labels a job asks for, in one repository.
    public struct Item: Codable, Equatable, Identifiable, Sendable {
        public var selectorKey: String
        public var repo: String?
        public var labels: [String]?
        public var registered: Int?
        public var onlineRegistrations: Int?
        public var observedServiceSlots: Int?
        public var knownBusySlots: Int?
        public var knownFreeSlots: Int?
        public var readyJobsObserved: Int?
        public var readyJobsUncertain: Int?
        /// The physical hosts the collector can place behind the selector, and the first few by name.
        public var knownPhysicalHosts: Int?
        /// Of those, the hosts with a qualified runner online now.
        public var qualifiedOnlinePhysicalHosts: Int?
        /// Registrations whose physical host the collector cannot name.
        public var unknownPhysicalResources: Int?
        public var hostExcerpt: [String]?
        public var forecast: String?
        public var gaps: [String]?
        public var current: Bool?
        public var recommendation: Recommendation?

        public var id: String { selectorKey }

        enum CodingKeys: String, CodingKey {
            case repo, labels, registered, forecast, gaps, current, recommendation
            case selectorKey = "selector_key"
            case onlineRegistrations = "online_registrations"
            case observedServiceSlots = "observed_service_slots"
            case knownBusySlots = "known_busy_slots"
            case knownFreeSlots = "known_free_slots"
            case readyJobsObserved = "ready_jobs_observed"
            case readyJobsUncertain = "ready_jobs_uncertain"
            case knownPhysicalHosts = "known_physical_hosts"
            case qualifiedOnlinePhysicalHosts = "qualified_online_physical_hosts"
            case unknownPhysicalResources = "unknown_physical_resources"
            case hostExcerpt = "host_excerpt"
        }
    }

    public struct Recommendation: Codable, Equatable, Sendable {
        public var category: String?
        public var nextStep: String?
        public var executable: Bool?

        enum CodingKeys: String, CodingKey {
            case category, executable
            case nextStep = "next_step"
        }
    }

    enum CodingKeys: String, CodingKey {
        case available, current, error, totals, burden, coverage, nonadditive, items, truncated
        case observedAt = "observed_at"
        case serverNow = "server_now"
        case windowDays = "window_days"
        case totalMatches = "total_matches"
        case hostHours = "host_hours"
    }
}

/// `/api/overflow`: the AWS overflow scaler's last status.
public struct OverflowStatus: Codable, Equatable, Sendable {
    /// `missing` when the scaler has sent no status.
    public var state: String?
    public var live: Bool?
    public var reason: String?
    public var age: Int?
    public var now: Int?
    /// The host the scaler says it runs on; nil from a scaler that predates saying.
    public var host: String?
    /// The scaler's pools; absent when it has sent no status. `liveVMs` is nil when the status is not live.
    public var pools: [Pool]?
    /// The VMs the scaler has open, each with what it is doing.
    public var vms: [VM]?
    public var config: Config?
    public var spend: Spend?
    public var paused: Bool?

    public struct Pool: Codable, Equatable, Identifiable, Sendable {
        public var name: String
        /// The lanes this pool's VMs serve.
        public var labels: [String]?
        public var liveVMs: Int?
        public var maxVMs: Int?

        public var id: String { name }

        enum CodingKeys: String, CodingKey {
            case name, labels
            case liveVMs = "live_vms"
            case maxVMs = "max_vms"
        }
    }

    public struct VM: Codable, Equatable, Sendable {
        public var pool: String?
        public var type: String?
        public var spot: Bool?
        /// `busy`, `ready` (idle), or a phase on the way up or down.
        public var state: String?
        public var idleSince: Double?

        enum CodingKeys: String, CodingKey {
            case pool, type, spot, state
            case idleSince = "idle_since"
        }
    }

    public struct Config: Codable, Equatable, Sendable {
        /// Seconds an idle VM is kept before the scaler stops it.
        public var idleLimit: Int?
        public var monthlyCeiling: Double?

        enum CodingKeys: String, CodingKey {
            case idleLimit = "idle_limit_s"
            case monthlyCeiling = "monthly_ceiling_vm_hours"
        }
    }

    /// VM-hours this calendar month against the month's ceiling.
    public struct Spend: Codable, Equatable, Sendable {
        public var vmHours: Double?
        public var ceiling: Double?

        enum CodingKeys: String, CodingKey {
            case ceiling
            case vmHours = "vm_hours"
        }
    }
}

/// The recovery supervisor's policy (`/api/supervisor`): whether anything is recovered without a person.
public struct SupervisorView: Codable, Equatable, Sendable {
    public var policy: Policy?

    public struct Policy: Codable, Equatable, Sendable {
        /// `observe`, `manual` or `guarded`.
        public var mode: String?
    }
}

// MARK: - Lane (`/api/lane`)

public struct LaneView: Codable, Equatable, Sendable {
    public var now: Int?
    public var mode: Mode?
    public var controller: Controller?
    public var kpis: KPIs?
    public var active: [Request]?
    public var last24h: [Hour]?
    public var built: Built?
    public var batchCounts: [String: Int]?
    public var error: String?
    public var fresh: Bool?

    public struct Mode: Codable, Equatable, Sendable {
        public var mode: String?
        public var paused: Bool?
        public var by: String?
        public var at: Int?
    }

    public struct Controller: Codable, Equatable, Sendable {
        public var state: String?
        public var explanation: String?
    }

    public struct KPIs: Codable, Equatable, Sendable {
        public var heavyRuns: Int?
        public var unrequestedRuns: Int?
        public var passedPRs: Int?
        public var landedPRs: Int?
        public var runsPerMergedPR: Double?
        public var shadowRuns: Int?
        public var shadowSolo: Int?
        public var wasted24h: Int?
        public var requests24h: Int?
        public var needsYou: Int?

        enum CodingKeys: String, CodingKey {
            case heavyRuns = "heavy_runs"
            case unrequestedRuns = "unrequested_runs"
            case passedPRs = "passed_prs"
            case landedPRs = "landed_prs"
            case runsPerMergedPR = "runs_per_merged_pr"
            case shadowRuns = "shadow_runs"
            case shadowSolo = "shadow_solo"
            case wasted24h = "wasted_24h"
            case requests24h = "requests_24h"
            case needsYou = "needs_you"
        }
    }

    /// A lane request (cifleet/lane.py `public`).
    public struct Request: Codable, Equatable, Identifiable, Sendable {
        public var id: Int?
        public var repo: String?
        public var pr: Int?
        public var head: String?
        public var state: String?
        public var stateAt: Int?
        public var requestedAt: Int?
        public var title: String?
        public var reason: String?
        public var batchID: Int?

        enum CodingKeys: String, CodingKey {
            case id, repo, pr, head, state, title, reason
            case stateAt = "state_at"
            case requestedAt = "requested_at"
            case batchID = "batch_id"
        }
    }

    public struct Hour: Codable, Equatable, Sendable {
        public var hour: Int?
        public var requests: Int?
        public var engaged: Int?
        public var saved: Int?
    }

    public struct Built: Codable, Equatable, Sendable {
        public var batchExecution: Bool?
        public var why: String?

        enum CodingKeys: String, CodingKey {
            case why
            case batchExecution = "batch_execution"
        }
    }

    enum CodingKeys: String, CodingKey {
        case now, mode, controller, kpis, active, built, error, fresh
        case last24h
        case batchCounts = "batch_counts"
    }
}

// MARK: - Scheduler (`/api/scheduler`)

public struct SchedulerView: Codable, Equatable, Sendable {
    public var configured: Bool
    public var repo: String?
    public var received: Int?
    public var now: Int?
    /// The controller's last report; nil before it has reported.
    public var controller: Controller?

    public struct Controller: Codable, Equatable, Sendable {
        public var mode: String?
        public var generation: Int?
        public var hosts: [Host]?
        public var lease: Lease?
        public var decision: Decision?
        public var queueStatus: QueueStatus?

        enum CodingKeys: String, CodingKey {
            case mode, generation, hosts, lease, decision
            case queueStatus = "queue_status"
        }
    }

    public struct Host: Codable, Equatable, Identifiable, Sendable {
        public var name: String
        public var enabled: Bool?
        public var enrolled: Bool?
        /// `none`, `draining` or `drained`.
        public var drain: String?
        /// `reachable`, `unavailable`, `unverified` or `busy`.
        public var health: String?
        public var available: Vector?
        public var reserved: Vector?
        public var validUntil: Int?

        public var id: String { name }

        enum CodingKeys: String, CodingKey {
            case name, enabled, enrolled, drain, health, available, reserved
            case validUntil = "valid_until"
        }
    }

    public struct Vector: Codable, Equatable, Sendable {
        public var vcpus: Int?
        public var memoryMiB: Int?
        public var diskBytes: Int?

        enum CodingKeys: String, CodingKey {
            case vcpus
            case memoryMiB = "memory_mib"
            case diskBytes = "disk_bytes"
        }
    }

    public struct Lease: Codable, Equatable, Sendable {
        public var phase: String?
    }

    public struct Decision: Codable, Equatable, Sendable {
        public var status: String?
        public var repo: String?
        public var host: String?
    }

    public struct QueueStatus: Codable, Equatable, Sendable {
        public var observedAt: Int?
        public var attempts: [Attempt]?

        enum CodingKeys: String, CodingKey {
            case attempts
            case observedAt = "observed_at"
        }
    }

    /// `state` is `waiting`, `no_capacity` or `yielded`.
    public struct Attempt: Codable, Equatable, Sendable {
        public var state: String?
    }
}

// MARK: - Failures (`/api/failures`, cifleet/failures.py `summarize`)

public struct FailuresView: Codable, Equatable, Sendable {
    public var generated: Int?
    public var days: Int?
    public var total: Int?
    public var bySide: [String: Int]?
    public var causes: [Cause]?
    public var truncated: Bool?
    public var recent: [Row]?
    /// Failed jobs whose logs are not read yet.
    public var pending: Int?
    /// The earliest the ledger holds.
    public var oldest: Int?

    public struct Cause: Codable, Equatable, Identifiable, Sendable {
        public var cause: String
        public var title: String?
        public var side: String?
        public var count: Int?
        public var first: Int?
        public var last: Int?
        public var runners: [RunnerCount]?
        public var example: Example?

        public var id: String { cause }
    }

    public struct RunnerCount: Codable, Equatable, Sendable {
        public var runner: String
        public var count: Int?
    }

    public struct Example: Codable, Equatable, Sendable {
        public var repo: String?
        public var name: String?
        public var runner: String?
        public var step: String?
        public var line: String?
    }

    public struct Row: Codable, Equatable, Identifiable, Sendable {
        public var taskID: Int
        public var repo: String?
        public var name: String?
        public var runner: String?
        public var stopped: Int?
        public var cause: String?
        public var side: String?
        public var step: String?
        public var line: String?

        public var id: Int { taskID }

        enum CodingKeys: String, CodingKey {
            case repo, name, runner, stopped, cause, side, step, line
            case taskID = "task_id"
        }
    }

    enum CodingKeys: String, CodingKey {
        case generated, days, total, causes, truncated, recent, pending, oldest
        case bySide = "by_side"
    }
}

// MARK: - Catalog (`/api/catalog`)

public struct CatalogView: Codable, Equatable, Sendable {
    public var revision: Int?
    public var repo: String?
    public var branch: String?
    public var repos: [String]?
    public var jobs: [String: JSONValue]?
    public var images: [String: JSONValue]?
    public var removed: [String: JSONValue]?
    public var editable: Bool?
}

// MARK: - Feeds

extension Fleet {
    public var capacity: Feed<CapacityView> { feed("/api/capacity", name: "capacity") }
    public var overflow: Feed<OverflowStatus> { feed("/api/overflow", name: "the overflow status") }
    public var supervisor: Feed<SupervisorView> { feed("/api/supervisor", name: "the recovery policy") }
    public var lane: Feed<LaneView> { feed("/api/lane", name: "the lane") }
    public var scheduler: Feed<SchedulerView> { feed("/api/scheduler", name: "the scheduler") }
    public var failures: Feed<FailuresView> { feed("/api/failures", name: "failures") }
    public var catalog: Feed<CatalogView> { feed("/api/catalog", name: "the catalog") }
}

// MARK: - Finished jobs (`/api/finished`)

/// One page of finished jobs, newest first (cifleet/collector.py `finished_page`).
public struct FinishedPage: Codable, Equatable, Sendable {
    public var items: [Item]
    public var total: Int?
    public var since: Int?
    public var until: Int?

    public struct Item: Codable, Equatable, Identifiable, Sendable {
        public var taskID: Int
        public var jobID: Int?
        public var name: String?
        public var repo: String?
        public var runner: String?
        public var status: String?
        public var started: Int?
        public var stopped: Int?

        public var id: Int { taskID }

        enum CodingKeys: String, CodingKey {
            case name, repo, runner, status, started, stopped
            case taskID = "task_id"
            case jobID = "job_id"
        }
    }
}

extension Fleet {
    public var finished: Feed<FinishedPage> { feed("/api/finished", name: "finished jobs") }
}
