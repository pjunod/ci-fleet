import Foundation
import Observation

/// A feed the poller can refresh without knowing what it reads.
@MainActor
public protocol PolledFeed: AnyObject, Sendable {
    /// What it reads, as a person would say it: "the fleet snapshot".
    var name: String { get }
    /// How many visible screens show it. A feed nobody watches is not polled.
    var watchers: Int { get set }
    var freshness: Freshness { get }
    var hasValue: Bool { get }
    func refresh() async
}

/// One collector read, kept current: the last value read, when, and how far to trust it.
///
/// What was read stays when a later poll fails, so a screen shows it dated and dimmed instead of
/// going blank; `freshness` says which of the two it is.
@MainActor
@Observable
public final class Feed<Value: Decodable & Sendable>: PolledFeed {
    public typealias Load = @Sendable () async throws(CollectorError) -> Reading<Value>

    public let name: String
    public private(set) var value: Value?
    public private(set) var freshness = Freshness()
    /// The collector's clock at the last answer, and the device's at that moment.
    public private(set) var answeredAt: (collector: Int, device: Date)?
    public private(set) var generated: Int?
    public private(set) var polls = 0
    @ObservationIgnored public var watchers = 0

    private let load: Load
    private let isFresh: @Sendable (Value) -> Bool
    private let clock: @Sendable () -> Date

    /// - Parameter isFresh: whether the value itself says the collector's view is current
    ///   (`fresh` on the attention view and the snapshot); a read that carries no such word is
    ///   as fresh as its answer.
    public init(name: String, clock: @escaping @Sendable () -> Date = Date.init,
                isFresh: @escaping @Sendable (Value) -> Bool = { _ in true }, load: @escaping Load) {
        self.name = name
        self.clock = clock
        self.isFresh = isFresh
        self.load = load
    }

    public var hasValue: Bool { value != nil }

    public func refresh() async {
        do {
            let reading = try await load()
            value = reading.value
            generated = reading.generated
            if let now = reading.now ?? reading.generated {
                answeredAt = (now, clock())
            }
            freshness.answered(fresh: isFresh(reading.value))
        } catch {
            freshness.failed(error, reading: name)
        }
        polls += 1
    }

    /// The collector's clock now: its last answer plus the time since, so no age depends on the
    /// device's idea of the time of day.
    public func collectorNow(at date: Date) -> Int? {
        answeredAt.map { $0.collector + max(0, Int(date.timeIntervalSince($0.device))) }
    }

    /// Seconds since the collector built what is shown.
    public func age(at date: Date) -> Int? {
        guard let now = collectorNow(at: date), let generated else { return nil }
        return max(0, now - generated)
    }

    /// Seconds since the collector last answered this device.
    public func sinceAnswer(at date: Date) -> Int? {
        answeredAt.map { max(0, Int(date.timeIntervalSince($0.device))) }
    }
}

/// The Now screen's state: the attention view.
public typealias AttentionModel = Feed<Attention>

extension Feed where Value == Attention {
    public convenience init(client: CollectorClient, actor: String? = nil,
                            clock: @escaping @Sendable () -> Date = Date.init) {
        self.init(name: "what needs you", clock: clock, isFresh: { $0.fresh ?? false }) { () async throws(CollectorError) in
            try await client.attention(actor: actor)
        }
    }
}
