import Foundation
import LocalAuthentication
import Security

public enum VaultError: Error, Equatable, Sendable {
    /// No token is kept for this collector.
    case empty
    /// The person cancelled the prompt, or did not pass it.
    case denied(String)
    /// The device has no passcode, so nothing can guard a token and none is kept.
    case noPasscode
    /// The Keychain refused, with its status.
    case keychain(Int32)
}

/// Where the operator's token lives. Reading it is what asks for Face ID, Touch ID or the passcode:
/// there is no other way to the token and no setting that skips the prompt.
public protocol TokenVault: Sendable {
    /// Keeps the token, replacing any kept before. No prompt.
    func store(_ token: String) throws(VaultError)
    /// The token, after the person has shown they are present. `reason` is what the prompt says.
    func read(reason: String) async throws(VaultError) -> String
    /// Whether a token is kept, without reading it. No prompt.
    func holdsToken() -> Bool
    /// Drops the token. No prompt.
    func remove() throws(VaultError)
}

/// The token in the Keychain: a generic password for one collector, readable only on this device
/// while it has a passcode (`WhenPasscodeSetThisDeviceOnly`: never in a backup, never synced), behind
/// an access control that wants the person present for every read (`.userPresence`).
///
/// The item is named for the collector's origin, so a token validated against one collector is
/// never read for another.
public struct KeychainVault: TokenVault {
    static let service = "tv.plurx.cifleet.operator-token"
    let account: String

    public init(endpoint: CollectorEndpoint) {
        account = endpoint.base.absoluteString
    }

    private var item: [String: Any] {
        [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: Self.service,
         kSecAttrAccount as String: account, kSecUseDataProtectionKeychain as String: true]
    }

    public func store(_ token: String) throws(VaultError) {
        var failure: Unmanaged<CFError>?
        guard let access = SecAccessControlCreateWithFlags(nil, kSecAttrAccessibleWhenPasscodeSetThisDeviceOnly,
                                                           .userPresence, &failure) else {
            throw .keychain(errSecParam)
        }
        SecItemDelete(item as CFDictionary)
        var attributes = item
        attributes[kSecAttrAccessControl as String] = access
        attributes[kSecValueData as String] = Data(token.utf8)
        let status = SecItemAdd(attributes as CFDictionary, nil)
        // -25293 is what the Keychain answers when no passcode can guard the item.
        if status == errSecAuthFailed || status == errSecNotAvailable { throw .noPasscode }
        if status != errSecSuccess { throw .keychain(status) }
    }

    public func read(reason: String) async throws(VaultError) -> String {
        guard holdsToken() else { throw .empty }
        // The prompt is shown here, with this control's own sentence: Face ID or Touch ID, else the
        // passcode. It is the policy the item's access control asks for, so the context that passed
        // it is what the Keychain accepts for this one read, and the person is asked once.
        let context = LAContext()
        do {
            try await context.evaluatePolicy(.deviceOwnerAuthentication, localizedReason: reason)
        } catch {
            throw .denied((error as? LAError)?.code == .userCancel ? "The prompt was cancelled." : error.localizedDescription)
        }
        var query = item
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        query[kSecUseAuthenticationContext as String] = context
        var found: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &found)
        context.invalidate()
        switch status {
        case errSecSuccess:
            guard let data = found as? Data, let token = String(data: data, encoding: .utf8) else { throw .keychain(errSecDecode) }
            return token
        case errSecItemNotFound: throw .empty
        case errSecUserCanceled, errSecAuthFailed: throw .denied("The prompt was not passed.")
        default: throw .keychain(status)
        }
    }

    public func holdsToken() -> Bool {
        var query = item
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        // Asks whether the item is there and forbids the prompt: "needs the person" means it is.
        query[kSecUseAuthenticationUI as String] = kSecUseAuthenticationUIFail
        let status = SecItemCopyMatching(query as CFDictionary, nil)
        return status == errSecSuccess || status == errSecInteractionNotAllowed
    }

    public func remove() throws(VaultError) {
        let status = SecItemDelete(item as CFDictionary)
        if status != errSecSuccess && status != errSecItemNotFound { throw .keychain(status) }
    }
}
