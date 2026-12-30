import CIFleetKit
import SwiftUI

extension EnvironmentValues {
    /// The iPad draws the host list with a host's detail beside it (set by its shell); on a phone, or
    /// in a window too narrow for both, a chosen host is pushed over the list instead.
    @Entry var listBesideDetail = false
}

/// Fleet: hosts worst first, then runners, pools and drift (png/IOSFleet.png).
struct FleetView: View {
    enum Segment: String, CaseIterable {
        case hosts, runners, pools, drift

        var title: String { rawValue.capitalized }
    }

    @Environment(Navigator.self) private var navigator

    var body: some View {
        FleetScreen(needs: { [$0.snapshot, $0.brief, $0.scheduler, $0.overflow] }) { fleet, clock in
            let snapshot = fleet.snapshot.value
            ScreenTitle(title: "Fleet") {
                // Filtering and search arrive with the lists they act on.
                ToolbarGlyph(systemName: "line.3.horizontal.decrease", label: "Filter, not built yet")
                ToolbarGlyph(systemName: "magnifyingglass", label: "Search, not built yet")
            } subtitle: {
                Text(summary(snapshot)).fleetFont(.caption).foregroundStyle(Palette.secondary)
                    .accessibilityIdentifier("fleet.summary")
            }
            let segment = navigator.segment(.fleet, default: Segment.hosts)
            SegmentBar(options: Segment.allCases.map { ($0, $0.title) }, selection: segment)
            switch segment.wrappedValue {
            case .hosts:
                HostRows(hosts: fleet.attention.value?.hosts, brief: fleet.brief.value, overflow: fleet.overflow.value)
                SchedulerRows(view: fleet.scheduler.value)
            case .runners:
                RunnerRows(runners: snapshot?.runners)
            case .pools:
                PoolRows(pools: snapshot?.pools)
            case .drift:
                DriftRows(findings: snapshot?.drift)
            }
        }
    }

    private func summary(_ snapshot: Snapshot?) -> String {
        guard let snapshot else { return "The fleet snapshot has not been read." }
        let hosts = snapshot.hosts.filter { $0.cloud != true }.count
        let count = { (value: Int?) in value.map(String.init) ?? "–" }
        return "\(hosts) \(hosts == 1 ? "host" : "hosts") · \(count(snapshot.counts?.registered)) runners · "
            + "\(count(snapshot.counts?.online)) online"
    }
}

// MARK: - Hosts

private struct HostRows: View {
    @Environment(Navigator.self) private var navigator
    @Environment(\.listBesideDetail) private var beside
    let hosts: [Attention.HostState]?
    let brief: Brief?
    let overflow: OverflowStatus?

    var body: some View {
        // Beside an open host the list keeps its order, by name; on its own it lists the worst first.
        let hosts = beside ? hosts?.padOrder : hosts
        SectionHeading(title: "Hosts", trailing: beside ? count(hosts) : "worst first")
        if let hosts {
            if hosts.isEmpty { EmptyRow(text: "The collector knows no host.", glyph: .ring, tone: .neutral) }
            ForEach(hosts) { host in
                NavigationRow(glyph: Glyph(host.glyph), tone: Tone(host.tone), chevron: !beside) {
                    navigator.show(.host(host.name))
                } lines: {
                    ViewThatFits(in: .horizontal) {
                        HStack(alignment: .firstTextBaseline, spacing: 12) { name(host); word(host) }
                        VStack(alignment: .leading, spacing: 2) { name(host); word(host) }
                    }
                    Text((host.detail ?? []).joined(separator: " · "))
                        .fleetFont(.detail).foregroundStyle(Palette.secondary)
                } trailing: {
                    Text(figure(host)).fleetFont(.detail, mono: true).foregroundStyle(Palette.secondary)
                        .padding(.top, 2)
                }
                .background(chosen(host) ? Palette.tonal : .clear)
                .accessibilityElement(children: .combine)
                .accessibilityAddTraits(chosen(host) ? [.isButton, .isSelected] : .isButton)
                .accessibilityIdentifier("fleet.host.\(host.name)")
            }
        } else {
            EmptyRow(text: "This collector does not say which hosts need attention yet.", glyph: .ring, tone: .neutral)
        }
    }

    /// The host whose detail is open beside the list.
    private func chosen(_ host: Attention.HostState) -> Bool {
        beside && navigator.paths[.fleet]?.first == .host(host.name)
    }

    /// "5 + overflow": the machines, and the scaler's pool when there is one.
    private func count(_ hosts: [Attention.HostState]?) -> String? {
        guard let hosts else { return nil }
        let machines = hosts.filter { $0.cloud != true }.count
        return machines == hosts.count ? "\(machines)" : "\(machines) + overflow"
    }

    private func name(_ host: Attention.HostState) -> some View {
        Text(host.shown).fleetFont(.rowTitle, mono: true).lineLimit(1)
    }

    private func word(_ host: Attention.HostState) -> some View {
        StateWord(glyph: Glyph(host.glyph), tone: Tone(host.tone), text: host.label, style: .caption)
    }

    /// The figure at the row's edge: memory spoken for, the overflow pool's VMs, or that nothing is known.
    private func figure(_ host: Attention.HostState) -> String {
        if host.cloud == true {
            let pools = overflow?.pools ?? []
            guard overflow?.live == true, !pools.isEmpty else { return "– / –" }
            return "\(pools.compactMap(\.liveVMs).reduce(0, +)) / \(pools.compactMap(\.maxVMs).reduce(0, +))"
        }
        guard host.observed == true else { return "stale" }
        guard let row = brief?.hosts.first(where: { $0.host == host.name }), let committed = row.memCommitted,
              let share = Format.percent(committed, of: row.memTotal) else { return "" }
        return "mem \(share)"
    }
}

