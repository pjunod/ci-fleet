import Foundation

/// Durations as the collector's sentences write them (`cifleet/attention.py` `span`):
/// `4 s`, `14 min`, `2 min 12 s` when precise, `1 h 12 min`.
public enum Span {
    public static func text(_ seconds: Int, precise: Bool = false) -> String {
        let seconds = max(0, seconds)
        if seconds < 60 { return "\(seconds) s" }
        let minutes = seconds / 60, rest = seconds % 60
        if minutes < 60 { return precise && rest != 0 ? "\(minutes) min \(rest) s" : "\(minutes) min" }
        let hours = minutes / 60, left = minutes % 60
        return left != 0 ? "\(hours) h \(left) min" : "\(hours) h"
    }
}
