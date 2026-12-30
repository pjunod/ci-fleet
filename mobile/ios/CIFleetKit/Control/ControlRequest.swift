import Foundation

/// One write to the collector: where it goes, what it says, and the ID that makes sending it twice
/// the same as sending it once.
public struct ControlRequest: Codable, Equatable, Identifiable, Sendable {
    /// The request ID, made on the device before anything is sent (32 hex digits).
    public var id: String
    public var path: String
    public var body: [String: JSONValue]
    /// What it is, as the screens say it: "Drain runner 61".
    public var title: String

    public init(id: String = ControlRequest.newID(), path: String, body: [String: JSONValue], title: String) {
        self.id = id
        self.path = path
        self.body = body
        self.title = title
    }

    public static func newID() -> String {
        UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased()
    }

    /// The body as sent. Routes that take a request ID get this request's; the decision and release
    /// routes take none and are safe to repeat because the record's state refuses a second one.
    var payload: [String: JSONValue] {
        var payload = body
        if Self.takesRequestID(path) { payload["request_id"] = .string(id) }
        return payload
    }

    static func takesRequestID(_ path: String) -> Bool {
        ["/api/control", "/api/recovery/start", "/api/claims", "/api/intents", "/api/requests"].contains(path)
    }
}

/// Who this install is in the coordination ledger: a person, on one device.
public struct DeviceSession: Equatable, Sendable {
    /// `ios-1a2b3c4d`: made once per install and kept, as the console keeps `console-xxxxxxxx`.
    public let session: String

    public init(session: String) { self.session = session }

    public static func new() -> DeviceSession {
        DeviceSession(session: "ios-" + ControlRequest.newID().prefix(8))
    }
}

extension ControlRequest {
    /// Drain, resume, start VM, cancel run: the collector's journaled controls.
    public static func control(_ action: String, target: String, reason: String, repo: String? = nil,
                               title: String) -> ControlRequest {
        var body: [String: JSONValue] = ["action": .string(action), "target": .string(target), "reason": .string(reason)]
        if let repo { body["repo"] = .string(repo) }
        return ControlRequest(path: "/api/control", body: body, title: title)
    }

    /// A guarded start of the plan that was read: the collector acts only if it is still that plan.
    public static func recovery(resourceID: String, plan: RecoveryPlan, reason: String, title: String) -> ControlRequest? {
        guard let hash = plan.planHash, let precondition = plan.precondition, let validUntil = plan.validUntil else { return nil }
        return ControlRequest(path: "/api/recovery/start", body: [
            "resource_id": .string(resourceID), "plan_hash": .string(hash), "precondition": precondition,
            "valid_until": .number(Double(validUntil)), "authorization_seconds": .number(60), "reason": .string(reason),
        ], title: title)
    }

    /// Approve, queue or deny a request, as a person.
    public static func decision(_ verb: String, request: String, reason: String, as device: DeviceSession,
                                title: String) -> ControlRequest {
        ControlRequest(path: "/api/requests/\(request)/\(verb)",
                       body: ["session": .string(device.session), "harness": "human", "reason": .string(reason)],
                       title: title)
    }

    /// Release a host claim (or close an intent). This device ends its own hold as its holder; one
    /// another session of the same login holds is ended with `force`, which the ledger records
    /// with the reason.
    public static func release(_ id: String, intent: Bool = false, heldBy session: String?, reason: String,
                               as device: DeviceSession, title: String) -> ControlRequest {
        var body: [String: JSONValue] = ["session": .string(device.session)]
        // The ledger takes a reason or none; ending another session's hold needs one, with force.
        if !reason.isEmpty { body["reason"] = .string(reason) }
        if session != device.session { body["force"] = true }
        return ControlRequest(path: "/api/\(intent ? "intents" : "claims")/\(id)/\(intent ? "close" : "release")",
                              body: body, title: title)
    }
}

extension JSONValue: ExpressibleByStringLiteral, ExpressibleByBooleanLiteral {
    public init(stringLiteral value: String) { self = .string(value) }
    public init(booleanLiteral value: Bool) { self = .bool(value) }
}
