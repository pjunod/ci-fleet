import Foundation

/// A control that was sent and has no answer yet, kept on the device so that closing the app does
/// not lose the fact that it may have been recorded.
public struct PendingControl: Codable, Equatable, Identifiable, Sendable {
    public var request: ControlRequest
    /// The device's clock when it was first sent.
    public var sentAt: Date
    public var attempts: Int

    public var id: String { request.id }
}

public protocol PendingControlStore: Sendable {
    func all() -> [PendingControl]
    func put(_ control: PendingControl)
    func remove(_ id: String)
}

/// The kept controls in the defaults database, per collector. A request holds no credential.
///
/// A change reads the list and writes it back, so every change is made under one lock: two controls
/// answered at the same moment (one in the sheet, one kept from earlier) cannot each write a list
/// without the other's change. The lock is the type's, since two stores can name the same list.
public struct DefaultsPendingStore: PendingControlStore, @unchecked Sendable {
    private static let lock = NSLock()
    let defaults: UserDefaults
    let key: String

    public init(endpoint: CollectorEndpoint, defaults: UserDefaults = .standard) {
        self.defaults = defaults
        key = "pendingControls." + endpoint.base.absoluteString
    }

    public func all() -> [PendingControl] {
        guard let data = defaults.data(forKey: key) else { return [] }
        return (try? JSONDecoder().decode([PendingControl].self, from: data)) ?? []
    }

    public func put(_ control: PendingControl) {
        change { $0.filter { $0.id != control.id } + [control] }
    }

    public func remove(_ id: String) {
        change { $0.filter { $0.id != id } }
    }

    private func change(_ next: ([PendingControl]) -> [PendingControl]) {
        Self.lock.withLock { defaults.set(try? JSONEncoder().encode(next(all())), forKey: key) }
    }
}
