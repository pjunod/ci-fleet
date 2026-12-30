import Foundation

/// One line of an action's journal as the screens show it: what was recorded, when, and the fixed
/// sentence for what that record does and does not establish.
///
/// The journal is the collector's; this only names its events. A step that nothing has observed
/// yet is listed as not observed, never left out and never ticked.
public struct JournalStep: Equatable, Identifiable, Sendable {
    public var id: String
    /// The journal's own word, set in the monospaced face: `requested`, `agent_reported`.
    public var name: String
    public var at: Int?
    public var detail: String
    public var observed: Bool

    public init(id: String, name: String, at: Int?, detail: String, observed: Bool) {
        self.id = id
        self.name = name
        self.at = at
        self.detail = detail
        self.observed = observed
    }

    /// The recorded events, oldest first, then what the action still waits for.
    ///
    /// The collector re-checks a guarded action's postcondition on every pass and journals each
    /// check; only the latest is listed. `brief` keeps the request, the offer and the owner's
    /// answer, which is what a summary shows; the journal screen lists everything.
    public static func steps(events: [JournalEvent], action: Action?, brief: Bool = false) -> [JournalStep] {
        let ordered = events.sorted { $0.seq < $1.seq }
        let lastCheck = ordered.last { $0.kind == "guarded_postcondition_observed" }?.seq
        var offered = false
        var steps: [JournalStep] = []
        for event in ordered {
            if event.kind == "guarded_postcondition_observed", brief || event.seq != lastCheck { continue }
            if brief {
                switch event.kind {
                case "control_offered_unacknowledged", "guarded_offer_committed":
                    if offered { continue }
                    offered = true
                case "control_queued_volatile", "guarded_claim_committed", "guarded_terminal_disposition",
                     "guarded_terminal_acknowledged":
                    continue
                case "guarded_owner_receipt" where event.payload?["state"]?.string == "received":
                    continue
                default:
                    break
                }
            }
            steps.append(recorded(event, action: action))
        }
        if let action, action.protection == "potentially_active" || steps.isEmpty == false {
            steps += pending(action)
        }
        return steps
    }

    static func recorded(_ event: JournalEvent, action: Action? = nil) -> JournalStep {
        let agent = event.sourceID ?? "host"
        let state = event.payload?["state"]?.string
        let name: String, detail: String
        switch event.kind {
        case "control_request_observed":
            name = "requested"
            detail = "Persisted intent, signed by \(event.actor ?? "an operator"). Not execution."
        case "control_queued_volatile":
            name = "queued_volatile"
            detail = "Held for the host agent's next poll. Lost if the collector restarts first."
        case "control_offered_unacknowledged":
            name = "offered_unacknowledged"
            detail = "Offered to the \(agent) host agent in its poll."
        case "agent_result_observed":
            name = "agent_reported"
            detail = "The \(agent) agent returned a receipt. A receipt is not the outcome."
        case "control_refused":
            name = "refused"
            detail = "The collector refused it. Nothing was done."
        case "control_expired_undelivered":
            name = "expired_undelivered"
            detail = "No agent collected it within its minute. Nothing was done."
        case "control_delivery_unknown":
            name = "delivery_unknown"
            detail = "An effect may have happened and the collector cannot say. It is not replayed."
        case "forge_result_observed":
            name = "forge_returned"
            detail = "The forge answered the request."
        case "guarded_offer_committed":
            name = "offered"
            detail = "Offered to the resource's owner in its report."
        case "guarded_claim_committed":
            name = "claimed"
            detail = "The owner claimed it: it may be carried out once, by that owner."
        case "guarded_owner_receipt" where state == "received":
            name = "received"
            detail = "Its owner (\(agent)) has the command."
        case "guarded_owner_receipt":
            name = state ?? "owner_reported"
            let said = action?.evidence?["reason"]?.string
            detail = "Its owner (\(agent)) returned a receipt" + (said.map { ": \($0)" } ?? "") + ". A receipt is not the outcome."
        case "guarded_terminal_disposition":
            name = "disposition recorded"
            detail = "The collector recorded the owner's answer as final for this command."
        case "guarded_terminal_acknowledged":
            name = "acknowledged"
            detail = "The owner acknowledged the collector's record."
        case "guarded_postcondition_observed":
            name = "postcondition checked"
            detail = "Evidence now: \((event.payload?["current_evidence"]?.string ?? "unknown").replacingOccurrences(of: "_", with: " ")); "
                + "level \(event.payload?["level"]?.string ?? "unverified")."
        default:
            name = state ?? event.kind
            detail = ""
        }
        return JournalStep(id: "event-\(event.seq)", name: name, at: event.observedAt, detail: detail, observed: true)
    }

