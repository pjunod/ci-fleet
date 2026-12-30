import CIFleetKit
import SwiftUI

/// Capacity on an iPad (png/IPadCapacity.png): which host offers which lane and how busy it is, each
/// host's last day of slot use, and beside them the chosen lane and the overflow pool.
struct PadCapacityView: View {
    enum Segment: String, CaseIterable {
        case matrix, pools, overflow, planner

        var title: String {
            switch self {
            case .matrix: "Host matrix"
            case .pools: "Pools"
            case .overflow: "Overflow"
            case .planner: "Planner"
            }
        }
    }

    @Environment(Navigator.self) private var navigator
    @Environment(Fleet.self) private var fleet: Fleet?
    /// Brings the sidebar back while it is put away; the mark sits above the title, as rendered.
    var reveal: (() -> Void)?
    /// The lane the panel describes; until one is chosen, the one that most needs a look.
    @State private var chosen: String?
    @State private var segment = Segment.matrix

    var body: some View {
        HStack(alignment: .top, spacing: 0) {
            FleetScreen(needs: { [$0.snapshot, $0.capacity, $0.overflow, $0.operations, $0.supervisor] }) { fleet, clock in
                head(fleet, clock)
                let snapshot = fleet.snapshot.value, capacity = fleet.capacity.value
                switch segment {
                case .matrix:
                    if let snapshot {
                        let matrix = CapacityMatrix(snapshot: snapshot, overflow: fleet.overflow.value, capacity: capacity)
                        MatrixTable(matrix: matrix, chosen: lane(matrix), marked: marked) { chosen = $0 }
                        if let capacity, let now = clock.now {
                            UtilisationRows(capacity: capacity, columns: matrix.columns, now: now)
                        }
                    }
                case .pools:
                    if let capacity { CapacitySections.totals(capacity) }
                    if let snapshot { CapacitySections.pools(snapshot.pools) }
                case .overflow:
                    if let overflow = fleet.overflow.value { CapacitySections.overflow(overflow, clock) }
                case .planner:
                    if let capacity { CapacitySections.selectors(capacity) }
                }
            }
            Rectangle().fill(Palette.rule).frame(width: 1).ignoresSafeArea().accessibilityHidden(true)
            panel.frame(width: PadMetrics.panel)
        }
    }

    /// The host open in Fleet is the column picked out here.
    private var marked: String? {
        if case .host(let name)? = navigator.paths[.fleet]?.first { return name }
        return nil
    }

    /// The chosen lane, else the first with no runner online, else the first.
    private func lane(_ matrix: CapacityMatrix) -> String? {
        if let chosen, matrix.rows.contains(where: { $0.id == chosen }) { return chosen }
        return (matrix.rows.first { ($0.pool.registered ?? 0) > 0 && $0.pool.online == 0 } ?? matrix.rows.first)?.id
    }

    // MARK: - Head

    @ViewBuilder
    private func head(_ fleet: Fleet, _ clock: Clock) -> some View {
        Group {
            if let reveal {
                SidebarToggle(action: reveal).padding(.leading, 8)
            } else {
                Color.clear
            }
        }
        .frame(height: 44, alignment: .leading)
        .padding(.top, 2)
        HStack(alignment: .bottom, spacing: 16) {
            VStack(alignment: .leading, spacing: 6) {
                Text("Capacity").fleetFont(.screenTitle, weight: .bold).accessibilityAddTraits(.isHeader)
                Text(evidence(fleet, clock)).fleetFont(.caption).foregroundStyle(Palette.secondary)
                    .accessibilityIdentifier("capacity.evidence")
            }
            Spacer(minLength: 12)
            SegmentBar(options: Segment.allCases.map { ($0, $0.title) }, selection: $segment)
                .frame(width: 330)
                .padding(.horizontal, -16)
        }
        .padding(.horizontal, 20)
        .padding(.bottom, 10)
    }

