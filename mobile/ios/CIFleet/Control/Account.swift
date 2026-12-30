import CIFleetKit
import SwiftUI

/// Who is signed in to one collector, and what a control needs to be sent: the vault that holds the
/// token, the client that sends it, the controls sent without an answer, and this install's name
/// in the coordination ledger. Reads need none of it.
@MainActor
@Observable
final class Account {
    let endpoint: CollectorEndpoint
    let client: ControlClient
    let vault: TokenVault
    let pending: PendingControlStore
    let device: DeviceSession
    /// Who the collector said the token is, when it was last asked. Kept so the screens can say who
    /// a control will be signed as without reading the token; it is no credential.
    private(set) var who: Operator?
    /// Controls sent with no answer, kept until the collector says what became of them.
    private(set) var unanswered: [PendingControl]

    private let defaults: UserDefaults
    private var whoKey: String { "operator." + endpoint.base.absoluteString }

    init(endpoint: CollectorEndpoint, defaults: UserDefaults = .standard) {
        self.endpoint = endpoint
        self.defaults = defaults
        client = ControlClient(endpoint: endpoint)
        vault = KeychainVault(endpoint: endpoint)
        pending = DefaultsPendingStore(endpoint: endpoint, defaults: defaults)
        if let kept = defaults.string(forKey: "deviceSession") {
            device = DeviceSession(session: kept)
        } else {
            device = .new()
            defaults.set(device.session, forKey: "deviceSession")
        }
        unanswered = pending.all()
        // The remembered name is shown only while the token it names is still kept.
        if vault.holdsToken(), let data = defaults.data(forKey: "operator." + endpoint.base.absoluteString) {
            who = try? JSONDecoder().decode(Operator.self, from: data)
        }
    }

    /// Asks the collector who the token is and, when it is someone, keeps it. Returns what went
    /// wrong, as a sentence, or nil.
    func signIn(token: String) async -> String? {
        let token = token.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !token.isEmpty else { return "Paste a Forgejo token." }
        guard ControlClient.isToken(token) else {
            return "That is not a token: it has a space, a line break or a character outside ASCII in it."
        }
        let answer: Operator
        do {
            answer = try await client.whoami(token: token)
        } catch .status(401) {
            return "The forge rejected that token."
        } catch .unreachable(let reason) {
            return "The collector cannot be reached. \(reason)"
        } catch {
            return "The collector did not answer the sign-in."
        }
        do {
            try vault.store(token)
        } catch .noPasscode {
            return "This device has no passcode, so nothing can guard a token. Set one, then sign in."
        } catch {
            return "The Keychain did not keep the token."
        }
        remember(answer)
        return nil
    }

    /// Signs out (`ControlClient.signOut(vault:registrar:)`): this device's push registration is
    /// removed at the collector first, with its own token; when the person passes the prompt, the
    /// collector is told to forget the operator's token too, and otherwise its cache of it lapses on
    /// its own within five minutes. Both tokens are dropped from this device either way.
    func signOut(registrar: DeviceRegistrar) async -> SignedOut {
        let out = await client.signOut(vault: vault, registrar: registrar)
        remember(nil)
        return out
    }

    func refreshUnanswered() {
        unanswered = pending.all()
    }

    private func remember(_ answer: Operator?) {
        who = answer
        defaults.set(answer.flatMap { try? JSONEncoder().encode($0) }, forKey: whoKey)
    }

    /// "operator · 127.0.0.1": the login and the address the collector saw it at.
    var signedAs: String? {
        who.map { [$0.login, $0.address ?? ""].filter { !$0.isEmpty }.joined(separator: " · ") }
    }
}
