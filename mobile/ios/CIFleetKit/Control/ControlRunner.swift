import Foundation
import Observation

/// Carries one control through `ControlMachine`: it asks the vault, sends, waits and retries as the
/// machine says, and holds the token only from the prompt to the answer.
@MainActor
@Observable
public final class ControlRunner {
    public typealias Sleep = @Sendable (Duration) async throws -> Void

    public let request: ControlRequest
    public private(set) var state: ControlState
    /// Every state it has been in, oldest first.
    public private(set) var history: [ControlState]

    private let client: ControlClient
    private let vault: TokenVault
    private let pending: PendingControlStore
    private let sleep: Sleep
    private let clock: @Sendable () -> Date
    private let reason: String
    @ObservationIgnored private var token: String?
    @ObservationIgnored private var firstSent: Date?
    @ObservationIgnored private var work: Task<Void, Never>?

    /// - Parameters:
    ///   - resuming: a control kept from an earlier run whose outcome is unknown.
    ///   - prompt: what the biometric prompt says: "Drain runner 61".
    public init(request: ControlRequest, client: ControlClient, vault: TokenVault, pending: PendingControlStore,
                resuming: PendingControl? = nil, prompt: String? = nil,
                clock: @escaping @Sendable () -> Date = Date.init,
                sleep: @escaping Sleep = { try await Task.sleep(for: $0) }) {
        self.request = request
        self.client = client
        self.vault = vault
        self.pending = pending
        self.sleep = sleep
        self.clock = clock
        reason = prompt ?? request.title
        firstSent = resuming?.sentAt
        let start: ControlState = resuming.map { .unknown(attempts: $0.attempts, .noAnswer) } ?? .confirming
        state = start
        history = [start]
    }

    /// The person's part: `.confirm` or `.cancel`.
    public func send(_ event: ControlEvent) {
        let before = work
        work = Task { [weak self] in
            await before?.value
            await self?.apply(event)
        }
    }

    /// Waits until nothing is in progress (tests).
    public func settle() async {
        while let current = work {
            await current.value
            if current == work { break }
        }
    }

    private func apply(_ event: ControlEvent) async {
        let step = ControlMachine.reduce(state, event)
        if step.state != state {
            state = step.state
            history.append(state)
        }
        for effect in step.effects {
            if let next = await perform(effect) { await apply(next) }
        }
    }

    private func perform(_ effect: ControlEffect) async -> ControlEvent? {
        switch effect {
        case .remember:
            firstSent = firstSent ?? clock()
            pending.put(PendingControl(request: request, sentAt: firstSent ?? clock(), attempts: 1))
            return nil
        case .forget:
            pending.remove(request.id)
            return nil
        case .releaseToken:
            token = nil
            return nil
        case .readToken:
            do {
                token = try await vault.read(reason: reason)
                return .tokenReleased
            } catch .empty {
                return .tokenMissing
            } catch .denied(let why) {
                return .tokenDenied(why)
            } catch {
                return .tokenDenied("The Keychain could not release the token.")
            }
        case .send(let attempt):
            guard let token else { return .connectionLost }
            if attempt > 1, let firstSent { pending.put(PendingControl(request: request, sentAt: firstSent, attempts: attempt)) }
            do {
                return .answered(try await client.send(request, token: token))
            } catch {
                return .connectionLost
            }
        case .retry(let seconds):
            do { try await sleep(.seconds(seconds)) } catch { return .cancel }
            return .retryDue
        case .identify:
            guard let token, let who = try? await client.whoami(token: token) else {
                return .identified(canWrite: nil, addressAllowed: nil)
            }
            return .identified(canWrite: who.canWrite, addressAllowed: who.addressAllowed)
        }
    }
}
