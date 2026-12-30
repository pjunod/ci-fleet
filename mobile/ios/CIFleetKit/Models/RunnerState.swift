import Foundation

/// The one state word a runner has, from what its owner and the forge report. The order is the
/// order of the checks: a drain not confirmed outranks everything, because the runner can still
/// take a job.
public enum RunnerState: String, CaseIterable, Sendable {
    case drainRequested, drained, offline, busy, idle

    public init(_ runner: Snapshot.Runner) {
        if runner.draining == true {
            self = .drainRequested
        } else if runner.paused == true {
            self = .drained
        } else if runner.online != true {
            self = .offline
        } else if (runner.busy ?? 0) > 0 {
            self = .busy
        } else {
            self = .idle
        }
    }

    /// Where it sorts on a host: what a person may have to act on first.
    public var rank: Int {
        switch self {
        case .drainRequested: 0
        case .offline: 1
        case .busy: 2
        case .idle: 3
        case .drained: 4
        }
    }

    public var label: String {
        switch self {
        case .drainRequested: "drain requested"
        case .drained: "drained"
        case .offline: "offline"
        case .busy: "online, busy"
        case .idle: "online, idle"
        }
    }
}

extension Snapshot.Runner {
    public var state: RunnerState { RunnerState(self) }

    /// "Watchdog declined its last start at 09:03: insufficient host memory.", while that refusal stands.
    public func deferral(zone: TimeZone = .current) -> String? {
        guard let deferred = startDeferred else { return nil }
        return "Watchdog declined its last start" + (deferred.at.map { " at \(Format.clock($0, zone: zone))" } ?? "")
            + (deferred.reason.map { ": \($0)" } ?? "") + "."
    }

    /// How it is run, as a person finds it on the host: "Incus VM plurx-heavy-60", "systemd unit".
    public var form: String? {
        switch kind {
        case "incus": vm.map { "Incus VM \($0)" } ?? "Incus VM"
        case "systemd": "systemd unit"
        case "launchd": "launchd service"
        case "standby": "standby"
        case let other?: other
        case nil: nil
        }
    }
}