    /// "Evidence committed 6 s ago · workstation stale"
    private func evidence(_ fleet: Fleet, _ clock: Clock) -> String {
        guard let operations = fleet.operations.value else { return "Operations has not been read." }
        let stale = (operations.sources ?? [:]).filter { $0.key.hasPrefix("agent:") && $0.value.quality == "stale" }
            .map { String($0.key.dropFirst(6)) }.sorted()
        return (["Evidence committed \(clock.since(operations.committedAt)) ago"] + stale.map { "\($0) stale" })
            .joined(separator: " · ")
    }

    // MARK: - Panel

    @ViewBuilder
    private var panel: some View {
        if let fleet {
            TimelineView(.periodic(from: .now, by: 1)) { timeline in
                let clock = Clock(date: timeline.date, now: fleet.attention.collectorNow(at: timeline.date))
                ScrollView {
                    VStack(alignment: .leading, spacing: 0) {
                        if let snapshot = fleet.snapshot.value {
                            let matrix = CapacityMatrix(snapshot: snapshot, overflow: fleet.overflow.value, capacity: fleet.capacity.value)
                            if let row = matrix.rows.first(where: { $0.id == lane(matrix) }) {
                                LanePanel(row: row, snapshot: snapshot, item: fleet.attention.value?.items.first { $0.pool == row.id },
                                          policy: fleet.supervisor.value?.policy?.mode, clock: clock) { segment = .planner }
                            }
                        }
                        if let overflow = fleet.overflow.value {
                            OverflowPanel(status: overflow, clock: clock)
                        }
                    }
                    .opacity(fleet.attention.freshness.isLive ? 1 : 0.55)
                }
                .scrollBounceBehavior(.basedOnSize)
            }
            .background(Palette.bar.ignoresSafeArea())
        }
    }
}

// MARK: - Matrix

private extension CapacityMatrix.CellState {
    var glyph: Glyph {
        switch self {
        case .notObserved: .triangle
        case .drainRequested: .dashedRing
        case .drained: .pause
        case .offline: .diamond
        case .busy: .dot
        case .idle: .ring
        }
    }

    var tone: Tone {
        switch self {
        case .notObserved, .offline: .orange
        case .drainRequested: .violet
        case .drained: .neutral
        case .busy, .idle: .blue
        }
    }

    var word: String {
        switch self {
        case .notObserved: "not observed"
        case .drainRequested: "drain requested"
        case .drained: "drained"
        case .offline: "offline"
        case .busy: "busy"
        case .idle: "online, idle"
        }
    }
}

private struct MatrixTable: View {
    let matrix: CapacityMatrix
    let chosen: String?
    /// The host column picked out.
    let marked: String?
    let choose: (String) -> Void

    private let cell: CGFloat = 76
    private let last: CGFloat = 104

