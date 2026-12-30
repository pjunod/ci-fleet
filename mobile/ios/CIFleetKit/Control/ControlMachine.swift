import Foundation

/// Where one control is between the person's tap and the collector's answer.
///
/// The machine never says a control was carried out. `accepted` means the collector recorded the
/// request and answered; what the owning tool then did is the journal's to say (`ActionPhase`).
public enum ControlState: Equatable, Sendable {
    /// The confirm sheet is up; nothing has left the device.
    case confirming
    /// The vault was asked for the token: the biometric prompt is up. `sent` attempts went before this
    /// prompt and got no answer: none on the first ask, some when the person asks again from `unknown`.
    case authorizing(sent: Int)
    /// Attempt `attempt` is on the wire.
    case sending(attempt: Int)
    /// The connection dropped without an answer; the same request goes again shortly.
    case waitingToRetry(attempt: Int)
    /// The collector said 403; it is being asked which of its two reasons applies.
    case identifying(message: String)
    /// The collector answered yes.
    case accepted(ControlOutcome)
    /// The collector answered no, or nothing was sent.
    case refused(ControlRefusal)
    /// Sent `attempts` times with no answer that settles it: it may or may not have been recorded.
    case unknown(attempts: Int, ControlDoubt)
    /// The person closed the sheet before anything was sent.
    case cancelled
}

/// Why the outcome of a control that was sent is not known.
public enum ControlDoubt: Equatable, Sendable {
    /// The connection dropped or timed out on every attempt.
    case noAnswer
    /// The collector answered that it could not say what it recorded (5xx), in its words.
    case said(String)
    /// Something answered yes without the collector's JSON: a sign-in page of the network the device
    /// is on, or another machine at that address. Nothing says the collector saw the request.
    case notTheCollector(status: Int)
    /// The person asked again and nothing went: the prompt was not passed, or the token is gone. The
    /// earlier attempts are as unanswered as they were.
    case notAskedAgain(String)
}

/// What the collector said when it said yes.
public struct ControlOutcome: Equatable, Sendable {
    /// The journal's ID for the control; a coordination write has none.
    public var actionID: String?
    /// The collector's own sentence: "queued for host2".
    public var result: String?
    /// The collector had this request already and did not carry it out again.
    public var replayed: Bool
    /// The record a coordination write returns, as it stands after the write: the request, the
    /// hold, or the controller role.
    public var record: JSONValue?

    public init(actionID: String? = nil, result: String? = nil, replayed: Bool = false, record: JSONValue? = nil) {
        self.actionID = actionID
        self.result = result
        self.replayed = replayed
        self.record = record
    }
}

/// Why a control did not go through. In every case but `settledBefore` and `uncertain` nothing was done.
public enum ControlRefusal: Equatable, Sendable {
    /// No token is kept on this device, or the collector did not accept it (401).
    case notSignedIn(String?)
    /// The person did not pass the biometric prompt, so the token was never read.
    case notAuthenticated(String)
    /// The token's account may not operate the fleet.
    case readOnly(String)
    /// The collector takes no control from this device's address.
    case address(String)
    /// The collector recorded the request and refused it (409); `actionID` is its journal entry.
    case conflict(String, actionID: String?)
    /// The collector recorded the request and cannot say whether it took effect (the forge or the
    /// owner never answered it). It is not sent again; `actionID` is its journal entry.
    case uncertain(String, actionID: String?)
    /// A retry was refused after an attempt whose answer was lost: that attempt may be what did it.
    case settledBefore(String)
    /// Any other refusal, with the collector's status and words.
    case rejected(status: Int, String)
}

/// The collector's answer to a write, as far as the machine reads it.
public struct ControlAnswer: Equatable, Sendable {
    public var status: Int
    public var body: JSONValue?

    public init(status: Int, body: JSONValue? = nil) {
        self.status = status
        self.body = body
    }

