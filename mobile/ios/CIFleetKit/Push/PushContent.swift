import Foundation

/// The notification categories ci-fleet-notifier names (`aps.category`, cifleet/notifier.py) and the
/// buttons each carries. A button only opens a screen: nothing is approved or sent from a
/// notification, so none of them needs the device unlocked for more than opening the app.
public enum PushCategory: String, CaseIterable, Sendable {
    /// An incident nothing is waiting on.
    case incident
    /// An incident holding jobs: the second button opens the job that has waited longest.
    case incidentWaiting = "incident_waiting"
    case request
    /// A watched action reached its end.
    case action
    /// Cleared items and anything with nowhere to lead.
    case notice

    public var identifier: String { "cifleet." + rawValue }

    public var actions: [PushAction] {
        switch self {
        case .incident: [.open("Open incident")]
        case .incidentWaiting: [.open("Open incident"), .why("Why waiting")]
        case .request: [.open("Open request")]
        case .action: [.open("Open action")]
        case .notice: []
        }
    }
}

public enum PushAction: Equatable, Sendable {
    case open(String)
    case why(String)

    public static let openIdentifier = "cifleet.open"
    public static let whyIdentifier = "cifleet.why"

    public var identifier: String {
        switch self {
        case .open: Self.openIdentifier
        case .why: Self.whyIdentifier
        }
    }

    public var title: String {
        switch self {
        case .open(let title), .why(let title): title
        }
    }
}

/// What a notification carries beside its words (`cifleet` in the payload): the attention item it is
/// about and where its buttons lead. No credential and no command is ever in a payload.
public struct PushPayload: Equatable, Sendable {
    public var id: String?
    public var kind: String?
    public var target: Attention.Target?
    public var why: Attention.Target?

    public init?(userInfo: [AnyHashable: Any]) {
        guard let body = userInfo["cifleet"] as? [String: Any] else { return nil }
        func place(_ key: String) -> Attention.Target? {
            guard let value = body[key] as? [String: Any], let route = value["route"] as? String,
                  let id = value["id"] as? String else { return nil }
            return Attention.Target(route: route, id: id)
        }
        id = body["id"] as? String
        kind = body["kind"] as? String
        target = place("target")
        why = place("why")
    }

    /// Where a tap lands. `action` is the button's identifier, or nil for the notification itself.
    /// A payload that leads nowhere this app knows opens Now.
    public func link(action: String? = nil) -> Deeplink {
        let chosen = action == PushAction.whyIdentifier ? (why ?? target) : target
        return chosen.flatMap(Deeplink.init(push:)) ?? Deeplink(destination: .now)
    }
}

extension Deeplink {
    public static let scheme = "cifleet"

    /// A push target (`items[].push.target` and `.why`) as a place in the app. An incident and an
    /// action open over Now, a waiting job over Jobs; a request is decided in Coordination.
    public init?(push target: Attention.Target) {
        switch target.route {
        case "job":
            guard let id = Int(target.id) else { return nil }
            self.init(destination: .jobs, path: [.job(id)])
        default:
            self.init(target: target, from: .now)
        }
    }

    /// `cifleet://now/action/<id>`: the link's text form behind the app's scheme.
    /// A link with a query names nothing this app opens: nothing is read from one, and dropping it
    /// would open a link the Android app refuses.
    public init?(url: URL) {
        guard url.scheme == Self.scheme, let host = url.host(), url.query() == nil else { return nil }
        let fragment = url.fragment().map { "#" + $0 } ?? ""
        self.init(host + url.path() + fragment)
    }

    /// The text form (`now/action/<id>`), which `init(_:)` reads back.
    public var text: String {
        let parts = path.map { route -> String in
            switch route {
            case .host(let name): "host/\(name)"
            case .job(let id): "job/\(id)"
            case .incident(let id): "incident/\(id)"
            case .action(let id): "action/\(id)"
            case .journal(let id): "journal/\(id)"
            case .list(let list): list.rawValue
            case .release(let id): "release/\(id)"
            case .notifications: "notifications"
            case .devices: "devices"
            }
        }
        return ([destination.rawValue] + parts).joined(separator: "/") + (segment.map { "#" + $0 } ?? "")
    }

    public var url: URL { URL(string: Self.scheme + "://" + text) ?? URL(string: Self.scheme + "://now")! }
}