    var body: some View {
        HStack(alignment: .bottom, spacing: 0) {
            Text("LANE").fleetFont(.caption, weight: .semibold).tracking(0.78).foregroundStyle(Palette.tertiary)
                .frame(maxWidth: .infinity, alignment: .leading)
            ForEach(matrix.columns) { column in
                Text(column.title).fleetFont(.caption, weight: column.id == marked ? .bold : .regular, mono: true)
                    .foregroundStyle(column.id == marked ? Palette.blueText : Palette.text)
                    .lineLimit(1).minimumScaleFactor(0.8)
                    .frame(width: cell)
            }
            Text("Independent\nhosts").fleetFont(.legend).foregroundStyle(Palette.tertiary).multilineTextAlignment(.trailing)
                .frame(width: last, alignment: .trailing)
        }
        .padding(.horizontal, 20)
        .padding(.top, 10)
        .padding(.bottom, 8)
        Hairline()
        if matrix.rows.isEmpty { EmptyRow(text: "No runner pool is configured.", glyph: .ring, tone: .neutral) }
        ForEach(matrix.rows) { row in
            Button {
                choose(row.id)
            } label: {
                HStack(spacing: 0) {
                    Text(row.id).fleetFont(.link, mono: true).lineLimit(1).minimumScaleFactor(0.75)
                        .frame(maxWidth: .infinity, alignment: .leading)
                    ForEach(matrix.columns) { column in
                        cellView(row.cells[column.id]).frame(width: cell)
                    }
                    independence(row.independence).frame(width: last, alignment: .trailing)
                }
                .padding(.horizontal, 20)
                .frame(height: 48)
                .background(row.id == chosen ? Palette.tonal.opacity(0.55) : .clear)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityElement(children: .combine)
            .accessibilityAddTraits(row.id == chosen ? [.isButton, .isSelected] : .isButton)
            .accessibilityIdentifier("capacity.lane.\(row.id)")
            Hairline()
        }
        legend
    }

    @ViewBuilder
    private func cellView(_ cell: CapacityMatrix.Cell?) -> some View {
        if let cell {
            VStack(spacing: 4) {
                GlyphMark(glyph: cell.state.glyph, tone: cell.state.tone, size: 12)
                Text(cell.text).fleetFont(.legend, mono: true).foregroundStyle(cell.state.tone.text)
            }
            .accessibilityElement(children: .ignore)
            .accessibilityLabel(cell.state == .notObserved ? "not observed"
                : "\(cell.busy) of \(cell.slots) busy, \(cell.state.word)")
        } else {
            Text("–").fleetFont(.legend).foregroundStyle(Palette.tertiary).accessibilityLabel("none")
        }
    }

    @ViewBuilder
    private func independence(_ value: CapacityMatrix.Independence?) -> some View {
        switch value {
        case .all(let hosts): StateWord(glyph: .ring, tone: .blue, text: "\(hosts)")
        case .partly(let online, let known): StateWord(glyph: .diamond, tone: .orange, text: "\(online) of \(known)")
        case .stale(let hosts): StateWord(glyph: .triangle, tone: .orange, text: "\(hosts), stale")
        case .unknown: StateWord(glyph: .triangle, tone: .orange, text: "not known")
        case nil: Text("–").fleetFont(.legend).foregroundStyle(Palette.tertiary)
        }
    }

    @ViewBuilder
    private var legend: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 18) {
                ForEach([CapacityMatrix.CellState.busy, .idle, .drained, .drainRequested, .offline, .notObserved], id: \.self) { state in
                    HStack(spacing: 6) {
                        GlyphMark(glyph: state.glyph, tone: state.tone, size: 10)
                        Text(state.word).fleetFont(.legend).foregroundStyle(state.tone.text)
                    }
                    .fixedSize()
                }
            }
            Text("Cells read busy / slots. A cell is one eligible host, not extra capacity.")
                .fleetFont(.legend).foregroundStyle(Palette.secondary)
        }
        .padding(.horizontal, 20)
        .padding(.vertical, 12)
        .accessibilityElement(children: .combine)
        Hairline()
    }
}

// MARK: - Utilisation

/// Each host's share of slots busy, hour by hour over the last day.
private struct UtilisationRows: View {
    let capacity: CapacityView
    let columns: [CapacityMatrix.Column]
    let now: Int