private struct SchedulerRows: View {
    @Environment(Navigator.self) private var navigator
    let view: SchedulerView?

    var body: some View {
        if let view {
            SectionHeading(title: "Scheduler", trailing: "Firecracker")
            let hosts = view.controller?.hosts ?? []
            if !view.configured {
                EmptyRow(text: "No Firecracker scheduler is configured on this collector.", glyph: .ring, tone: .neutral)
            } else if hosts.isEmpty {
                EmptyRow(text: "The Firecracker controller reports no worker.", glyph: .ring, tone: .neutral)
            }
            let waiting = (view.controller?.queueStatus?.attempts ?? [])
                .filter { ["waiting", "no_capacity", "yielded"].contains($0.state ?? "") }.count
            ForEach(hosts) { host in
                NavigationRow(glyph: .dot, tone: .blue) {
                    navigator.open(Deeplink(destination: .more, path: [.list(.scheduler)]))
                } lines: {
                    Text("Leased VMs on \(host.name)").fleetFont(.rowTitle, weight: .medium)
                    Text(reserved(host) + (waiting > 0 ? " · \(waiting) waiting" : ""))
                        .fleetFont(.detail).foregroundStyle(Palette.secondary)
                } trailing: {}
                .accessibilityElement(children: .combine)
            }
        }
    }

    private func reserved(_ host: SchedulerView.Host) -> String {
        guard let reserved = host.reserved else { return "lease sizes not reported" }
        let memory = reserved.memoryMiB.map { Format.gib(mib: $0) } ?? "–"
        return "reserved \(memory) · \(reserved.vcpus.map(String.init) ?? "–") vCPU"
    }
}

// MARK: - Runners, pools, drift

private struct RunnerRows: View {
    @Environment(Navigator.self) private var navigator
    let runners: [Snapshot.Runner]?

    var body: some View {
        SectionHeading(title: "Runners", trailing: runners.map { "\($0.count)" })
        ForEach(runners ?? []) { runner in
            let state = runner.state
            NavigationRow(glyph: state.glyph, tone: state.tone) {
                navigator.show(.host(runner.alias ?? runner.host ?? runner.name))
            } lines: {
                Text(runner.name).fleetFont(.rowTitle, mono: true).lineLimit(1)
                Text([Format.pool(labels: runner.labels), runner.alias ?? "", detail(runner)]
                    .filter { !$0.isEmpty }.joined(separator: " · "))
                    .fleetFont(.detail).foregroundStyle(Palette.secondary)
            } trailing: {
                Text(state.label).fleetFont(.caption, weight: .medium).foregroundStyle(state.tone.text)
                    .padding(.top, 3)
            }
            .accessibilityElement(children: .combine)
        }
    }

    private func detail(_ runner: Snapshot.Runner) -> String {
        runner.state == .offline ? (runner.offlineReason ?? "") : ""
    }
}

private struct PoolRows: View {
    let pools: [Snapshot.Pool]?

    var body: some View {
        SectionHeading(title: "Pools", trailing: pools.map { "\($0.count)" })
        ForEach(pools ?? []) { pool in
            let down = (pool.registered ?? 0) > 0 && pool.online == 0
            let stuck = pool.unsatisfiable == true || (down && (pool.waiting ?? 0) > 0)
            RowFrame {
                GlyphMark(glyph: stuck ? .diamond : down ? .slashed : .dot,
                          tone: stuck ? .orange : down ? .neutral : .blue)
                    .frame(width: 18).padding(.top, 4)
                VStack(alignment: .leading, spacing: 2) {
                    Text(pool.name).fleetFont(.rowTitle, mono: true)
                    Text(line(pool)).fleetFont(.detail).foregroundStyle(Palette.secondary)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                Text("\(pool.busySlots ?? 0) / \(pool.onlineSlots ?? 0)")
                    .fleetFont(.detail, mono: true).foregroundStyle(Palette.secondary).padding(.top, 2)
                    .accessibilityLabel("\(pool.busySlots ?? 0) of \(pool.onlineSlots ?? 0) online slots busy")
            }
            .accessibilityElement(children: .combine)
        }
    }

    private func line(_ pool: Snapshot.Pool) -> String {
        var parts = ["registered \(pool.registered ?? 0)", "online \(pool.online ?? 0)"]
        if pool.unsatisfiable == true { parts.insert("no runner carries these labels", at: 0) }
        if let waiting = pool.waiting, waiting > 0 {
            parts.append("\(waiting) waiting" + (pool.oldestWait.map { ", oldest \(Span.text($0))" } ?? ""))
        }
        return parts.joined(separator: " · ")
    }
}

private struct DriftRows: View {
    let findings: [Snapshot.Drift]?

    var body: some View {
        SectionHeading(title: "Drift", trailing: findings.map { "\($0.count)" })
        if let findings, findings.isEmpty {
            EmptyRow(text: "The fleet is as declared.")
        }
        ForEach(Array((findings ?? []).enumerated()), id: \.offset) { _, finding in
            let blocking = finding.severity == "blocking", info = finding.severity == "info"
            RowFrame {
                GlyphMark(glyph: blocking ? .diamond : info ? .ring : .triangle, tone: info ? .neutral : .orange)
                    .frame(width: 18).padding(.top, 4)
                VStack(alignment: .leading, spacing: 2) {
                    Text(finding.title).fleetFont(.rowTitle, weight: .medium)
                    if let fix = finding.fix, !fix.isEmpty {
                        Text(fix).fleetFont(.detail).foregroundStyle(Palette.secondary)
                    }
                }
            }
            .accessibilityElement(children: .combine)
        }
    }
}
