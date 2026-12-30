import Foundation

/// What the journal says of an action, in the few phases the screens word differently.
///
/// It is read from the collector's action and, for a drain, from what the runner's owner reports;
/// the app never moves an action forward itself.
public enum ActionPhase: Equatable, Sendable {
    /// Recorded; the owning agent has not been offered it.
    case requested
    /// Offered to the owning agent, which has not answered.
    case offered
    /// The owner returned a receipt; the outcome is not observed.
    case reported
    /// The owner's tool or the collector's evidence confirms the outcome.
    case confirmed
    /// The collector refused it; nothing was done.
    case refused
    /// The owning agent never collected it within its minute; nothing was done.
    case expired
    /// An effect may have happened and the collector cannot say.
    case uncertain
    /// The journal has closed it without a confirmation this app knows how to word.
    case closed

    /// - Parameter runner: the runner a drain or resume names, as the snapshot has it now.
    public init(action: Action, runner: Snapshot.Runner? = nil) {
        let level = action.verification?["level"]?.string
        switch action.state {
        case "refused":
            self = .refused
        case "expired_undelivered":
            self = .expired
        case "delivery_unknown":
            self = .uncertain
        case "requested", "queued_volatile", "issued":
            self = .requested
        case "offered_unacknowledged", "offered", "received", "claimed":
            self = .offered
        case "agent_reported", "owner_reported", "forge_request_returned":
            switch action.action {
            case "drain":
                self = runner.map { $0.paused == true && $0.draining != true } == true ? .confirmed : .reported
            case "resume":
                self = runner.map { $0.paused != true } == true ? .confirmed : .reported
            case "start_vm":
                self = level == "service_restored" || level == "pickup_verified" ? .confirmed : .reported
            case "cancel_run", "delete_runner":
                self = action.state == "forge_request_returned" ? .confirmed : .reported
            default:
                self = action.protection == "potentially_active" ? .reported : .closed
            }
        default:
            self = action.protection == "potentially_active" ? .reported : .closed
        }
    }

    /// Still waiting on something nothing has observed.
    public var isOpen: Bool { self == .requested || self == .offered || self == .reported }
}