    var body: some View {
        HStack(alignment: .firstTextBaseline) {
            Text("SLOT UTILISATION, LAST 24 H").fleetFont(.caption, weight: .semibold).tracking(0.78)
                .foregroundStyle(Palette.tertiary).accessibilityAddTraits(.isHeader)
            Spacer()
            Text("orange = every slot busy that hour").fleetFont(.caption).foregroundStyle(Palette.tertiary)
        }
        .padding(.horizontal, 20)
        .padding(.top, 20)
        .padding(.bottom, 8)
        Hairline()
        if capacity.hostHours == nil {
            EmptyRow(text: "This collector does not serve per-host slot use yet.", glyph: .ring, tone: .neutral)
        }
        ForEach(columns) { column in
            if let use = capacity.utilisation(host: column.id, now: now) {
                HStack(spacing: 12) {
                    Text(column.title).fleetFont(.caption, mono: true).frame(width: 66, alignment: .leading)
                    Bars(use: use).frame(height: 24)
                    Text(use.hoursAtCapacity == 0 ? "never full" : "\(use.hoursAtCapacity) h at capacity")
                        .fleetFont(.legend).foregroundStyle(Palette.secondary).frame(width: 104, alignment: .trailing)
                }
                .padding(.horizontal, 20)
                .frame(height: 42)
                .accessibilityElement(children: .ignore)
                .accessibilityLabel("\(column.title), " + (use.hoursAtCapacity == 0 ? "never full"
                    : "\(use.hoursAtCapacity) hours at capacity") + " in the last 24 hours")
                Hairline()
            }
        }
        HStack {
            Text("\(Format.clock(now - now % 3600 - 23 * 3600)) yesterday")
            Spacer()
            Text(Format.clock(now - now % 3600 - 11 * 3600))
            Spacer()
            Text("now")
        }
        .fleetFont(.chip, mono: true)
        .foregroundStyle(Palette.tertiary)
        .padding(.leading, 98)
        .padding(.trailing, 136)
        .padding(.vertical, 8)
        .accessibilityHidden(true)
    }
}

private struct Bars: View {
    let use: CapacityView.Utilisation

    var body: some View {
        Canvas { context, size in
            let slot = size.width / CGFloat(use.hours.count), gap: CGFloat = 1.5
            for (index, share) in use.hours.enumerated() {
                let x = CGFloat(index) * slot
                // An hour with nothing sampled is a thin rule on the floor, not an empty hour.
                let height = share.map { max(1.5, CGFloat(min(1, $0)) * size.height) } ?? 1
                let bar = CGRect(x: x, y: size.height - height, width: slot - gap, height: height)
                context.fill(Path(bar), with: .color(share == nil ? Palette.track : use.full[index] ? Palette.orange : Palette.blue))
            }
        }
    }
}

// MARK: - The panel

private struct PanelFact: View {
    let name: String
    let value: String

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 12) {
            Text(name).fleetFont(.link).foregroundStyle(Palette.secondary)
            Spacer(minLength: 0)
            Text(value).fleetFont(.link).multilineTextAlignment(.trailing)
        }
        .padding(.horizontal, 16)
        .frame(minHeight: 43)
        .accessibilityElement(children: .combine)
        Hairline()
    }
}

private struct LanePanel: View {
    @Environment(Navigator.self) private var navigator
    let row: CapacityMatrix.Row
    let snapshot: Snapshot
    /// What needs a person about this lane, when something does.
    let item: Attention.Item?
    let policy: String?
    let clock: Clock
    let plan: () -> Void

    var body: some View {
        let pool = row.pool
        VStack(alignment: .leading, spacing: 8) {
            Text("SELECTED LANE").fleetFont(.caption, weight: .semibold).tracking(0.78).foregroundStyle(Palette.tertiary)
            Text(pool.name).fleetFont(.lead, weight: .bold, mono: true).lineLimit(2).minimumScaleFactor(0.8)
                .accessibilityAddTraits(.isHeader)
            let (glyph, tone, words) = standing
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                GlyphMark(glyph: glyph, tone: tone, size: 11)
                Text(words).fleetFont(.detail, weight: .medium).foregroundStyle(tone.text)
            }
            .accessibilityElement(children: .combine)
        }
        .padding(.horizontal, 16)
        .padding(.top, 24)
        .padding(.bottom, 14)
        Hairline()
        PanelFact(name: "Registered", value: registered)
        PanelFact(name: "Online", value: count(pool.online))
        PanelFact(name: "Waiting", value: (pool.waiting ?? 0) == 0 ? "none"
            : "\(pool.waiting ?? 0) \(pool.waiting == 1 ? "job" : "jobs"), oldest \(Span.text(pool.oldestWait ?? 0))")
        PanelFact(name: "Recovers alone", value: policy.map { ($0 == "guarded" ? "yes" : "no") + " · policy \($0)" } ?? "not read")
        VStack(spacing: 10) {
            if let item, let link = item.target.flatMap({ Deeplink(target: $0, from: .now) }) {
                SheetButton(title: "Open incident", kind: .primary) { navigator.open(link) }
                    .accessibilityIdentifier("capacity.incident")
            }
            SheetButton(title: "Compare a capacity change", kind: .outline, action: plan)
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 14)
        Hairline()
    }

    /// "1 · store-01 on worker3"
    private var registered: String {
        let names = (row.pool.runners ?? []).compactMap { name in snapshot.runners.first { $0.name == name } }
        let listed = names.count <= 2 ? names.map { "\($0.name) on \($0.alias ?? "–")" }.joined(separator: ", ") : ""
        return ([count(row.pool.registered)] + (listed.isEmpty ? [] : [listed])).joined(separator: " · ")
    }

    private var standing: (Glyph, Tone, String) {
        let pool = row.pool
        if (pool.registered ?? 0) > 0, pool.online == 0 {
            if case .partly(_, known: 1)? = row.independence { return (.diamond, .orange, "hangs on one host, and it is offline") }
            return (.diamond, .orange, "no runner online")
        }
        if pool.unsatisfiable == true { return (.diamond, .orange, "no runner carries these labels") }
        if (pool.waiting ?? 0) > 0, pool.free == 0 { return (.ring, .blue, "every online slot is busy") }
        return (.dot, .blue, "serving")
    }
}

