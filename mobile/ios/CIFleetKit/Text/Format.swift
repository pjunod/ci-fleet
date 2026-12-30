import Foundation

/// How the screens write the quantities the collector sends: memory, clock times, short ids.
public enum Format {
    /// `64 GiB`, `6.8 GiB`: binary gigabytes, one decimal only when it says something.
    public static func gib(_ bytes: Int, unit: Bool = true) -> String {
        gib(Double(bytes) / 1_073_741_824, unit: unit)
    }

    /// The same from MiB, as the ledger and the scheduler count memory. Dividing, where multiplying
    /// up to bytes would trap on a number of MiB too large to be bytes in an `Int`.
    public static func gib(mib: Int, unit: Bool = true) -> String {
        gib(Double(mib) / 1024, unit: unit)
    }

    private static func gib(_ value: Double, unit: Bool) -> String {
        let rounded = (value * 10).rounded() / 10
        let text = rounded == rounded.rounded() || rounded >= 100 ? String(saturating(rounded.rounded())) : String(rounded)
        return unit ? text + " GiB" : text
    }

    /// `mem=32G` from a claim's need in MiB. A change intent needs no room and says nothing.
    public static func need(memoryMiB: Int?, cpus: Int?) -> String {
        var parts: [String] = []
        if let memoryMiB, memoryMiB > 0 { parts.append("mem=\(gib(mib: memoryMiB, unit: false))G") }
        if let cpus, cpus > 0 { parts.append("cpu=\(cpus)") }
        return parts.joined(separator: " ")
    }

    /// A share as a whole percent, `78%`; nil when there is no whole to take it of.
    public static func percent(_ part: Int, of whole: Int?) -> String? {
        guard let whole, whole > 0 else { return nil }
        return "\(saturating((Double(part) * 100 / Double(whole)).rounded()))%"
    }

    /// A whole number of the collector's as an `Int`, held at the ends as Kotlin's `toLong()` holds it:
    /// `Int(_: Double)` traps past them, and a count is the collector's to send, not the app's to trust.
    static func saturating(_ value: Double) -> Int {
        if value.isNaN { return 0 }
        if value >= 9_223_372_036_854_775_807 { return .max }
        if value <= -9_223_372_036_854_775_808 { return .min }
        return Int(value)
    }

    /// `09:14`, or `09:14:31` with seconds, in the device's time zone: the one place the device's
    /// clock setting is used, to say when something happened in the reader's own day.
    public static func clock(_ epoch: Int, seconds: Bool = false, zone: TimeZone = .current) -> String {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = zone
        let parts = calendar.dateComponents([.hour, .minute, .second], from: Date(timeIntervalSince1970: TimeInterval(epoch)))
        let text = String(format: "%02d:%02d", parts.hour ?? 0, parts.minute ?? 0)
        return seconds ? text + String(format: ":%02d", parts.second ?? 0) : text
    }

    /// `c-81d2`: a claim or intent as the ledger's own messages shorten it.
    public static func shortClaim(_ id: String) -> String { "c-" + id.prefix(4) }

    /// `a-52c9b7`: an action, as `/api/attention` shortens it (`short_id`).
    public static func shortAction(_ id: String) -> String { "a-" + id.prefix(6) }

    /// The start of a session's ID: eight characters, enough to tell sessions apart. A device's session
    /// leads with what it is (`android-301a18d9`, `ios-0a1b2c3d`, `console-…`), so its eight follow that
    /// word: cut at eight it would read `android-` for every Android device.
    public static func shortSession(_ session: String) -> String {
        guard let dash = session.firstIndex(of: "-") else { return String(session.prefix(8)) }
        let word = session[..<dash], rest = session[session.index(after: dash)...]
        // A run of hex digits is the start of an ID, not a word.
        guard !word.isEmpty, !rest.isEmpty, word.allSatisfy(\.isLetter), word.contains(where: { !"abcdef".contains($0) }) else {
            return String(session.prefix(8))
        }
        return word + "-" + rest.prefix(8)
    }

    /// `claude · 7f3a91c2`: who holds something, by harness and the start of its session.
    public static func holder(_ holder: Holder?) -> String {
        guard let holder else { return "unknown holder" }
        let session = shortSession(holder.session ?? "")
        return session.isEmpty ? (holder.harness ?? holder.login) : "\(holder.harness ?? holder.login) · \(session)"
    }

    /// `example/api` as `plurx`: a repository without its owner, where the row is short.
    public static func shortRepo(_ repo: String?) -> String {
        (repo ?? "").split(separator: "/").last.map(String.init) ?? ""
    }

    /// A runner's pool as the collector names pools: its labels without `self-hosted`.
    public static func pool(labels: [String]?) -> String {
        (labels ?? []).filter { $0 != "self-hosted" }.joined(separator: " · ")
    }
}
