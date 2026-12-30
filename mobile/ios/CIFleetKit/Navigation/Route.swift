import Foundation

/// The five destinations, in the renderings' order.
public enum Destination: String, CaseIterable, Identifiable, Sendable {
    case now, fleet, jobs, coordination, more

    public var id: String { rawValue }

    public var title: String {
        switch self {
        case .now: "Now"
        case .fleet: "Fleet"
        case .jobs: "Jobs"
        case .coordination: "Coordination"
        case .more: "More"
        }
    }
}

/// A screen pushed onto a destination's stack.
public enum Route: Hashable, Sendable {
    /// A host, by its collector name.
    case host(String)
    /// A waiting job: why it waits.
    case job(Int)
    case incident(String)
    /// One control as it stands: its state, what is known, how to undo it.
    case action(String)
    /// One control's full journal.
    case journal(String)
    /// One of More's lists.
    case list(MoreList)
    /// One app's test builds, by the app's id in `/api/releases`.
    case release(String)
    /// More → Notifications: this device's push, and whether push is delivering.
    case notifications
    /// More → Devices: every device registered for push.
    case devices
}

/// The read lists under More.
public enum MoreList: String, CaseIterable, Identifiable, Sendable {
    case capacity, prs, releases, operations, lane, scheduler, failures, catalog

    public var id: String { rawValue }

    public var title: String {
        switch self {
        case .capacity: "Capacity"
        case .prs: "Pull requests"
        case .releases: "Releases"
        case .operations: "Operations"
        case .lane: "Lane"
        case .scheduler: "Scheduler"
        case .failures: "Failures"
        case .catalog: "Catalog"
        }
    }
}

/// Where a link lands: a destination, the screens pushed on it, and the segment its root shows.
///
/// The text form is a path, `fleet/host/host2`, `now/incident/<id>`, `now/action/<id>`, `jobs/job/81`, `more/capacity`,
/// with an optional `#segment` for the root (`fleet#runners`). A notification's target
/// (`/api/attention` `items[].target`) maps to the same value, so a tap, a push and a launch
/// argument all open a screen one way. A link that does not parse opens nothing.
///
/// A link comes from outside the app (another app, a notification's payload), and what it names is
/// then asked of the collector by path (`/api/actions/<id>`). So an id in a link is letters, digits,
/// `.`, `_` and `-` only and never holds `..` (`isID`): nothing in it can add a path segment, a query
/// or an escape, and a link that carries anything else opens nothing.
public struct Deeplink: Equatable, Sendable {
    public var destination: Destination
    public var path: [Route]
    public var segment: String?

    public init(destination: Destination, path: [Route] = [], segment: String? = nil) {
        self.destination = destination
        self.path = path
        self.segment = segment
    }

    public init?(_ text: String) {
        let halves = text.split(separator: "#", maxSplits: 1, omittingEmptySubsequences: false).map(String.init)
        var parts = halves[0].split(separator: "/").map(String.init)
        guard !parts.isEmpty, let destination = Destination(rawValue: parts.removeFirst()) else { return nil }
        var path: [Route] = []
        while !parts.isEmpty {
            let word = parts.removeFirst()
            if destination == .more, path.isEmpty, let list = MoreList(rawValue: word) {
                path.append(.list(list))
                continue
            }
            if destination == .more, path.isEmpty, word == "notifications" || word == "devices" {
                path.append(word == "devices" ? .devices : .notifications)
                continue
            }
            guard !parts.isEmpty else { return nil }
            let value = parts.removeFirst()
            guard Self.isID(value) else { return nil }
            switch word {
            case "host": path.append(.host(value))
            case "release": path.append(.release(value))
            case "incident": path.append(.incident(value))
            case "action": path.append(.action(value))
            case "journal": path.append(.journal(value))
            case "job":
                guard let id = Int(value) else { return nil }
                path.append(.job(id))
            default: return nil
            }
        }
        self.init(destination: destination, path: path,
                  segment: halves.count == 2 && !halves[1].isEmpty ? halves[1] : nil)
    }

    /// Whether a link may carry this id: 1 to 128 letters, digits, `.`, `_` or `-`, without `..`.
    public static func isID(_ value: String) -> Bool {
        let allowed = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-"
        return (1...128).contains(value.count) && !value.contains("..") && value.allSatisfy(allowed.contains)
    }

    /// Where an attention item's chevron leads, pushed on the destination it was tapped in.
    /// A request is decided in Coordination, where its conflicts are shown live.
    public init?(target: Attention.Target, from destination: Destination) {
        guard Self.isID(target.id) else { return nil }
        switch target.route {
        case "incident": self.init(destination: destination, path: [.incident(target.id)])
        case "request": self.init(destination: .coordination)
        case "action": self.init(destination: destination, path: [.action(target.id)])
        case "host": self.init(destination: destination, path: [.host(target.id)])
        case "notifications": self.init(destination: .more, path: [.notifications])
        default: return nil
        }
    }
}

/// The iPad sidebar's entries (png/IPadFleet.png): the destinations, with Capacity, pull requests, Releases and
/// Operations promoted beside them and the rest of More's lists under their own heading.
///
/// A place is not a second kind of navigation: each is a destination, or one of More's lists, so a
/// link opens the same screen on a phone and on an iPad.
public enum Place: String, CaseIterable, Identifiable, Sendable {
    case now, fleet, capacity, jobs, prs, releases, operations, coordination
    case lane, scheduler, failures, catalog

    public var id: String { rawValue }

    /// The entries above the "More" heading.
    public static let primary: [Place] = [.now, .fleet, .capacity, .jobs, .prs, .releases, .operations, .coordination]
    public static let more: [Place] = [.lane, .scheduler, .failures, .catalog]

    public var destination: Destination {
        switch self {
        case .now: .now
        case .fleet: .fleet
        case .jobs: .jobs
        case .coordination: .coordination
        default: .more
        }
    }

    /// The list under More this place shows; nil for a destination of its own.
    public var list: MoreList? {
        switch self {
        case .capacity: .capacity
        case .prs: .prs
        case .releases: .releases
        case .operations: .operations
        case .lane: .lane
        case .scheduler: .scheduler
        case .failures: .failures
        case .catalog: .catalog
        default: nil
        }
    }

    public var title: String {
        switch self {
        case .prs: "PRs"
        case .catalog: "Catalog and policy"
        default: list?.title ?? destination.title
        }
    }

    /// Where the place opens.
    public var link: Deeplink {
        Deeplink(destination: destination, path: list.map { [.list($0)] } ?? [])
    }

    /// The place a destination and what is pushed on it belong to; nil for More's own root
    /// (the collector's address and the account), which the sidebar's foot opens.
    public init?(destination: Destination, path: [Route]) {
        switch destination {
        case .now: self = .now
        case .fleet: self = .fleet
        case .jobs: self = .jobs
        case .coordination: self = .coordination
        case .more:
            guard case .list(let list)? = path.first, let place = Place.allCases.first(where: { $0.list == list }) else { return nil }
            self = place
        }
    }

    /// What the sidebar counts beside the place: things waiting for a person, from `/api/attention`.
    public func count(_ counts: Attention.Counts?) -> Int? {
        switch self {
        case .now: counts?.attention
        case .jobs: counts?.jobsWaiting
        case .operations: counts?.incidents
        case .coordination: counts?.requests
        default: nil
        }
    }
}