/// The scaler's pools, read-only: what it runs, what is idle, the month's hours and where it runs.
private struct OverflowPanel: View {
    let status: OverflowStatus
    let clock: Clock

    var body: some View {
        let pools = status.pools ?? []
        SectionHeading(title: "AWS overflow", trailing: pools.count == 1 ? "\(pools[0].name) pool" : "\(pools.count) pools")
        if status.live == true {
            PanelFact(name: "VMs", value: vms(pools))
            PanelFact(name: "Idle", value: idle)
        }
        if let spend = status.spend, let hours = spend.vmHours {
            // The scaler's ceiling is a month's, so the hours are the month's (not "today").
            PanelFact(name: "VM-hours",
                      value: "\(hours.formatted(.number.precision(.fractionLength(1))))"
                          + (spend.ceiling.map { " of \($0.formatted(.number.precision(.fractionLength(0))))" } ?? "") + " this month")
        }
        HStack(alignment: .firstTextBaseline, spacing: 12) {
            Text("Scaler").fleetFont(.link).foregroundStyle(Palette.secondary)
            Spacer(minLength: 0)
            StateWord(glyph: scaler.0, tone: scaler.1, text: scaler.2, style: .link)
        }
        .padding(.horizontal, 16)
        .frame(minHeight: 43)
        .accessibilityElement(children: .combine)
        Hairline()
    }

    /// "2 of 4 · r7a.xlarge on demand"
    private func vms(_ pools: [OverflowStatus.Pool]) -> String {
        let live = pools.compactMap(\.liveVMs).reduce(0, +), most = pools.compactMap(\.maxVMs).reduce(0, +)
        let shapes = Set((status.vms ?? []).compactMap { vm in vm.type.map { "\($0) \(vm.spot == true ? "spot" : "on demand")" } }).sorted()
        return (["\(live) of \(most)"] + shapes).joined(separator: " · ")
    }

    /// "1 for 6 min · stops at 20"
    private var idle: String {
        let waiting = (status.vms ?? []).compactMap(\.idleSince).map(Int.init)
        guard let longest = waiting.min() else { return "none" }
        return "\(waiting.count) for \(clock.since(longest))"
            + (status.config?.idleLimit.map { " · stops at \($0 / 60)" } ?? "")
    }

    private var scaler: (Glyph, Tone, String) {
        let host = status.host.map { " on \($0)" } ?? ""
        if status.live != true { return (.triangle, .orange, (status.state ?? "no status") + host) }
        if status.paused == true { return (.pause, .neutral, "paused" + host) }
        return (.dot, .blue, "running" + host)
    }
}
