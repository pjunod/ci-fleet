import Foundation

/// The Capacity screen's host matrix (png/IPadCapacity.png): one row per lane, one column per host,
/// each cell what that host offers the lane and how much of it is busy.
///
/// It is a reading of the snapshot's pools and runners with the scaler's status for the cloud
/// column. A cell is one eligible host, not extra capacity: the same runner counts in every lane
/// whose labels it carries.
public struct CapacityMatrix: Equatable, Sendable {
    /// What a cell's mark says, in the order the worse reading wins.
    public enum CellState: String, Equatable, Sendable, CaseIterable {
        /// The host's agent is silent: what its runners are doing is not known.
        case notObserved
        case drainRequested
        case drained
        case offline
        case busy
        case idle
    }

    public struct Cell: Equatable, Sendable {
        public var busy: Int
        public var slots: Int
        public var state: CellState

        /// "1/2", and "?" where the host is not observed.
        public var text: String { state == .notObserved ? "?" : "\(busy)/\(slots)" }
    }

    public struct Column: Equatable, Identifiable, Sendable {
        /// The host's collector name.
        public var id: String
        public var title: String
        public var cloud: Bool
    }

    /// How many physical hosts stand behind a lane, as `/api/capacity` knows them.
    public enum Independence: Equatable, Sendable {
        /// Every known host has a qualified runner online.
        case all(Int)
        /// Fewer online than known: "0 of 1".
        case partly(online: Int, known: Int)
        /// Known, but the observation is not current.
        case stale(Int)
        /// The collector cannot name the hosts behind the lane's registrations.
        case unknown
    }

    public struct Row: Equatable, Identifiable, Sendable {
        /// The pool's name: "ci-nonvoter-store".
        public var id: String
        public var pool: Snapshot.Pool
        /// By column ID; a host that offers the lane nothing has no cell.
        public var cells: [String: Cell]
        public var independence: Independence?
    }

    public var columns: [Column]
    public var rows: [Row]

    /// - Parameter agentStale: seconds after which a silent agent's host is not observed (the collector's 60).
    public init(snapshot: Snapshot, overflow: OverflowStatus?, capacity: CapacityView?, agentStale: Int = 60) {
        // Hosts by name, the scaler's last.
        let hosts = snapshot.hosts.sorted { ($0.cloud == true ? 1 : 0, $0.name) < ($1.cloud == true ? 1 : 0, $1.name) }
        columns = hosts.map { Column(id: $0.name, title: $0.cloud == true ? $0.name.uppercased() : $0.name, cloud: $0.cloud == true) }
        let runners = Dictionary(snapshot.runners.map { ($0.name, $0) }, uniquingKeysWith: { first, _ in first })
        // The lanes with the most runners first, then by name: an order that does not move as jobs come and go.
        let pools = snapshot.pools.sorted { (-($0.registered ?? 0), $0.name) < (-($1.registered ?? 0), $1.name) }
        rows = pools.map { pool in
            let lane = Set(pool.labels ?? []).subtracting(["self-hosted"])
            var cells: [String: Cell] = [:]
            for host in hosts {
                if host.cloud == true {
                    cells[host.name] = Self.cloud(lane: lane, overflow: overflow)
                    continue
                }
                let here = (pool.runners ?? []).compactMap { runners[$0] }.filter { $0.alias == (host.alias ?? host.name) }
                guard !here.isEmpty else { continue }
                let observed = host.agentAge.map { $0 <= agentStale } ?? false
                let state: CellState = !observed ? .notObserved
                    : here.contains { $0.draining == true } ? .drainRequested
                    : here.contains { $0.paused == true } ? .drained
                    : here.contains { $0.online != true } ? .offline
                    : here.contains { ($0.busy ?? 0) > 0 } ? .busy : .idle
                cells[host.name] = Cell(busy: here.reduce(0) { $0 + ($1.busy ?? 0) },
                                        slots: here.reduce(0) { $0 + ($1.capacity ?? 1) }, state: state)
            }
            let item = capacity?.items.first { Set($0.labels ?? []).subtracting(["self-hosted"]) == lane }
            return Row(id: pool.name, pool: pool, cells: cells, independence: item.map(Self.independence))
        }
    }

    /// The scaler's VMs for the lanes its pools carry: busy VMs of the most it may run.
    private static func cloud(lane: Set<String>, overflow: OverflowStatus?) -> Cell? {
        guard let overflow, overflow.live == true else { return nil }
        let pools = (overflow.pools ?? []).filter { !lane.isDisjoint(with: $0.labels ?? []) }
        guard !pools.isEmpty else { return nil }
        let names = Set(pools.map(\.name))
        let busy = (overflow.vms ?? []).filter { names.contains($0.pool ?? "") && $0.state == "busy" }.count
        return Cell(busy: busy, slots: pools.compactMap(\.maxVMs).reduce(0, +), state: busy > 0 ? .busy : .idle)
    }

    private static func independence(_ item: CapacityView.Item) -> Independence {
        guard let known = item.knownPhysicalHosts, known > 0 else { return .unknown }
        if item.current == false { return .stale(known) }
        let online = item.qualifiedOnlinePhysicalHosts ?? 0
        return online >= known ? .all(known) : .partly(online: online, known: known)
    }
}

extension CapacityView {
    /// One host's last 24 hours of slot use, oldest first, for the bars under the matrix.
    public struct Utilisation: Equatable, Sendable {
        /// 24 shares of the host's slots that were busy, 0...1; nil where nothing was sampled or
        /// the host offered no slot that hour.
        public var hours: [Double?]
        /// Hours in which every slot was busy for every sampled minute.
        public var full: [Bool]
        /// The first hour's start.
        public var from: Int

        public var hoursAtCapacity: Int { full.filter { $0 }.count }
    }

    /// - Parameter now: the collector's clock; the last bar is the hour it is in.
    public func utilisation(host: String, now: Int) -> Utilisation? {
        guard let samples = hostHours?[host] else { return nil }
        let last = now - now % 3600, from = last - 23 * 3600
        var hours = [Double?](repeating: nil, count: 24), full = [Bool](repeating: false, count: 24)
        for sample in samples {
            let index = (sample.hour - from) / 3600
            guard (sample.hour - from) % 3600 == 0, hours.indices.contains(index) else { continue }
            hours[index] = sample.busy
            full[index] = (sample.sampledMinutes ?? 0) > 0 && sample.fullMinutes == sample.sampledMinutes
        }
        return Utilisation(hours: hours, full: full, from: from)
    }
}
