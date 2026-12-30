import Foundation

/// Where this device's own token for the collector lives: the secret a registration answers
/// (`POST /api/devices`), good only for this device's push token, its watches and its removal.
public protocol DeviceTokenStore: Sendable {
    func token() -> String?
    func store(_ token: String)
    func remove()
}

/// The device token in the Keychain, for this device only and never in a backup. It is readable
/// without the person (after the first unlock): the push service rotates a push token in the
/// background, and a Live Activity's token arrives a moment after it starts. It can change nothing
/// on the fleet, which is why the operator's token, behind Face ID, is not used for these.
public struct KeychainDeviceTokenStore: DeviceTokenStore {
    static let service = "tv.plurx.cifleet.device-token"
    let account: String

    public init(endpoint: CollectorEndpoint) {
        account = endpoint.base.absoluteString
    }

    private var item: [String: Any] {
        [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: Self.service,
         kSecAttrAccount as String: account, kSecUseDataProtectionKeychain as String: true]
    }

    public func token() -> String? {
        var query = item
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var found: CFTypeRef?
        guard SecItemCopyMatching(query as CFDictionary, &found) == errSecSuccess, let data = found as? Data else { return nil }
        return String(data: data, encoding: .utf8)
    }

    public func store(_ token: String) {
        SecItemDelete(item as CFDictionary)
        var attributes = item
        attributes[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        attributes[kSecValueData as String] = Data(token.utf8)
        SecItemAdd(attributes as CFDictionary, nil)
    }

    public func remove() {
        SecItemDelete(item as CFDictionary)
    }
}

/// What this install tells the collector about itself when it registers.
public struct DeviceIdentity: Equatable, Sendable {
    /// Made once per install and kept: the registration's key.
    public var deviceID: String
    public var name: String
    public var appBuild: String
    /// The coordination session (`ios-1a2b3c4d`), so a device in More → Devices is the one in the ledger.
    public var session: String
    /// `development` for a build signed for development (APNs sandbox), else `production`.
    public var environment: String

    public init(deviceID: String, name: String, appBuild: String, session: String, environment: String) {
        self.deviceID = deviceID
        self.name = name
        self.appBuild = appBuild
        self.session = session
        self.environment = environment
    }
}

public enum DeviceError: Error, Equatable, Sendable {
    /// This device is not registered with the collector (or its registration was removed there).
    case notRegistered
    /// The collector did not accept the operator's token (401): the forge rejects it, so what is
    /// kept on this device is no sign-in any more.
    case notSignedIn(String)
    /// Another login owns this device's registration (403): only they register it again, or revoke it.
    case ownedByAnother(String)
    /// The collector's own sentence for a refusal.
    case refused(String)
    case collector(CollectorError)

    /// As a sentence for the screen.
    public var words: String {
        switch self {
        case .notRegistered: "This device is not registered with the collector."
        case .notSignedIn(let said):
            "The collector did not accept the token kept on this device (\(said)). Sign out and sign in again under More, then turn notifications on."
        case .ownedByAnother(let said):
            "The collector says: \(said). To be told under your own login, register this install as a new device."
        case .refused(let said): said
        case .collector(.notServed): "This collector does not serve push registrations yet."
        case .collector(.unreachable(let reason)): "The collector cannot be reached. \(reason)"
        case .collector(.timedOut): "The collector did not answer in time."
        case .collector: "The collector did not answer."
        }
    }
}

/// This device's push registration with one collector: registering it (the operator's token, once),
/// then keeping its push token current, watching actions and removing itself with the device token.
public struct DeviceRegistrar: Sendable {
    public let client: ControlClient
    public let store: DeviceTokenStore
    public let identity: DeviceIdentity

    public init(client: ControlClient, store: DeviceTokenStore, identity: DeviceIdentity) {
        self.client = client
        self.store = store
        self.identity = identity
    }

    public var isRegistered: Bool { store.token() != nil }

