import Foundation

/// `GET /api/snapshot`: the fleet as the collector last read it (cifleet/fleet.py `build_snapshot`).
///
/// Only the lists the Fleet screens draw (`hosts`, `runners`, `jobs`, `pools`) are required.
/// `activity`, `prs`, `finished`, `finished_page` and `audit` are kept as raw JSON.
public struct Snapshot: Codable, Equatable, Sendable {
    public var generated: Int?
    public var age: Int?
    public var fresh: Bool?
    public var forge: Forge?
    public var counts: Counts?
    /// Waiting jobs by class (`blocked`, `offline_only`, `busy`, ...).
    public var classes: [String: Int]?
    public var oldestWait: Int?
    public var alerts: [Alert]?
    public var hosts: [Host]
    public var runners: [Runner]
    public var jobs: Jobs
    /// What is known of a pause: who the owner's marker names, the drain the journal holds for it
    /// (nil when the marker was not written through the collector), and when the collector saw the
    /// stop confirmed (nil while it reads draining, or when the collector did not watch it happen).
    public struct Pause: Codable, Equatable, Sendable {
        public var by: String?
        public var reason: String?
        public var at: Int?
        public var actionID: String?
        public var confirmedAt: Int?
        /// False when the journal could not be read: `reason`, `at` and `actionID` are then unknown, not absent.
        public var journal: Bool?
        /// What the owning agent answered to the drain: where it wrote the marker.
        public var receipt: String?

        enum CodingKeys: String, CodingKey {
            case by, reason, at, journal, receipt
            case actionID = "action_id"
            case confirmedAt = "confirmed_at"
        }
    }

    public struct StartDeferred: Codable, Equatable, Sendable {
        /// When the watchdog run that declined it finished.
        public var at: Int?
        public var reason: String?
    }

    public var pools: [Pool]
    public var drift: [Drift]?
    public var activity: JSONValue?
    public var prs: [PullRequest]?
    public var prEfforts: [String: EffortAttribution]?

    public struct EffortAttribution: Codable, Equatable, Sendable {
        public var efforts: [PullRequest.Effort]?
        public var state: String?
        enum CodingKeys: String, CodingKey {
            case efforts
            case state = "effort_state"
        }
    }

    public func attribution(repo: String?, number: Int?) -> EffortAttribution? {
        guard let repo = repo?.lowercased(), repo.split(separator: "/").count == 2, let number, number > 0 else { return nil }
        if let pr = prs?.first(where: { $0.repo?.lowercased() == repo && $0.number == number }),
           pr.efforts != nil || pr.effortState != nil { return pr.attribution }
        return prEfforts?["\(repo)#\(number)"]
    }
    public var finished: JSONValue?
    public var finishedPage: JSONValue?
    public var audit: JSONValue?
    /// Agent reports keyed by host or guest name.
    public var agents: [String: Agent]?
    public var overflow: Overflow?

    enum CodingKeys: String, CodingKey {
        case generated, age, fresh, forge, counts, classes, alerts, hosts, runners, jobs, pools, drift
        case activity, prs, finished, audit, agents, overflow
        case prEfforts = "pr_efforts"
        case oldestWait = "oldest_wait"
        case finishedPage = "finished_page"
    }

    public struct Forge: Codable, Equatable, Sendable {
        public var ok: Bool?
        public var error: String?
        public var version: String?
        public var url: String?
        public var org: String?
        public var repo: String?
        public var repoURL: String?
        public var repos: [Repo]?
        public var orgError: String?
        public var runnerScope: String?
        public var queueScope: String?
        public var sourceHead: String?
        public var apiCalls: Int?
        public var pollSeconds: Double?

        enum CodingKeys: String, CodingKey {
            case ok, error, version, url, org, repo, repos
            case repoURL = "repo_url"
            case orgError = "org_error"
            case runnerScope = "runner_scope"
            case queueScope = "queue_scope"
            case sourceHead = "source_head"
            case apiCalls = "api_calls"
            case pollSeconds = "poll_seconds"
        }
    }

    public struct Repo: Codable, Equatable, Identifiable, Sendable {
        public var name: String
        public var watched: Bool?
        public var sourceHead: String?
        public var error: String?
        public var pullsError: String?
        public var pullsLoaded: Bool?

        public var id: String { name }

        enum CodingKeys: String, CodingKey {
            case name, watched, error
            case sourceHead = "source_head"
            case pullsError = "pulls_error"
            case pullsLoaded = "pulls_loaded"
        }
    }

