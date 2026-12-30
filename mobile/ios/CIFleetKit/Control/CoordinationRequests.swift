import Foundation

/// What a person typed for a coordination write did not make a request; `message` says what to change.
public struct InputRefusal: Error, Equatable, Sendable {
    public let message: String

    public init(_ message: String) { self.message = message }
}

/// The ledger's own limits (`cifleet/claims.py`), checked on the device so a slip is said before
/// the prompt instead of after it. The collector checks them again.
public enum Ledger {
    public static let harnesses = ["claude", "codex", "human", "other"]
    /// Seconds a hold may be asked for.
    public static let ttl = 60...43_200
    /// How long a change that overlaps holds waits in the inbox for them to end.
    public static let wait = 43_200
    public static let memoryMiB = 1...1_048_576
    public static let cpus = 0...256
    public static let textLimit = 200

    static func matches(_ text: String, _ pattern: String) -> Bool {
        text.range(of: "^(?:" + pattern + ")$", options: .regularExpression) != nil
    }

    public static func isSession(_ text: String) -> Bool { matches(text, "[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}") }
    public static func isLogin(_ text: String) -> Bool { matches(text, "[A-Za-z0-9][A-Za-z0-9_.-]{0,39}") }
    public static func isHost(_ text: String) -> Bool { matches(text, "[A-Za-z0-9][A-Za-z0-9_.-]{0,63}") }
}

extension Claim {
    /// A cordon is a disruptive change intent on the host whose summary starts "Cordon:", as the
    /// console declares and reads one (`ui/coordination-maintenance.js`).
    public func isCordon(of host: String) -> Bool {
        kind == "intent" && disruptive == true && (resources ?? []).contains("host:" + host)
            && (purpose ?? "").lowercased().hasPrefix("cordon:")
    }
}

extension FleetRequest {
    /// A cordon that overlaps holds and waits in the inbox for them to end.
    public func isCordon(of host: String) -> Bool {
        kind == "intent" && (resources ?? []).contains("host:" + host)
            && (summary ?? "").lowercased().hasPrefix("cordon:")
    }
}

extension ControlRequest {
    private static func holder(_ device: DeviceSession) -> JSONValue {
        .object(["harness": "human", "session": .string(device.session)])
    }

    /// Cordon a host: a disruptive change intent on `host:<name>`. With nothing in its way it is
    /// admitted at once; over active holds it waits in the controller inbox until they end.
    public static func cordon(host: String, ttl: Int, reason: String, as device: DeviceSession)
        throws(InputRefusal) -> ControlRequest {
        guard Ledger.isHost(host) else { throw InputRefusal("That is not a host name.") }
        guard Ledger.ttl.contains(ttl) else { throw InputRefusal("A cordon lasts between 1 minute and 12 hours.") }
        guard !reason.isEmpty else { throw InputRefusal("Say why; the cordon's summary carries it.") }
        return ControlRequest(path: "/api/intents", body: [
            "holder": holder(device), "ttl": .number(Double(ttl)),
            "summary": .string(String(("Cordon: " + reason).prefix(Ledger.textLimit))),
            "resources": .array([.string("host:" + host)]), "disruptive": true, "wait": .number(Double(Ledger.wait)),
        ], title: "Cordon \(host)")
    }

    /// Withdraw a request this device filed (a queued cordon) before it is admitted.
    public static func withdraw(request: String, reason: String = "", as device: DeviceSession, title: String) -> ControlRequest {
        var body: [String: JSONValue] = ["session": .string(device.session)]
        if !reason.isEmpty { body["reason"] = .string(reason) }
        return ControlRequest(path: "/api/requests/\(request)/withdraw", body: body, title: title)
    }

    /// A person hands the controller role to a named session. Without a login it goes to the
    /// login signed in here.
    public static func handover(toSession session: String, harness: String, login: String, current: Holder?,
                                signedIn: String?, reason: String, as device: DeviceSession)
        throws(InputRefusal) -> ControlRequest {
        guard Ledger.isSession(session) else {
            throw InputRefusal("The receiving session is 1 to 128 letters, digits, _ . : or -, starting with a letter or digit.")
        }
        guard Ledger.harnesses.contains(harness) else {
            throw InputRefusal("The harness is one of \(Ledger.harnesses.joined(separator: ", ")).")
        }
        guard login.isEmpty || Ledger.isLogin(login) else { throw InputRefusal("That is not a forge login.") }
        if let current, current.session == session, current.harness == harness,
           (login.isEmpty ? signedIn : login) == current.login {
            throw InputRefusal("That session already holds the role.")
        }
        var to: [String: JSONValue] = ["harness": .string(harness), "session": .string(session)]
        if !login.isEmpty { to["login"] = .string(login) }
        var body: [String: JSONValue] = ["session": .string(device.session), "harness": "human", "to": .object(to)]
        if !reason.isEmpty { body["reason"] = .string(reason) }
        return ControlRequest(path: "/api/controller/handover", body: body, title: "Hand over the controller role")
    }

    /// A person ends the controller's tenure; the role stays vacant until a session takes it.
    public static func revokeRole(reason: String, as device: DeviceSession) -> ControlRequest {
        ControlRequest(path: "/api/controller/revoke",
                       body: ["session": .string(device.session), "harness": "human", "reason": .string(reason)],
                       title: "Revoke the controller role")
    }

    /// Ask for room on a host, held by this device as a person. `host` nil lets admission choose
    /// the host with the most memory left.
    public static func claim(host: String?, memoryGiB: String, cpus: String, ttl: Int, purpose: String,
                             as device: DeviceSession) throws(InputRefusal) -> ControlRequest {
        // Digits and one decimal mark only: `Double` alone would also take "0x1p3", "1e3" and "Infinity",
        // and an infinite number of MiB is no `Int`.
        let typed = memoryGiB.replacingOccurrences(of: ",", with: ".")
        guard typed.wholeMatch(of: /[0-9]+(\.[0-9]*)?|\.[0-9]+/) != nil, let gib = Double(typed), gib > 0, gib <= 1024,
              case let mib = Int((gib * 1024).rounded()), Ledger.memoryMiB.contains(mib) else {
            throw InputRefusal("Memory is a number of GiB, up to 1024.")
        }
        guard let cores = Int(cpus), Ledger.cpus.contains(cores) else { throw InputRefusal("CPUs is a whole number from 0 to 256.") }
        guard Ledger.ttl.contains(ttl) else { throw InputRefusal("A claim lasts between 1 minute and 12 hours.") }
        guard !purpose.isEmpty else { throw InputRefusal("Say what the host is for; the ledger records the purpose.") }
        guard host.map(Ledger.isHost) ?? true else { throw InputRefusal("That is not a host name.") }
        var body: [String: JSONValue] = [
            "holder": holder(device), "ttl": .number(Double(ttl)), "purpose": .string(String(purpose.prefix(Ledger.textLimit))),
            "need": .object(["memory_mib": .number(Double(mib)), "cpus": .number(Double(cores))]),
        ]
        if let host { body["host"] = .string(host) }
        return ControlRequest(path: "/api/claims", body: body, title: "Request a host claim")
    }
}
