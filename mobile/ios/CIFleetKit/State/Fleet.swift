import Foundation
import Observation

/// Every read the screens make from one collector, each kept as a `Feed`.
///
/// A feed is polled only while a visible screen watches it; the attention view is always watched,
/// because the tab counts and every screen's "is this current" line come from it. Detail reads
/// (one incident, one action's journal) are feeds too, made on first use and kept, so going back to
/// a screen shows what was last read at once.
@MainActor
@Observable
public final class Fleet {
    public let client: CollectorClient
    public let attention: Feed<Attention>
    @ObservationIgnored private var feeds: [String: any PolledFeed] = [:]
    @ObservationIgnored private let clock: @Sendable () -> Date

    public init(client: CollectorClient, actor: String? = nil, clock: @escaping @Sendable () -> Date = Date.init) {
        self.client = client
        self.clock = clock
        attention = Feed(client: client, actor: actor, clock: clock)
        attention.watchers = 1
    }

    public var snapshot: Feed<Snapshot> {
        feed("/api/snapshot", name: "the fleet snapshot", isFresh: { $0.fresh ?? false })
    }
    public var brief: Feed<Brief> { feed("/api/brief", name: "host room") }
    public var claims: Feed<ClaimsView> { feed("/api/claims", name: "claims") }
    public var intents: Feed<ClaimsView> { feed("/api/intents", name: "change intents") }
    public var controller: Feed<ControllerView> { feed("/api/controller", name: "the controller role") }
    public var inbox: Feed<ControllerInbox> { feed("/api/controller/inbox", name: "the controller inbox") }
    public var releases: Feed<ReleasesView> { feed("/api/releases", name: "releases") }
    public var operations: Feed<OperationsView> { feed("/api/operations", name: "Operations") }
    public var devices: Feed<DeviceList> { feed("/api/devices", name: "push devices") }

    public func incident(_ id: String) -> Feed<IncidentDetail> {
        feed("/api/incidents/" + id, name: "the incident")
    }

    public func action(_ id: String) -> Feed<ActionDetail> {
        feed("/api/actions/" + id, name: "the action")
    }

    public func journal(action id: String) -> Feed<JournalPage> {
        feed("/api/journal", query: [URLQueryItem(name: "action_id", value: id)], name: "the action journal")
    }

    /// The feed for one route, made on first use. The same path always gives the same feed.
    public func feed<Value: Decodable & Sendable>(_ path: String, query: [URLQueryItem] = [], name: String,
                                                   isFresh: @escaping @Sendable (Value) -> Bool = { _ in true })
        -> Feed<Value> {
        let key = path + "?" + query.map { "\($0.name)=\($0.value ?? "")" }.joined(separator: "&")
        if let held = feeds[key] as? Feed<Value> { return held }
        let client = client
        let made = Feed<Value>(name: name, clock: clock, isFresh: isFresh) { () async throws(CollectorError) in
            try await client.read(path, query: query)
        }
        feeds[key] = made
        return made
    }

    /// One poll: every feed a visible screen watches, at once.
    public func refreshWatched() async {
        let watched: [any PolledFeed] = [attention] + feeds.values.filter { $0.watchers > 0 }
        let reads = watched.map { feed in Task { @MainActor in await feed.refresh() } }
        for read in reads { await read.value }
    }
}