    /// Registers the device, or registers it again, as the operator whose token this is.
    @discardableResult
    public func register(pushToken: String, operatorToken: String) async throws(DeviceError) -> PushDevice {
        let body: [String: JSONValue] = [
            "device_id": .string(identity.deviceID), "platform": "ios", "environment": .string(identity.environment),
            "push_token": .string(pushToken), "name": .string(identity.name), "app_build": .string(identity.appBuild),
            "session": .string(identity.session),
        ]
        let answer = try await send("/api/devices", body, authorization: "token " + operatorToken)
        guard let secret = answer.body?["device_token"]?.string, let device = Self.device(answer) else {
            throw .collector(.undecodable("device registration"))
        }
        store.store(secret)
        return device
    }

    /// Whether the collector's device list says this device's registration lapsed. When it does, the
    /// device token, which the collector now refuses, is forgotten: the device is not registered until
    /// its operator signs in and registers it again.
    public func lapsed(in list: DeviceList) -> Bool {
        guard list.devices.contains(where: { $0.deviceID == identity.deviceID && $0.lapsed }) else { return false }
        store.remove()
        return true
    }

    /// The push service gave this device a new token, or the app was updated.
    @discardableResult
    public func refresh(pushToken: String) async throws(DeviceError) -> PushDevice {
        let answer = try await own("push", ["push_token": .string(pushToken), "app_build": .string(identity.appBuild),
                                            "environment": .string(identity.environment)])
        guard let device = Self.device(answer) else { throw .collector(.undecodable("device")) }
        return device
    }

    /// Asks to be told when the action is confirmed or ends; `activityToken` is its Live Activity's
    /// push token, once ActivityKit has one. `watching: false` stops.
    public func watch(actionID: String, activityToken: String? = nil, watching: Bool = true) async throws(DeviceError) {
        var body: [String: JSONValue] = ["action_id": .string(actionID)]
        if let activityToken { body["activity_token"] = .string(activityToken) }
        if !watching { body["watch"] = false }
        _ = try await own("watch", body)
    }

    /// Removes this device's registration and forgets its token.
    public func unregister() async throws(DeviceError) {
        defer { store.remove() }
        _ = try await own("revoke", [:])
    }

    private func own(_ verb: String, _ body: [String: JSONValue]) async throws(DeviceError) -> ControlAnswer {
        guard let secret = store.token() else { throw .notRegistered }
        do {
            return try await send("/api/devices/\(identity.deviceID)/\(verb)", body, authorization: "Device " + secret)
        } catch .notRegistered {
            // The registration was removed at the collector (a sign-out, a revoke from another device).
            store.remove()
            throw .notRegistered
        }
    }

    private func send(_ path: String, _ body: [String: JSONValue], authorization: String) async throws(DeviceError) -> ControlAnswer {
        let answer: ControlAnswer
        do {
            answer = try await client.post(path, body: body, authorization: authorization)
        } catch {
            throw .collector(error)
        }
        if answer.status == 200 { return answer }
        let said = answer.body?["error"]?.string
        // The collector does not know this device's token, or its registration lapsed: it is no longer registered there.
        if answer.status == 401, authorization.hasPrefix("Device ") { throw .notRegistered }
        if answer.status == 401 { throw .notSignedIn(said ?? "it answered 401") }
        // How the collector starts its refusal of a device id another login registered.
        if answer.status == 403, let said, said.hasPrefix("this device is registered to ") { throw .ownedByAnother(said) }
        if answer.status == 404, answer.body?["error"]?.string == "not found" { throw .collector(.notServed) }
        throw .refused(answer.body?["error"]?.string ?? "The collector answered \(answer.status).")
    }

    private static func device(_ answer: ControlAnswer) -> PushDevice? {
        guard let body = answer.body?["device"], let data = try? JSONEncoder().encode(body) else { return nil }
        return try? JSONDecoder().decode(PushDevice.self, from: data)
    }
}