    public struct Counts: Codable, Equatable, Sendable {
        public var registered: Int?
        public var online: Int?
        public var offline: Int?
        public var busy: Int?
        public var running: Int?
        public var waiting: Int?
        public var blocked: Int?
        public var unsatisfiable: Int?
        public var drift: Int?
        public var stale: Int?
        public var agents: Int?
        public var prs: Int?
        public var prsAttention: Int?
        public var unclaimedActivity: Int?

        enum CodingKeys: String, CodingKey {
            case registered, online, offline, busy, running, waiting, blocked, unsatisfiable, drift, stale, agents, prs
            case prsAttention = "prs_attention"
            case unclaimedActivity = "unclaimed_activity"
        }
    }

    public struct Alert: Codable, Equatable, Sendable {
        public var severity: String?
        public var kind: String
        public var pool: String?
        public var registered: Int?
        public var nextSchedule: Int?

        enum CodingKeys: String, CodingKey {
            case severity, kind, pool, registered
            case nextSchedule = "next_schedule"
        }
    }

    public struct Host: Codable, Equatable, Identifiable, Sendable {
        public var name: String
        public var alias: String?
        public var voter: Bool?
        public var cloud: Bool?
        public var runners: [String]?
        public var hostNames: [String]?
        public var reportingAgents: [String]?
        public var metricsAgent: String?
        public var agentAge: Int?
        public var metrics: Metrics?
        public var vms: [VM]?
        public var watchdog: JSONValue?

        public var id: String { name }

        enum CodingKeys: String, CodingKey {
            case name, alias, voter, cloud, runners, metrics, vms, watchdog
            case hostNames = "host_names"
            case reportingAgents = "reporting_agents"
            case metricsAgent = "metrics_agent"
            case agentAge = "agent_age"
        }
    }

    public struct Metrics: Codable, Equatable, Sendable {
        public var memTotal: Int?
        public var cpuCores: Int?
        public var memUsed: MemUsed?

        enum CodingKeys: String, CodingKey {
            case memTotal = "mem_total"
            case cpuCores = "cpu_cores"
            case memUsed = "mem_used"
        }
    }

    public struct MemUsed: Codable, Equatable, Sendable {
        public var ci: Int?
        public var plurx: Int?
        public var other: Int?
    }

    public struct VM: Codable, Equatable, Identifiable, Sendable {
        public var name: String
        public var status: String?
        public var controls: [String]?

        public var id: String { name }
    }

    public struct Usage: Codable, Equatable, Sendable {
        public var rss: Int?
        public var memCap: Int?

        enum CodingKeys: String, CodingKey {
            case rss
            case memCap = "mem_cap"
        }
    }

    public struct Runner: Codable, Equatable, Identifiable, Sendable {
        public var id: Int
        public var name: String
        public var scope: String?
        public var scopeRepo: String?
        public var neutral: String?
        public var cloud: Bool?
        public var uuid: String?
        public var host: String?
        public var alias: String?
        public var voter: Bool?
        public var labels: [String]?
        public var labelsState: String?
        public var status: String?
        public var online: Bool?
        public var expectedOffline: Bool?
        public var paused: Bool?
        public var draining: Bool?
        public var version: String?
        public var capacity: Int?
        public var busy: Int?
        public var tasks: [Int]?
        public var idleSince: Int?
        public var offlineReason: String?
        public var agent: String?
        public var controls: [String]?
        public var hygiene: JSONValue?
        public var execution: JSONValue?
        public var usage: Usage?
        public var shutdown: JSONValue?
        public var restartPending: JSONValue?
        public var reconfiguring: Bool?
        /// How it is run (`incus`, `systemd`, `launchd`), and the VM it is when it is one.
        public var kind: String?
        public var vm: String?
        /// Present while the owner's pause marker stands.
        public var pause: Pause?
        /// The host watchdog's last refusal to start this runner's stopped VM, while it stands.
        public var startDeferred: StartDeferred?

        enum CodingKeys: String, CodingKey {
            case id, name, scope, neutral, cloud, uuid, host, alias, voter, labels, status, online, paused, draining
            case version, capacity, busy, tasks, agent, controls, hygiene, execution, usage, shutdown, reconfiguring
            case kind, vm, pause
            case startDeferred = "start_deferred"
            case scopeRepo = "scope_repo"
            case labelsState = "labels_state"
            case expectedOffline = "expected_offline"
            case idleSince = "idle_since"
            case offlineReason = "offline_reason"
            case restartPending = "restart_pending"
        }
    }

