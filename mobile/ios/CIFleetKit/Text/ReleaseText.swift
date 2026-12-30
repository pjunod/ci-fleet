import Foundation

/// The releases screens' words, as the console's Releases page writes them (ui/page-releases.js).
public enum ReleaseText {
    public static func platform(_ id: String) -> String {
        ["ios": "iPhone, iPad", "tvos": "Apple TV", "android": "Android"][id] ?? id
    }

    public static func platforms(_ ids: [String]) -> String {
        ids.map(platform).joined(separator: ", ")
    }

    public static func plural(_ count: Int, _ word: String) -> String {
        "\(count) \(word)\(count == 1 ? "" : "s")"
    }

    /// Who has a build, in a sentence; empty when the collector does not say.
    public static func testers(_ state: String?) -> String {
        ["external": "Internal and external testers",
         "review": "Internal testers; Apple is reviewing it for external testers",
         "approved": "Approved by Apple, going to external testers",
         "submitting": "Internal testers; being sent to Apple for external testers",
         "not_checked": "Uploaded. Apple has not been asked about this build yet.",
         "play_internal": "Play internal testers"][state ?? ""] ?? ""
    }

    /// `today 07:41`, `yesterday 21:26`, `3 Dec 10:00`: an instant in the reader's own day.
    public static func when(_ instant: Int?, now: Int, zone: TimeZone = .current) -> String {
        guard let instant else { return "–" }
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = zone
        let day = calendar.startOfDay(for: Date(timeIntervalSince1970: TimeInterval(instant)))
        let today = calendar.startOfDay(for: Date(timeIntervalSince1970: TimeInterval(now)))
        let word: String
        switch calendar.dateComponents([.day], from: day, to: today).day ?? 0 {
        case 0: word = "today"
        case 1: word = "yesterday"
        case -1: word = "tomorrow"
        default:
            let parts = calendar.dateComponents([.month, .day], from: day)
            let months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
            word = "\(parts.day ?? 0) \(months[(parts.month ?? 1) - 1])"
        }
        return "\(word) \(Format.clock(instant, zone: zone))"
    }
}

extension ReleasesView {
    /// The signing Mac as the screens say it.
    public struct SigningWords: Equatable, Sendable {
        public var word: String
        public var online: Bool
        /// The app it is building; nil when it is free or not reporting.
        public var busy: String?

        /// `Signing Mac online, free`.
        public var line: String {
            online ? word + (busy.map { ", building \($0)" } ?? ", free") : word
        }
    }

    public var signingWords: SigningWords {
        switch signing.state {
        case "online":
            let running = signing.lane?.first { $0.state == "running" }
            return SigningWords(word: "Signing Mac online", online: true, busy: running.map { $0.name ?? "an app" })
        case "silent":
            return SigningWords(word: "Signing Mac silent for \(Span.text(generated - (signing.seenAt ?? generated)))", online: false)
        default:
            return SigningWords(word: "Signing Mac not connected", online: false)
        }
    }

    /// The apps with something to show, each its own block.
    public var reporting: [ReleaseApp] { apps.filter { !$0.isSilent } }
    /// The apps with no record at all: one line at the end.
    public var notReporting: [ReleaseApp] { apps.filter(\.isSilent) }
}

extension ReleaseApp.Platform {
    public var stateWord: String {
        switch state {
        case "waiting": "\(waiting ?? 0) waiting"
        case "failed": "Build failed"
        case "current": "Up to date"
        default: "Unknown"
        }
    }
}

extension ReleaseApp {
    /// No upload record and nothing else to say about it.
    public var isSilent: Bool {
        platforms.allSatisfy { $0.build == nil } && failure == nil && request == nil && building == nil
            && (error ?? "").isEmpty && (waiting ?? []).isEmpty
    }

    public var isBuildable: Bool { buildable ?? false }
    /// A build would carry something: changes, or a platform's first upload.
    public var hasSomethingToBuild: Bool { !plan().platforms.isEmpty }
    /// Every platform has everything merged.
    public var isCurrent: Bool { platforms.allSatisfy { $0.build != nil && ($0.waiting ?? 0) == 0 && !$0.isUnsure } }
    public var hasWaiting: Bool { platforms.contains { ($0.waiting ?? 0) > 0 } }
    /// Some platform has an upload on record.
    public var isReported: Bool { platforms.contains { $0.build != nil } }

    /// `0.12.0 (2841, 2848)`: the newest upload's version with each platform's build.
    public var latestVersion: String? {
        let built = platforms.filter { $0.build != nil }
        guard let newest = built.max(by: { ($0.at ?? 0) < ($1.at ?? 0) }) else { return nil }
        var builds: [String] = []
        for platform in built {
            let number = String(platform.build ?? 0)
            if !builds.contains(number) { builds.append(number) }
        }
        let numbers = "(\(builds.joined(separator: ", ")))"
        let version = newest.version ?? ""
        return version.isEmpty ? numbers : "\(version) \(numbers)"
    }

    /// The build under way or asked for; nil when there is none.
    public func progress(zone: TimeZone = .current, now: Int) -> String? {
        if let request {
            switch request.state {
            case "queued": return "Build requested by \(request.actor ?? "someone")"
            case "running": return "Building since \(Format.clock(request.stateAt ?? now, zone: zone))"
            default: return "Run finished, waiting for the upload record"
            }
        }
        return building.map { "Building since \(Format.clock($0.started ?? $0.created ?? now, zone: zone))" }
    }

    /// When the next automatic build is, or that they are paused; nil where the app has no schedule.
    public func nextBuild(zone: TimeZone = .current) -> String? {
        switch pauses?["automatic"]?.state {
        case "paused": "Automatic builds paused"
        case "pausing": "Pausing automatic builds"
        default: nextAt.map { "Next \(Format.clock($0, zone: zone))" }
        }
    }
}
