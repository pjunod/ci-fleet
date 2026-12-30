import CIFleetKit
import SwiftUI

/// Coordination: who holds the controller role, what waits for a decision, and what room each host
/// has left (png/IOSCoordination.png). A request is decided, and a hold released, through the confirm sheet.
struct CoordinationView: View {
    enum Segment: String, CaseIterable {
        case control, maintenance, access, observe

        var title: String { rawValue.capitalized }
    }

    @Environment(Navigator.self) private var navigator

    var body: some View {
        FleetScreen(needs: { [$0.controller, $0.inbox, $0.brief, $0.claims, $0.intents, $0.access, $0.activity, $0.overflow] }) { fleet, clock in
            ScreenTitle(title: "Coordination") {
                ToolbarGlyph(systemName: "doc.text", label: "Decision history, not built yet")
                ToolbarGlyph(systemName: "person", label: "Account, not built yet")
            } subtitle: {
                subtitle(fleet)
            }
            let segment = navigator.segment(.coordination, default: Segment.control)
            SegmentBar(options: Segment.allCases.map { ($0, $0.title) }, selection: segment)
            switch segment.wrappedValue {
            case .control:
                RoleSection(view: fleet.controller.value, open: fleet.inbox.value?.open.count ?? 0, clock: clock)
                InboxSection(inbox: fleet.inbox.value, limit: fleet.controller.value?.limits?.requests, clock: clock)
                RoomSection(brief: fleet.brief.value, hosts: fleet.attention.value?.hosts, overflow: fleet.overflow.value)
            case .maintenance:
                HoldRows(title: "Change intents", holds: fleet.intents.value, empty: "No change is declared.", clock: clock)
                HoldRows(title: "Host claims", holds: fleet.claims.value, empty: "No host is claimed.", clock: clock)
            case .access:
                AccessRows(view: fleet.access.value)
            case .observe:
                ActivityRows(view: fleet.activity.value, clock: clock)
            }
        }
    }

    @ViewBuilder
    private func subtitle(_ fleet: Fleet) -> some View {
        let holds = fleet.claims.value.flatMap { claims in fleet.intents.value.map { claims.active.count + $0.active.count } }
        let limit = fleet.controller.value?.limits?.holds
        let mode = fleet.access.value?.fleet?.mode
        (Text((holds.map { "\($0) \($0 == 1 ? "hold" : "holds") active" } ?? "holds not read")
            + (limit.map { " of \($0)" } ?? "") + " · access mode ")
            + Text(mode ?? "not read").font(.system(size: 13, design: .monospaced)).foregroundStyle(Palette.text))
            .fleetFont(.caption).foregroundStyle(Palette.secondary)
            .accessibilityIdentifier("coordination.summary")
    }
}

// MARK: - Control

private struct RoleSection: View {
    let view: ControllerView?
    /// Requests open in the inbox: what a revocation leaves waiting for a person.
    let open: Int
    let clock: Clock

    var body: some View {
        if let role = view?.role {
            SectionHeading(title: "Controller role", trailing: role.epoch.map { "epoch \($0)" })
            VStack(alignment: .leading, spacing: 8) {
                if role.state == "held" {
                    let live = (clock.now ?? 0) < (role.lapsesAt ?? 0)
                    HStack(alignment: .firstTextBaseline) {
                        Text("Held by \(Format.holder(role.holder))").fleetFont(.rowTitle, weight: .semibold)
                        Spacer(minLength: 8)
                        StateWord(glyph: live ? .dot : .triangle, tone: live ? .blue : .orange, text: live ? "live" : "lapsed")
                    }
                    (Text("Heartbeat \(clock.since(role.heartbeatAt)) ago · \(due(role)) · lapses in ")
                        + Text(clock.until(role.lapsesAt)).font(.system(size: 14, design: .monospaced)).foregroundStyle(Palette.text)
                        + Text(" · held \(clock.since(role.takenAt))"))
                        .fleetFont(.detail).foregroundStyle(Palette.secondary)
                    HStack(spacing: 12) {
                        ControlOffer(title: "Hand over", kind: .outline) {
                            ControlSpecs.handover(role, clock: clock, account: $0)
                        }
                        ControlOffer(title: "Revoke", kind: .outline) {
                            ControlSpecs.revoke(role, open: open, clock: clock, account: $0)
                        }
                    }
                    .padding(.top, 6)
                } else {
                    Text("No session holds the role").fleetFont(.rowTitle, weight: .semibold)
                    Text("Requests wait until a session takes it, or a person decides them here.")
                        .fleetFont(.detail).foregroundStyle(Palette.secondary)
                }
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 14)
            .frame(maxWidth: .infinity, alignment: .leading)
            Hairline()
        }
    }