    /// The collector's own words. A refused admission says why in `reason`, and for a claim on
    /// whichever host fits, each host's reason beside it.
    var message: String {
        if let words = body?["error"]?.string ?? body?["result"]?.string { return words }
        guard let reason = body?["reason"]?.string else { return "The collector answered \(status)." }
        guard case .array(let hosts)? = body?["hosts"] else { return reason }
        let each = hosts.compactMap { row in row["host"]?.string.flatMap { host in row["reason"]?.string.map { "\(host): \($0)" } } }
        return each.isEmpty ? reason : reason + " (" + each.joined(separator: "; ") + ")"
    }
}

public enum ControlEvent: Equatable, Sendable {
    /// The person pressed the confirming button (or, from `unknown`, asked again).
    case confirm
    case cancel
    case tokenReleased
    /// No token is stored for this collector.
    case tokenMissing
    /// The prompt was cancelled or failed.
    case tokenDenied(String)
    case answered(ControlAnswer)
    /// No answer: the connection dropped or timed out.
    case connectionLost
    case retryDue
    /// What `/api/whoami` said after a 403; nil when it could not be asked.
    case identified(canWrite: Bool?, addressAllowed: Bool?)
}

/// What the runner must do after a transition.
public enum ControlEffect: Equatable, Sendable {
    /// Keep the request on the device before it is first sent, so it survives the app.
    case remember
    /// Drop the kept request: the collector gave a definite answer.
    case forget
    /// Ask the vault for the token (this is the biometric prompt).
    case readToken
    case send(attempt: Int)
    case retry(afterSeconds: Int)
    /// Ask `/api/whoami` which reason a 403 has.
    case identify
    /// Drop the token from memory.
    case releaseToken
}

/// The control state machine: a pure function from a state and an event to the next state and what
/// to do. Android ports this table verbatim (`ControlMachineTest`); see `ControlMachineTests`.
///
/// One request ID lives for the whole machine. Every attempt sends it, so the collector carries the
/// control out at most once however many times the connection drops.
public enum ControlMachine {
    /// Attempts in one round, before the outcome is called unknown and the person is asked.
    public static let maxAttempts = 3
    /// Seconds before the second and the third attempt of a round.
    public static let retryDelays = [1, 3]
    /// What `unknown` says when the person asked again and this device keeps no token any more.
    public static let noToken = "This device keeps no token for this collector any more."

    /// The attempt that ends the round `attempt` is in. Attempts are counted across rounds, so that
    /// asking again from `unknown` goes on from the attempts already made: 1 to 3, then 4 to 6.
    public static func lastAttempt(_ attempt: Int) -> Int {
        (attempt + maxAttempts - 1) / maxAttempts * maxAttempts
    }

    public struct Step: Equatable, Sendable {
        public var state: ControlState
        public var effects: [ControlEffect]

        public init(_ state: ControlState, _ effects: [ControlEffect] = []) {
            self.state = state
            self.effects = effects
        }
    }

