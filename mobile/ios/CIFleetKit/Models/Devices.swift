import Foundation

/// `GET /api/devices`: the devices registered for push, without their secrets, and whether push is
/// delivering (cifleet/devices.py).
public struct DeviceList: Codable, Equatable, Sendable {
    public var devices: [PushDevice]
    public var push: PushHealth?
}

public struct PushDevice: Codable, Equatable, Identifiable, Sendable {
    public var deviceID: String
    public var name: String?
    public var platform: String?
    public var environment: String?
    public var login: String?
    public var appBuild: String?
    public var session: String?
    public var registeredAt: Int?
    public var refreshedAt: Int?
    /// False once it cannot be pushed to: the push service called its token dead, or its registration
    /// lapsed (`lapsed`). It is told nothing until its app registers again.
    public var hasToken: Bool?
    public var deadAt: Int?
    public var deadReason: String?
    public var lastDelivery: Delivery?
    /// Actions it asked to hear the end of.
    public var watching: Int?

    public var id: String { deviceID }

    /// How the collector starts the reason of a lapsed registration.
    public static let lapsedPrefix = "Registration lapsed"

    /// The registration lapsed: the forge has not confirmed its operator's token for 30 days, or
    /// rejected it (cifleet/devices.py, "A registration lapses"). The collector refuses its device
    /// token until the operator signs in on it and registers it again.
    public var lapsed: Bool { hasToken == false && deadReason?.hasPrefix(Self.lapsedPrefix) == true }

    /// Why it cannot be pushed to and what puts that right, as a sentence; nil while it can.
    public var unreachable: String? {
        guard hasToken == false else { return nil }
        if lapsed, let deadReason { return deadReason.prefix(1).uppercased() + deadReason.dropFirst() + "." }
        return "The push service no longer knows it (\(deadReason ?? "no reason given")). Open the app on it to register again."
    }

    public struct Delivery: Codable, Equatable, Sendable {
        public var at: Int?
        public var channel: String?
        /// `delivered` (accepted by the push service), `failed` or `dead`.
        public var outcome: String?
        public var detail: String?
    }

    enum CodingKeys: String, CodingKey {
        case name, platform, environment, login, session, watching
        case deviceID = "device_id"
        case appBuild = "app_build"
        case registeredAt = "registered_at"
        case refreshedAt = "refreshed_at"
        case hasToken = "has_token"
        case deadAt = "dead_at"
        case deadReason = "dead_reason"
        case lastDelivery = "last_delivery"
    }
}

/// Whether notifications reach the registered devices: `idle` (none registered), `delivering`, or
/// `not_delivering` with the collector's sentence for why.
public struct PushHealth: Codable, Equatable, Sendable {
    public var state: String
    public var detail: String?
    public var since: Int?
    /// The collector has a notifier credential configured.
    public var configured: Bool?
    public var devices: Int?
    public var notifier: Notifier?

    public struct Notifier: Codable, Equatable, Sendable {
        public var reportedAt: Int?
        public var version: String?
        public var apns: Service?
        public var fcm: Service?

        enum CodingKeys: String, CodingKey {
            case version, apns, fcm
            case reportedAt = "reported_at"
        }
    }

    public struct Service: Codable, Equatable, Sendable {
        public var state: String
        public var detail: String?
    }

    public var isDelivering: Bool { state == "delivering" }
}
