import Foundation

/// How far the screen can be trusted, from the outcomes of the polls.
///
/// A screen is never shown as healthy on silence: one missed poll is tolerated, the second marks
/// what is shown as stale, and a connection that cannot be made marks the collector unavailable
/// at once. What was last read stays visible, dated, in every state.
public struct Freshness: Equatable, Sendable {
    public enum Link: Equatable, Sendable {
        /// Nothing has answered yet.
        case connecting
        /// The last poll answered and the collector's own snapshot is fresh.
        case live
        /// The collector answers, but its snapshot is old or the forge is not answering it.
        case collectorStale
        /// This many polls in a row got no usable answer.
        case stale(missed: Int)
        /// No connection can be made.
        case unavailable(String)
    }

    public static let missesBeforeStale = 2

    public private(set) var link: Link = .connecting
    public private(set) var missed = 0

    public init() {}

    public var isLive: Bool { link == .live }

    public mutating func answered(fresh: Bool) {
        missed = 0
        link = fresh ? .live : .collectorStale
    }

    /// - Parameter reading: what was being read, for the sentence shown when the collector does not serve it.
    public mutating func failed(_ error: CollectorError, reading: String = "what needs you") {
        missed += 1
        switch error {
        case .unreachable(let reason):
            link = .unavailable(reason)
        case .notServed:
            link = .unavailable("This collector does not serve \(reading) yet.")
        case .timedOut, .status, .undecodable:
            if missed >= Self.missesBeforeStale {
                link = .stale(missed: missed)
            } else if case .unavailable = link {
                // It was unreachable and now only times out: still nothing to show as current.
                link = .stale(missed: missed)
            }
        }
    }
}