    /// An event the state does not take leaves it where it is, with nothing to do.
    public static func reduce(_ state: ControlState, _ event: ControlEvent) -> Step {
        switch (state, event) {
        case (.confirming, .confirm):
            return Step(.authorizing(sent: 0), [.readToken])
        case (.unknown(let attempts, _), .confirm):
            // Asked again: the attempts already made still count, because any of them may have arrived.
            return Step(.authorizing(sent: attempts), [.readToken])
        case (.confirming, .cancel):
            return Step(.cancelled)
        case (.unknown, .cancel):
            // Given up on by the person; the collector may still hold it, and the journal will say.
            return Step(.cancelled, [.forget])

        case (.authorizing(0), .tokenReleased):
            return Step(.sending(attempt: 1), [.remember, .send(attempt: 1)])
        case (.authorizing(let sent), .tokenReleased):
            return Step(.sending(attempt: sent + 1), [.send(attempt: sent + 1)])
        case (.authorizing(0), .tokenMissing):
            return Step(.refused(.notSignedIn(nil)))
        case (.authorizing(0), .tokenDenied(let reason)):
            return Step(.refused(.notAuthenticated(reason)))
        // Nothing went this time. Attempts went before and are still unanswered: the control stays
        // unknown and kept, and is not called "not sent".
        case (.authorizing(let sent), .tokenMissing):
            return Step(.unknown(attempts: sent, .notAskedAgain(noToken)))
        case (.authorizing(let sent), .tokenDenied(let reason)):
            return Step(.unknown(attempts: sent, .notAskedAgain(reason)))

        case (.sending(let attempt), .connectionLost):
            guard attempt < lastAttempt(attempt) else {
                return Step(.unknown(attempts: attempt, .noAnswer), [.releaseToken])
            }
            return Step(.waitingToRetry(attempt: attempt),
                        [.retry(afterSeconds: retryDelays[(attempt - 1) % maxAttempts])])
        case (.waitingToRetry(let attempt), .retryDue):
            return Step(.sending(attempt: attempt + 1), [.send(attempt: attempt + 1)])
        case (.waitingToRetry(let attempt), .cancel):
            // Attempt `attempt` may have arrived: stopping the retries does not undo it.
            return Step(.unknown(attempts: attempt, .noAnswer), [.releaseToken])

        case (.sending(let attempt), .answered(let answer)):
            return answered(answer, attempt: attempt)

        case (.identifying(let message), .identified(let canWrite, let addressAllowed)):
            if addressAllowed == false { return Step(.refused(.address(message)), [.forget, .releaseToken]) }
            if canWrite == false { return Step(.refused(.readOnly(message)), [.forget, .releaseToken]) }
            return Step(.refused(.rejected(status: 403, message)), [.forget, .releaseToken])

        default:
            return Step(state)
        }
    }

    private static func answered(_ answer: ControlAnswer, attempt: Int) -> Step {
        let done: [ControlEffect] = [.forget, .releaseToken]
        switch answer.status {
        case 200...299:
            // Every yes of the collector's is a JSON object. A yes without one came from something
            // else, and says nothing about what the collector recorded; the request stays kept.
            guard case .object? = answer.body else {
                return Step(.unknown(attempts: attempt, .notTheCollector(status: answer.status)), [.releaseToken])
            }
            // What the write left: the request, the hold, or the controller role as it now stands.
            let record = answer.body?["request"] ?? answer.body?["claim"] ?? answer.body?["role"]
            // A change that overlaps holds is filed, not admitted; `reason` says what it waits for.
            let waiting = answer.body?["pending"] == .bool(true) ? answer.body?["reason"]?.string : nil
            return Step(.accepted(ControlOutcome(actionID: answer.body?["action_id"]?.string,
                                                 result: answer.body?["result"]?.string ?? waiting,
                                                 replayed: answer.body?["replayed"] == .bool(true)
                                                     || answer.body?["created"] == .bool(false),
                                                 record: record)), done)
        case 401:
            return Step(.refused(.notSignedIn(answer.message)), done)
        case 403:
            return Step(.identifying(message: answer.message), [.identify])
        case 409:
            if answer.body?["uncertain"] == .bool(true) {
                return Step(.refused(.uncertain(answer.message, actionID: answer.body?["action_id"]?.string)), done)
            }
            if let actionID = answer.body?["action_id"]?.string {
                return Step(.refused(.conflict(answer.message, actionID: actionID)), done)
            }
            if answer.body?["granted"] == .bool(false) {
                // Admission said no: nothing was recorded on this attempt or an earlier one.
                return Step(.refused(.conflict(answer.message, actionID: nil)), done)
            }
            // No journal entry names this request, so a refused retry cannot be told from the
            // answer to a first attempt that did arrive.
            return Step(.refused(attempt > 1 ? .settledBefore(answer.message) : .conflict(answer.message, actionID: nil)), done)
        case 500...599:
            // The collector could not say what it recorded; the request stays kept.
            return Step(.unknown(attempts: attempt, .said(answer.message)), [.releaseToken])
        default:
            return Step(.refused(.rejected(status: answer.status, answer.message)), done)
        }
    }
}