    private func due(_ role: ControllerRole) -> String {
        guard let now = clock.now, let due = role.heartbeatDueAt else { return "due –" }
        return due >= now ? "due in \(Span.text(due - now))" : "overdue \(Span.text(now - due))"
    }
}

private struct InboxSection: View {
    let inbox: ControllerInbox?
    let limit: Int?
    let clock: Clock

    var body: some View {
        if let inbox {
            SectionHeading(title: "Inbox", trailing: "\(inbox.open.count) open" + (limit.map { " of \($0)" } ?? ""))
            if inbox.open.isEmpty { EmptyRow(text: "Nothing waits for a decision.") }
            // What needs a decision first, then what was queued.
            ForEach(inbox.open.sorted { ($0.state == "pending" ? 0 : 1, $0.createdAt ?? 0) < ($1.state == "pending" ? 0 : 1, $1.createdAt ?? 0) }) { request in
                RequestRow(request: request, clock: clock)
            }
        }
    }
}

private struct RequestRow: View {
    let request: FleetRequest
    let clock: Clock

    var body: some View {
        RowFrame {
            GlyphMark(glyph: .dashedRing, tone: .violet).frame(width: 18).padding(.top, 4)
            VStack(alignment: .leading, spacing: 4) {
                CodeText(title, style: .rowTitle, weight: .medium)
                Text(detail).fleetFont(.detail).foregroundStyle(Palette.secondary)
                ForEach(request.conflicts ?? []) { conflict in
                    HStack(alignment: .firstTextBaseline, spacing: 6) {
                        GlyphMark(glyph: .diamond, tone: .orange, size: 9)
                        Text("Conflicts with \(conflict.kind == "host" ? "claim" : conflict.kind ?? "hold") "
                            + "\(Format.shortClaim(conflict.id)), \(clock.until(conflict.expiresAt)) left")
                            .fleetFont(.detail).foregroundStyle(Palette.orangeText)
                    }
                    .padding(.top, 2)
                }
                if request.kind == "intent", request.state != "decided", request.expiresAt != nil {
                    // A conflicting change waits and admits itself when what is in its way ends.
                    Text("Admits itself when clear; the wait ends in \(clock.until(request.expiresAt)).")
                        .fleetFont(.detail).foregroundStyle(Palette.secondary)
                }
                if request.state == "pending" {
                    HStack(spacing: 8) {
                        // One sheet holds the three decisions, with what each would override.
                        ControlOffer(title: "Approve") { ControlSpecs.decide(request, clock: clock, account: $0) }
                        ControlOffer(title: "Queue") { ControlSpecs.decide(request, clock: clock, account: $0) }
                        ControlOffer(title: "Deny", kind: .outline) { ControlSpecs.decide(request, clock: clock, account: $0) }
                    }
                    .padding(.top, 8)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .accessibilityIdentifier("coordination.request.\(request.kind)")
    }

    private var title: String {
        let resources = (request.resources ?? []).map { "`\($0)`" }.joined(separator: " ")
        switch request.kind {
        case "question": return "Question from \(Format.holder(request.requester))"
        case "intent": return "Change on \(resources.isEmpty ? "the fleet" : resources)"
        default: return request.kind.replacingOccurrences(of: "_", with: " ").capitalized
            + (resources.isEmpty ? "" : " on \(resources)")
        }
    }

    private var detail: String {
        let summary = request.summary ?? ""
        if request.kind == "question" {
            return [summary, request.state == "queued" ? "Queued \(clock.since(request.decidedAt)); a decision is the answer."
                : "Pending \(clock.since(request.createdAt))."].filter { !$0.isEmpty }.joined(separator: " ")
        }
        return [Format.holder(request.requester), summary,
                request.state == "queued" ? "queued \(clock.since(request.decidedAt))" : "\(request.state) \(clock.since(request.createdAt))"]
            .filter { !$0.isEmpty }.joined(separator: " · ")
    }
}

/// What each host has left for a claim, as admission would count it, and why a host takes none.
private struct RoomSection: View {
    @Environment(Navigator.self) private var navigator
    let brief: Brief?
    let hosts: [Attention.HostState]?
    let overflow: OverflowStatus?

    var body: some View {
        if let brief {
            SectionHeading(title: "Hosts", trailing: "room left for claims")
            ForEach(brief.hosts) { row in
                let state = hosts?.first { $0.name == row.host }
                let blocked = row.blocked?.string
                NavigationRow(glyph: blocked == nil ? .dot : .triangle, tone: blocked == nil ? .blue : .orange) {
                    navigator.push(.host(row.host))
                } lines: {
                    Text(row.host).fleetFont(.rowTitle, mono: true)
                    Text(blocked.map { "Refuses claims: \($0)" } ?? holds(state, row))
                        .fleetFont(.detail).foregroundStyle(Palette.secondary)
                } trailing: {
                    Text(row.leftMemory.map { Format.gib(max(0, $0)) } ?? "unknown")
                        .fleetFont(.detail, mono: true).foregroundStyle(Palette.secondary).padding(.top, 2)
                }
                .accessibilityElement(children: .combine)
            }
            ForEach((hosts ?? []).filter { $0.cloud == true }) { cloud in
                NavigationRow(glyph: .ring, tone: .blue) {
                    navigator.push(.host(cloud.name))
                } lines: {
                    Text("\(cloud.shown) pool").fleetFont(.rowTitle, weight: .medium)
                    Text("Scaler-owned · not claimable").fleetFont(.detail).foregroundStyle(Palette.secondary)
                } trailing: {
                    Text(vms).fleetFont(.detail, mono: true).foregroundStyle(Palette.secondary).padding(.top, 2)
                }
                .accessibilityElement(children: .combine)
            }
            ControlOffer(title: "Request a host claim", kind: .outline) { ControlSpecs.claim(brief: brief, account: $0) }
                .fixedSize()
                .padding(.horizontal, 16)
                .padding(.vertical, 14)
        }
    }

    private func holds(_ state: Attention.HostState?, _ row: Brief.Host) -> String {
        let claims = row.claims?.count ?? 0, changes = state?.waitingChanges ?? 0
        let parts = [claims > 0 ? "\(claims) \(claims == 1 ? "claim" : "claims")" : "",
                     changes > 0 ? "\(changes) waiting \(changes == 1 ? "change" : "changes")" : ""].filter { !$0.isEmpty }
        return parts.isEmpty ? "no holds" : parts.joined(separator: " · ")
    }

    private var vms: String {
        let pools = overflow?.pools ?? []
        guard overflow?.live == true, !pools.isEmpty else { return "– / –" }
        return "\(pools.compactMap(\.liveVMs).reduce(0, +)) / \(pools.compactMap(\.maxVMs).reduce(0, +))"
    }
}

// MARK: - Maintenance, access, observe

private struct HoldRows: View {
    let title: String
    let holds: ClaimsView?
    let empty: String
    let clock: Clock

    var body: some View {
        if let holds {
            SectionHeading(title: title, trailing: "\(holds.active.count)")
            if holds.active.isEmpty { EmptyRow(text: empty, glyph: .ring, tone: .neutral) }
            ForEach(holds.active) { hold in
                RowFrame {
                    GlyphMark(glyph: .dot, tone: .blue).frame(width: 18).padding(.top, 4)
                    VStack(alignment: .leading, spacing: 2) {
                        CodeText("`\(Format.shortClaim(hold.id))` · " + (hold.purpose ?? hold.kind), style: .rowTitle, weight: .medium)
                        Text([Format.holder(hold.holder), (hold.resources ?? []).joined(separator: " "),
                              Format.need(memoryMiB: hold.need?.memoryMiB, cpus: hold.need?.cpus),
                              hold.disruptive == true ? "disruptive" : ""].filter { !$0.isEmpty }.joined(separator: " · "))
                            .fleetFont(.detail).foregroundStyle(Palette.secondary)
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    VStack(alignment: .trailing, spacing: 6) {
                        Text(clock.until(hold.expiresAt)).fleetFont(.detail, mono: true).foregroundStyle(Palette.secondary)
                            .padding(.top, 2)
                        ControlOffer(title: hold.kind == "host" ? "Release" : "Close", kind: .outline, height: 36) {
                            ControlSpecs.release(hold, clock: clock, account: $0)
                        }
                        .fixedSize()
                    }
                }
            }
        }
    }
}

private struct AccessRows: View {
    let view: AccessView?

    var body: some View {
        if let view {
            SectionHeading(title: "Brokered access", trailing: view.fleet?.mode.map { "mode \($0)" })
            if let by = view.fleet?.setBy {
                FactRow(name: "Set by") { Text(by + (view.fleet?.reason.map { ": \($0)" } ?? "")) }
            }
            ForEach(view.hosts ?? []) { host in
                let problems = host.problems ?? []
                RowFrame {
                    GlyphMark(glyph: problems.isEmpty ? .dot : .triangle, tone: problems.isEmpty ? .blue : .orange)
                        .frame(width: 18).padding(.top, 4)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(host.host).fleetFont(.rowTitle, mono: true)
                        Text((["wants \(host.mode?.wanted ?? "–")", "\(host.grants ?? 0) grants"] + problems)
                            .joined(separator: " · ")).fleetFont(.detail).foregroundStyle(Palette.secondary)
                    }
                }
                .accessibilityElement(children: .combine)
            }
        }
    }
}

private struct ActivityRows: View {
    let view: ActivityView?
    let clock: Clock

    var body: some View {
        if let view {
            let unclaimed = view.unattributed ?? []
            SectionHeading(title: "Unclaimed activity", trailing: "\(unclaimed.count)")
            if unclaimed.isEmpty {
                EmptyRow(text: view.complete == true ? "No activity outside CI and claims."
                    : "None seen, on the hosts that are observed.",
                    glyph: view.complete == true ? .check : .ring, tone: view.complete == true ? .blue : .neutral)
            }
            ForEach(Array(unclaimed.enumerated()), id: \.offset) { _, item in
                RowFrame {
                    GlyphMark(glyph: .triangle, tone: .orange).frame(width: 18).padding(.top, 4)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(item.command ?? item.name ?? item.kind ?? "activity").fleetFont(.rowTitle, mono: true).lineLimit(2)
                        Text([item.host ?? "", item.user ?? "", "for \(clock.since(item.unattributedSince))"]
                            .filter { !$0.isEmpty }.joined(separator: " · ")).fleetFont(.detail).foregroundStyle(Palette.secondary)
                    }
                }
                .accessibilityElement(children: .combine)
            }
            SectionHeading(title: "Observed hosts")
            ForEach(view.hosts ?? []) { host in
                let observed = host.coverage == "observed"
                RowFrame {
                    GlyphMark(glyph: observed ? .dot : .triangle, tone: observed ? .blue : .orange)
                        .frame(width: 18).padding(.top, 4)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(host.host).fleetFont(.rowTitle, mono: true)
                        Text(host.reason ?? (host.coverage ?? "").replacingOccurrences(of: "_", with: " "))
                            .fleetFont(.detail).foregroundStyle(Palette.secondary)
                    }
                }
                .accessibilityElement(children: .combine)
            }
        }
    }
}
