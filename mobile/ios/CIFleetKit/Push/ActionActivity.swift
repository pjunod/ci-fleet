import ActivityKit
import Foundation

/// The Live Activity that follows one control in flight (png/IOSLockScreen.png).
///
/// Its state is `in_flight[].activity` of `/api/attention`, key for key: the app starts the activity
/// with it, and ci-fleet-notifier sends the same object as a push's `content-state`
/// (cifleet/attention.py `_activity`), so the collector words the lock screen once for both.
public struct ActionActivityAttributes: ActivityAttributes, Sendable {
    public struct ContentState: Codable, Hashable, Sendable {
        /// "Drain runner 60 · host2".
        public var title: String
        /// "Requested · not confirmed stopped", "Confirmed stopped".
        public var state: String
        /// `in_flight`, `confirmed` or `ended`.
        public var phase: String
        public var requestedAt: Int?
        /// The job the runner is busy with, which a drain waits for.
        public var jobName: String?
        public var jobStarted: Int?
        public var jobP50: Int?

        enum CodingKeys: String, CodingKey {
            case title, state, phase
            case requestedAt = "requested_at"
            case jobName = "job_name"
            case jobStarted = "job_started"
            case jobP50 = "job_p50"
        }

        public init(title: String, state: String, phase: String, requestedAt: Int? = nil,
                    jobName: String? = nil, jobStarted: Int? = nil, jobP50: Int? = nil) {
            self.title = title
            self.state = state
            self.phase = phase
            self.requestedAt = requestedAt
            self.jobName = jobName
            self.jobStarted = jobStarted
            self.jobP50 = jobP50
        }

        public var isFinal: Bool { phase != "in_flight" }
        public var isConfirmed: Bool { phase == "confirmed" }

        /// When the activity was requested, on this device's clock.
        public var requested: Date? { requestedAt.map { Date(timeIntervalSince1970: TimeInterval($0)) } }

        /// The busy job's start and its usual end (p50), on this device's clock; nil with no job.
        public var job: (name: String, started: Date, usualEnd: Date?)? {
            guard let jobName, let jobStarted else { return nil }
            let started = Date(timeIntervalSince1970: TimeInterval(jobStarted))
            return (jobName, started, jobP50.map { started.addingTimeInterval(TimeInterval($0)) })
        }

        /// The instants moved by `seconds`: the collector's clock to this device's, so the lock
        /// screen's own timers count from the right moment whatever the two clocks say.
        public func shifted(by seconds: Int) -> ContentState {
            var moved = self
            moved.requestedAt = requestedAt.map { $0 + seconds }
            moved.jobStarted = jobStarted.map { $0 + seconds }
            return moved
        }
    }

    public var actionID: String
    /// `a-52c9b7`.
    public var shortID: String

    public init(actionID: String, shortID: String) {
        self.actionID = actionID
        self.shortID = shortID
    }

    /// Where a tap on the activity lands: the action's own screen.
    public var link: URL { Deeplink(destination: .now, path: [.action(actionID)]).url }
}