    /// What is known of a drain or a resume (png/IOSInFlight.png): the request, the agent's receipt,
    /// then what only the runner's owner can say. `receipt` is the agent's own sentence and `busy`
    /// what the last probe found the runner doing. Once the agent has answered, the offer it
    /// answered is left to the full journal.
    public static func runnerControl(events: [JournalEvent], action: Action, runner: Snapshot.Runner?, receipt: String?,
                                     busy: String?) -> [JournalStep] {
        var steps = Self.steps(events: events, action: nil, brief: true)
        if let index = steps.firstIndex(where: { $0.name == "agent_reported" }) {
            if let receipt { steps[index].detail = "Receipt: \(receipt)." }
            steps.removeAll { $0.name == "offered_unacknowledged" }
        }
        let phase = ActionPhase(action: action, runner: runner)
        guard phase.isOpen || phase == .confirmed else { return steps }
        let done = phase == .confirmed
        if action.action == "resume" {
            steps.append(JournalStep(id: "pending-resume", name: "confirmed resumed", at: nil,
                                     detail: done ? "Its owner reports the marker gone. The runner takes jobs again."
                                         : "Set when the runner's owner reports the marker gone, never by this app.",
                                     observed: done))
            return steps
        }
        let at = done ? runner?.pause?.confirmedAt : nil
        steps.append(JournalStep(id: "pending-unit", name: "unit stop", at: at,
                                 detail: done ? "The runner unit is stopped."
                                     : busy.map { "\($0) A busy runner is not stopped." }
                                     ?? "Idle at the last probe. The unit stops on the owner's next pass.",
                                 observed: done))
        steps.append(JournalStep(id: "pending-stop", name: "confirmed stopped", at: at,
                                 detail: done ? "Its owner reports the marker no longer reads draining. The slot is free."
                                     : "Set by the owning tool, never by this app. Until then the slot is not free and may "
                                     + "take one more job.",
                                 observed: done))
        return steps
    }

    /// What an action's outcome still needs, from its verification level (cifleet/recovery.py).
    static func pending(_ action: Action) -> [JournalStep] {
        let level = action.verification?["level"]?.string ?? "unverified"
        let target = action.target?["target"]?.string ?? "the target"
        switch action.action {
        case "drain":
            guard level == "unverified", action.protection == "potentially_active" else { return [] }
            return [JournalStep(id: "pending-stop", name: "confirmed stopped", at: nil,
                                detail: "Set by the owning tool when the unit stops, never by this app.", observed: false)]
        case "start_vm":
            let online = level != "unverified"
            let pickup = level == "pickup_verified"
            return [JournalStep(id: "pending-online", name: "runner online", at: nil,
                                detail: online ? "\(target) is registered online again."
                                    : "Nothing here proves \(target) booted.", observed: online),
                    JournalStep(id: "pending-pickup", name: "independent pickup", at: nil,
                                detail: pickup ? "It took a waiting job." : "Resolved only when it takes a waiting job.",
                                observed: pickup)]
        default:
            guard level == "unverified", action.protection == "potentially_active" else { return [] }
            return [JournalStep(id: "pending-outcome", name: "outcome", at: nil,
                                detail: "Nothing has observed the outcome.", observed: false)]
        }
    }
}

extension Action {
    /// "Drain runner 60": the control and what it was sent to.
    public var title: String {
        let verbs = ["drain": "Drain", "resume": "Resume", "start_vm": "Start VM", "cancel_run": "Cancel run",
                     "delete_runner": "Delete runner"]
        let name = action ?? ""
        let verb = verbs[name] ?? (name.prefix(1).uppercased() + name.dropFirst().replacingOccurrences(of: "_", with: " "))
        return [verb, target?["target"]?.string ?? ""].filter { !$0.isEmpty }.joined(separator: " ")
    }
}