    public struct Jobs: Codable, Equatable, Sendable {
        public var running: [Job]
        public var waiting: [Job]
        public var blocked: [Job]
    }

    /// A job in any of the three lists; the waiting and blocked ones carry `kind` and `reason`.
    public struct Job: Codable, Equatable, Identifiable, Sendable {
        public var jobID: Int
        public var repo: String?
        public var repoID: Int?
        public var attempt: Int?
        public var taskID: Int?
        public var name: String
        public var runsOn: [String]?
        public var pool: String?
        public var runID: Int?
        public var runIndex: Int?
        public var runStatus: String?
        public var workflow: String?
        public var pr: String?
        public var title: String?
        public var needs: [String]?
        // Running.
        public var runner: String?
        public var host: String?
        public var started: Int?
        public var elapsed: Int?
        public var elapsedExact: Bool?
        public var p50: Int?
        public var usage: Usage?
        public var attributed: Bool?
        public var runnerUUID: String?
        // Waiting and blocked.
        public var ready: Int?
        public var readyExact: Bool?
        public var waitingObserved: Int?
        public var waitFrom: Int?
        public var waitExact: Bool?
        public var waited: Int?
        public var kind: String?
        public var reason: String?
        public var flags: [String]?
        public var notes: [String]?
        public var eligible: [String]?
        public var offline: [OfflineRunner]?
        public var busy: [BusyRunner]?
        public var eta: Int?

        public var id: Int { jobID }

        enum CodingKeys: String, CodingKey {
            case repo, attempt, name, pool, workflow, pr, title, needs, runner, host, started, elapsed, p50, usage
            case attributed, ready, waited, reason, flags, notes, eligible, offline, busy, eta
            case jobID = "job_id"
            case repoID = "repo_id"
            case taskID = "task_id"
            case runsOn = "runs_on"
            case runID = "run_id"
            case runIndex = "run_index"
            case runStatus = "run_status"
            case elapsedExact = "elapsed_exact"
            case runnerUUID = "runner_uuid"
            case readyExact = "ready_exact"
            case waitingObserved = "waiting_observed"
            case waitFrom = "wait_from"
            case waitExact = "wait_exact"
            case kind = "class"
        }
    }

    public struct OfflineRunner: Codable, Equatable, Sendable {
        public var runner: String
        public var reason: String?
    }

    public struct BusyRunner: Codable, Equatable, Sendable {
        public var runner: String
        public var job: String?
        public var eta: Int?
    }

    public struct Pool: Codable, Equatable, Identifiable, Sendable {
        public var name: String
        public var labels: [String]?
        public var usedBy: [String]?
        public var repos: [String]?
        public var runners: [String]?
        public var registered: Int?
        public var online: Int?
        public var onlineSlots: Int?
        public var busySlots: Int?
        public var busy: Int?
        public var free: Int?
        public var waiting: Int?
        public var oldestWait: Int?
        public var nextSchedule: Int?
        public var requested: Bool?
        public var unsatisfiable: Bool?
        public var onDemandRepos: [String]?
        public var stats: JSONValue?

        public var id: String { name }

        enum CodingKeys: String, CodingKey {
            case name, labels, repos, runners, registered, online, busy, free, waiting, requested, unsatisfiable, stats
            case usedBy = "used_by"
            case onlineSlots = "online_slots"
            case busySlots = "busy_slots"
            case oldestWait = "oldest_wait"
            case nextSchedule = "next_schedule"
            case onDemandRepos = "on_demand_repos"
        }
    }

    public struct Drift: Codable, Equatable, Sendable {
        public var severity: String?
        public var kind: String
        public var title: String
        public var runners: [String]?
        /// Host names (`names` drift) or host detail objects, depending on the kind.
        public var hosts: JSONValue?
        public var ledger: String?
        public var nextSchedule: Int?
        public var fix: String?

        enum CodingKeys: String, CodingKey {
            case severity, kind, title, runners, hosts, ledger, fix
            case nextSchedule = "next_schedule"
        }
    }

    public struct Agent: Codable, Equatable, Sendable {
        public var host: String?
        /// `host` or `guest`.
        public var role: String?
        public var age: Int?
    }

    public struct Overflow: Codable, Equatable, Sendable {
        public var state: String?
        public var live: Bool?
        public var reason: String?
        public var age: Int?
        public var runners: JSONValue?
        /// Per waiting job id.
        public var jobs: [String: OverflowJob]?
    }

    public struct OverflowJob: Codable, Equatable, Sendable {
        public var cloud: JSONValue?
        public var text: String?
    }
}
