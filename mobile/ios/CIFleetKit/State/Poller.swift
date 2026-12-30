import Foundation

/// Runs `tick` every `interval` while visible, and not at all while hidden.
///
/// The app is visible when its scene is active; a hidden app makes no requests. Becoming visible
/// polls at once, so a screen opened after an hour does not show an hour-old view for five seconds.
@MainActor
public final class Poller {
    public typealias Sleep = @Sendable (Duration) async throws -> Void

    public let interval: Duration
    private let sleep: Sleep
    private let tick: @MainActor () async -> Void
    private var task: Task<Void, Never>?

    public init(interval: Duration = .seconds(5),
                sleep: @escaping Sleep = { try await Task.sleep(for: $0) },
                tick: @escaping @MainActor () async -> Void) {
        self.interval = interval
        self.sleep = sleep
        self.tick = tick
    }

    public var isRunning: Bool { task != nil }

    public func setVisible(_ visible: Bool) {
        if visible, task == nil {
            task = Task { [interval, sleep, tick] in
                while !Task.isCancelled {
                    await tick()
                    do { try await sleep(interval) } catch { return }
                }
            }
        } else if !visible {
            task?.cancel()
            task = nil
        }
    }
}
