import CIFleetKit
import SwiftUI

/// One host: its memory, what holds it, and its runners with the controls each offers
/// (png/IOSHost.png). A control is drawn when the runner's owner offers it and goes through the
/// confirm sheet.
struct HostView: View {
    let name: String
    /// Shown as the detail beside the Fleet list (png/IPadFleet.png): the same sections in two
    /// columns under one line of head, with no bar of its own.
    var pane = false
    /// The width of the pane's second column; nil runs its sections in one column, as a narrow window needs.
    var aside: CGFloat?

    var body: some View {
        FleetScreen(needs: { [$0.snapshot, $0.brief, $0.claims, $0.intents, $0.inbox] }) { fleet, clock in
            let snapshot = fleet.snapshot.value
            let host = snapshot?.hosts.first { $0.name == name }
            let state = fleet.attention.value?.hosts?.first { $0.name == name }
            // What needs a decision first: a drain not confirmed, then what is offline, working, idle, stopped.
            let runners = (snapshot?.runners ?? []).filter { $0.alias == (host?.alias ?? name) }
                .sorted { ($0.state.rank, $0.name) < ($1.state.rank, $1.name) }
            let row = fleet.brief.value?.hosts.first { $0.host == name }
            HostHead(name: state?.shown ?? name, state: state, host: host, runners: runners.count,
                     lag: lag(snapshot, clock), wide: pane,
                     // The control most lately asked of one of its runners.
                     journal: runners.compactMap(\.pause).filter { $0.actionID != nil }.max { ($0.at ?? 0) < ($1.at ?? 0) }?.actionID)
            if snapshot != nil, host == nil {
                Notice(glyph: .triangle, title: "The collector does not know this host",
                       detail: "\(name) is not in the fleet snapshot.")
            }
            let runnersSection = RunnersSection(runners: runners, vms: host?.vms ?? [], snapshot: snapshot, clock: clock,
                                                probeAge: probeAge(host, snapshot, clock))
            let holds = HoldsSection(host: name, title: pane ? "Holds" : "Holds on this host", chevron: !pane, claims: fleet.claims.value,
                                     intents: fleet.intents.value, inbox: fleet.inbox.value, clock: clock)
            let cordon = CordonControl(host: name, runners: runners.count, claims: fleet.claims.value,
                                       intents: fleet.intents.value, inbox: fleet.inbox.value, clock: clock)
            let running = RunningSection(jobs: (snapshot?.jobs.running ?? []).filter { job in runners.contains { $0.name == job.runner } },
                                         clock: clock)
            if pane, let aside {
                HStack(alignment: .top, spacing: 0) {
                    VStack(alignment: .leading, spacing: 0) { runnersSection }
                        .frame(maxWidth: .infinity, alignment: .topLeading)
                    Rectangle().fill(Palette.rule).frame(width: 1).accessibilityHidden(true)
                    VStack(alignment: .leading, spacing: 0) {
                        if let row { MemorySection(row: row, heading: true) }
                        holds
                        running
                        if host?.cloud != true, host != nil {
                            cordon.padding(.horizontal, 16).padding(.vertical, 14)
                        }
                    }
                    .frame(width: aside, alignment: .topLeading)
                }
                // The rule between the columns runs the height of the taller one.
                .fixedSize(horizontal: false, vertical: true)
            } else if pane {
                // One column: the aside's sections, then the runners.
                if let row { MemorySection(row: row, heading: true) }
                holds
                runnersSection
                running
                if host?.cloud != true, host != nil {
                    cordon.padding(.horizontal, 16).padding(.vertical, 14)
                }
            } else {
                if let row { MemorySection(row: row) }
                holds
                runnersSection
                if host?.cloud != true, host != nil {
                    HostFoot { cordon }
                }
            }
        }
        .hostBar(name, hidden: pane)
    }

    /// Seconds since the snapshot was built: an agent's age in it has grown by that much.
    private func lag(_ snapshot: Snapshot?, _ clock: Clock) -> Int {
        guard let now = clock.now, let generated = snapshot?.generated else { return 0 }
        return max(0, now - generated)
    }

    private func probeAge(_ host: Snapshot.Host?, _ snapshot: Snapshot?, _ clock: Clock) -> Int? {
        host?.agentAge.map { $0 + lag(snapshot, clock) }
    }
}

private extension View {
    /// The pushed screen's bar; beside the list the pane has none.
    @ViewBuilder
    func hostBar(_ title: String, hidden: Bool) -> some View {
        if hidden { self } else { detailBar(title, copy: title, noun: "host name", link: Deeplink(destination: .fleet, path: [.host(title)])) }
    }
}

private struct HostHead: View {
    @Environment(Navigator.self) private var navigator
    let name: String
    let state: Attention.HostState?
    let host: Snapshot.Host?
    let runners: Int
    let lag: Int
    /// One line across the pane, with the way to the host's latest action at its end.
    var wide = false
    var journal: String?

    var body: some View {
        if wide {
            HStack(alignment: .center, spacing: 10) {
                title.fixedSize()
                word
                Text(facts).fleetFont(.caption).foregroundStyle(Palette.secondary).lineLimit(2)
                    .frame(maxWidth: .infinity, alignment: .leading)
                if let journal {
                    Button {
                        navigator.push(.journal(journal))
                    } label: {
                        Label("Action journal", systemImage: "doc.text").fleetFont(.link, weight: .semibold)
                            .foregroundStyle(Palette.blueText).lineLimit(1).fixedSize()
                    }
                    .buttonStyle(.plain)
                    .frame(minHeight: 44)
                    .accessibilityIdentifier("host.journal")
                }
            }
            .padding(.horizontal, 16)
            .frame(minHeight: 72)
        } else {
            VStack(alignment: .leading, spacing: 6) {
                ViewThatFits(in: .horizontal) {
                    HStack(alignment: .firstTextBaseline, spacing: 12) { title; word }
                    VStack(alignment: .leading, spacing: 4) { title; word }
                }
                Text(facts).fleetFont(.detail).foregroundStyle(Palette.secondary)
            }
            .padding(.horizontal, 16)
            .padding(.top, 16)
            .padding(.bottom, 14)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        Hairline()
    }

    private var title: some View {
        Text(name).fleetFont(.hostTitle, weight: .semibold, mono: true).lineLimit(1).minimumScaleFactor(0.7)
            .accessibilityAddTraits(.isHeader)
    }

    @ViewBuilder
    private var word: some View {
        if let state {
            StateWord(glyph: Glyph(state.glyph), tone: Tone(state.tone), text: state.label)
        }
    }

    private var facts: String {
        var parts: [String] = []
        if host?.cloud == true {
            parts.append("Owned by the overflow scaler")
        } else if let age = host?.agentAge {
            parts.append("Agent reported \(Span.text(age + lag)) ago")
        } else if host != nil {
            parts.append("Agent not reporting")
        }
        // Beside the list the total heads the Memory section instead.
        if !wide, let total = host?.metrics?.memTotal { parts.append(Format.gib(total)) }
        if let cores = host?.metrics?.cpuCores { parts.append("\(cores) CPU") }
        if host != nil { parts.append("\(runners) \(runners == 1 ? "runner" : "runners")") }
        return parts.joined(separator: " · ")
    }
}

// MARK: - Memory

/// Memory spoken for: what the agent measures in use, by owner, and what claims hold.
private struct MemorySection: View {
    let row: Brief.Host
    /// Under its own heading with the total, as the pane draws it.
    var heading = false

    private struct Part: Identifiable {
        let id: String
        let bytes: Int
        let color: Color
        var hatched = false
    }

    var body: some View {
        if heading { SectionHeading(title: "Memory", trailing: row.memTotal.map { Format.gib($0) }) }
        if let total = row.memTotal, total > 0, let committed = row.memCommitted {
            let parts = self.parts
            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    Text("Memory").fleetFont(.detail).foregroundStyle(Palette.secondary)
                    Spacer()
                    Text("\(Format.gib(committed, unit: false)) of \(Format.gib(total))").fleetFont(.detail, mono: true)
                }
                GeometryReader { geometry in
                    HStack(spacing: 2) {
                        ForEach(parts) { part in
                            swatch(part).frame(width: max(0, geometry.size.width * CGFloat(part.bytes) / CGFloat(total)))
                        }
                        Spacer(minLength: 0)
                    }
                }
                .frame(height: 6)
                .background(Palette.track)
                .clipShape(RoundedRectangle(cornerRadius: 2))
                .accessibilityHidden(true)
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 12)
            Hairline()
            ViewThatFits(in: .horizontal) {
                HStack(spacing: 14) { legend(parts); room }
                VStack(alignment: .leading, spacing: 6) {
                    HStack(spacing: 14) { legend(parts) }
                    room
                }
                // A narrow column: two to a line, the room with the last.
                VStack(alignment: .leading, spacing: 8) {
                    HStack(spacing: 14) { legend(Array(parts.prefix(2))) }
                    HStack(spacing: 8) { legend(Array(parts.dropFirst(2))); room }
                }
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 10)
            .frame(maxWidth: .infinity, alignment: .leading)
            Hairline()
        } else if let blocked = row.blocked?.string {
            Notice(glyph: .triangle, title: "Memory is not known", detail: "This host takes no claim: \(blocked).")
        }
    }

    private var parts: [Part] {
        let used = row.memUsed ?? [:]
        return [Part(id: "CI jobs", bytes: used["ci"] ?? 0, color: Palette.blue),
                Part(id: "plurx", bytes: used["plurx"] ?? 0, color: Palette.blueText),
                Part(id: "claims", bytes: row.memClaimed ?? 0, color: Palette.violet, hatched: true),
                Part(id: "other", bytes: used["other"] ?? 0, color: Palette.tertiary)]
            .filter { $0.bytes > 0 }
    }

    @ViewBuilder
    private func legend(_ parts: [Part]) -> some View {
        ForEach(parts) { part in
            HStack(spacing: 6) {
                swatch(part).frame(width: 9, height: 9)
                Text("\(part.id) \(Format.gib(part.bytes, unit: false))")
                    .fleetFont(.legend).foregroundStyle(Palette.secondary).fixedSize()
            }
            .accessibilityElement(children: .combine)
        }
    }

    /// What admission would grant, after its margin and each runner's bound: not total minus used.
    @ViewBuilder
    private var room: some View {
        if let left = row.leftMemory {
            Text("room for claims \(Format.gib(max(0, left)))").fleetFont(.legend).fixedSize()
        }
    }

    @ViewBuilder
    private func swatch(_ part: Part) -> some View {
        if part.hatched {
            Hatch(color: part.color)
        } else {
            Rectangle().fill(part.color)
        }
    }
}

/// Diagonal stripes: the fill for what is promised and not measured.
struct Hatch: View {
    let color: Color

    var body: some View {
        Canvas { context, size in
            var stripes = Path()
            var x = -size.height
            while x < size.width + size.height {
                stripes.move(to: CGPoint(x: x, y: size.height))
                stripes.addLine(to: CGPoint(x: x + size.height, y: 0))
                x += 5
            }
            context.stroke(stripes, with: .color(color), lineWidth: 3)
        }
        .clipped()
    }
}

// MARK: - Holds

private struct HoldsSection: View {
    @Environment(Navigator.self) private var navigator
    let host: String
    var title = "Holds on this host"
    var chevron = true
    let claims: ClaimsView?
    let intents: ClaimsView?
    let inbox: ControllerInbox?
    let clock: Clock

    var body: some View {
        let resource = "host:\(host)"
        // Claims hold its room; a change declared on it (a cordon is one) holds the host itself.
        let held = ((claims?.active ?? []) + (intents?.active ?? [])).filter { ($0.resources ?? []).contains(resource) }
        let waiting = (inbox?.open ?? []).filter { $0.kind == "intent" && ($0.resources ?? []).contains(resource) }
        let known = claims != nil && intents != nil && inbox != nil
        SectionHeading(title: title, trailing: known ? "\(held.count + waiting.count)" : "–")
        if known, held.isEmpty, waiting.isEmpty {
            EmptyRow(text: "Nothing holds this host.", glyph: .ring, tone: .neutral)
        }
        ForEach(held) { claim in
            NavigationRow(glyph: claim.kind == "host" ? .dot : .pause, tone: claim.kind == "host" ? .blue : .orange,
                          chevron: chevron, action: coordination) {
                CodeText("\(claim.kind == "host" ? "Claim" : "Change") `\(Format.shortClaim(claim.id))`"
                    + (claim.purpose.map { " · \($0)" } ?? ""),
                         style: .rowTitle, weight: .medium)
                Text([Format.holder(claim.holder), Format.need(memoryMiB: claim.need?.memoryMiB, cpus: claim.need?.cpus),
                      "\(clock.until(claim.expiresAt)) left"].filter { !$0.isEmpty }.joined(separator: " · "))
                    .fleetFont(.detail).foregroundStyle(Palette.secondary)
            } trailing: {}
            .accessibilityElement(children: .combine)
        }
        ForEach(waiting) { request in
            NavigationRow(glyph: .dashedRing, tone: .violet, chevron: chevron, action: coordination) {
                Text("Change waiting" + (request.summary.map { " · \($0)" } ?? ""))
                    .fleetFont(.rowTitle, weight: .medium)
                Text([Format.holder(request.requester),
                      request.detail?["intent"]?["disruptive"] == .bool(true) ? "disruptive" : "",
                      request.state == "pending" ? "pending controller approval" : request.state]
                    .filter { !$0.isEmpty }.joined(separator: " · "))
                    .fleetFont(.detail).foregroundStyle(Palette.secondary)
            } trailing: {}
            .accessibilityElement(children: .combine)
        }
    }

    private func coordination() {
        navigator.open(Deeplink(destination: .coordination))
    }
}

// MARK: - Runners

private struct RunnersSection: View {
    let runners: [Snapshot.Runner]
    let vms: [Snapshot.VM]
    let snapshot: Snapshot?
    let clock: Clock
    let probeAge: Int?

    var body: some View {
        if snapshot != nil {
            SectionHeading(title: "Runners", trailing: "drain or resume")
            if runners.isEmpty { EmptyRow(text: "No runner is registered on this host.", glyph: .ring, tone: .neutral) }
            ForEach(runners) { runner in
                RunnerBlock(runner: runner, vmControls: vms.first { $0.name == runner.vm }?.controls ?? [], job: snapshot?.jobs.running.first { $0.runner == runner.name },
                            pool: snapshot?.pools.first { Set($0.labels ?? []).subtracting(["self-hosted"])
                                == Set(runner.labels ?? []).subtracting(["self-hosted"]) },
                            clock: clock, probeAge: probeAge)
            }
        }
    }
}

private struct RunnerBlock: View {
    @Environment(Navigator.self) private var navigator
    let runner: Snapshot.Runner
    /// What the host offers on the VM this runner is, when it is one.
    let vmControls: [String]
    let job: Snapshot.Job?
    let pool: Snapshot.Pool?
    let clock: Clock
    let probeAge: Int?
    @State private var showsWhyIdle = false

    var body: some View {
        let state = runner.state
        VStack(alignment: .leading, spacing: 6) {
            HStack(alignment: .firstTextBaseline) {
                Text(runner.name).fleetFont(.rowTitle, weight: .medium)
                Spacer(minLength: 8)
                StateWord(glyph: state.glyph, tone: state.tone, text: state.label)
            }
            Text(where_).font(whereFont).foregroundStyle(Palette.secondary)
            Text(sentence(state)).fleetFont(.detail)
            HStack(spacing: 12) {
                control(state)
                secondary(state)
            }
            .padding(.top, 6)
            if showsWhyIdle {
                CodeText(whyIdle, style: .detail).foregroundStyle(Palette.secondary).padding(.top, 2)
            }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 14)
        .frame(maxWidth: .infinity, alignment: .leading)
        // The row is a container of its own: without one its identifier lands on every child,
        // and the controls inside lose theirs (`control.Drain`).
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("host.runner.\(runner.name)")
        Hairline()
    }

    private var whereFont: Font { .system(size: 14) }

    /// "ci-nonvoter-heavy-amd64 · Incus VM plurx-heavy-60": the pool in the monospaced face.
    private var where_: AttributedString {
        var pool = AttributedString(Format.pool(labels: runner.labels))
        pool.font = .system(size: 14, design: .monospaced)
        guard let form = runner.form else { return pool }
        return pool + AttributedString(" · " + form)
    }

    private func sentence(_ state: RunnerState) -> AttributedString {
        var lead = AttributedString(""), rest = ""
        switch state {
        case .drainRequested:
            lead = AttributedString("Not confirmed stopped.")
            lead.foregroundColor = Palette.violetText
            rest = " " + ([requested("Drain requested"), busyLine, "It can still accept a job until the unit stops."]
                .compactMap(\.self).joined(separator: " "))
        case .drained:
            let confirmed = runner.pause?.confirmedAt.map { "Stopped, confirmed \(Format.clock($0))." }
                ?? "Stopped. The collector did not see when."
            rest = [confirmed, requested("Paused")].compactMap(\.self).joined(separator: " ")
        case .offline:
            rest = [(runner.offlineReason.flatMap { $0.isEmpty ? nil : $0.prefix(1).uppercased() + $0.dropFirst() + "." })
                ?? "Offline at the forge.", runner.deferral()].compactMap(\.self).joined(separator: " ")
        case .busy:
            rest = [probe, busyLine].compactMap(\.self).joined(separator: " ")
        case .idle:
            rest = [probe, runner.idleSince.map { "No job since \(Format.clock($0))." }].compactMap(\.self)
                .joined(separator: " ")
        }
        var tail = AttributedString(rest)
        tail.foregroundColor = Palette.secondary
        return lead + tail
    }

    /// "Drain requested 09:15 by operator: kernel update.", as far as the marker and the journal say.
    private func requested(_ verb: String) -> String? {
        guard let pause = runner.pause else { return nil }
        var text = verb
        if let at = pause.at { text += " \(Format.clock(at))" }
        if let by = pause.by { text += " by \(by)" }
        if let reason = pause.reason { text += ": \(reason)" }
        return text == verb ? nil : text + "."
    }

    private var probe: String? { probeAge.map { "Probe \(Span.text($0)) ago." } }

    private var busyLine: String? {
        guard let job else { return (runner.busy ?? 0) > 0 ? "Busy at last probe." : nil }
        let what = [Format.shortRepo(job.repo), job.pr ?? "", job.name].filter { !$0.isEmpty }.joined(separator: " ")
        var text = "Busy at last probe with \(what)"
        if let started = job.started { text += ", \(clock.since(started)) in" }
        if let p50 = job.p50 { text += ", p50 \(Span.text(p50))" }
        return text + "."
    }

    @ViewBuilder
    private func control(_ state: RunnerState) -> some View {
        let offered = runner.controls ?? []
        if offered.contains("resume") {
            ControlOffer(title: state == .drainRequested ? "Cancel drain" : "Resume", systemImage: "play",
                         kind: state == .drainRequested ? .outline : .tonal) {
                ControlSpecs.resume(runner, probeAge: probeAge, account: $0)
            }
        } else if offered.contains("drain") {
            ControlOffer(title: "Drain", systemImage: "arrow.down.to.line") {
                ControlSpecs.drain(runner, pool: pool, probeAge: probeAge, account: $0)
            }
        } else if vmControls.contains("start_vm"), let vm = runner.vm {
            ControlOffer(title: "Start VM", systemImage: "play") { ControlSpecs.startVM(vm, runner: runner, account: $0) }
        } else {
            Text("Its owner offers no control now.").fleetFont(.detail).foregroundStyle(Palette.tertiary)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    @ViewBuilder
    private func secondary(_ state: RunnerState) -> some View {
        if let action = runner.pause?.actionID {
            Button {
                navigator.push(.action(action))
            } label: {
                Label("Action journal", systemImage: "doc.text").lineLimit(1).minimumScaleFactor(0.8)
            }
            .buttonStyle(FleetButtonStyle(kind: .plain))
        } else if state == .idle {
            Button("Why idle") { showsWhyIdle.toggle() }
                .buttonStyle(FleetButtonStyle(kind: .plain))
        } else {
            Color.clear.frame(maxWidth: .infinity, maxHeight: 1)
        }
    }

    private var whyIdle: String {
        guard let pool else { return "The snapshot names no pool for this runner's labels." }
        let waiting = pool.waiting ?? 0
        return waiting == 0 ? "Nothing waiting asks for `\(pool.name)`."
            : "\(waiting) waiting \(waiting == 1 ? "job asks" : "jobs ask") for `\(pool.name)` and this runner has not taken one."
    }
}

// MARK: - Foot

/// The jobs running on this host's runners now.
private struct RunningSection: View {
    let jobs: [Snapshot.Job]
    let clock: Clock

    var body: some View {
        SectionHeading(title: "Running here", trailing: "\(jobs.count)")
        if jobs.isEmpty { EmptyRow(text: "No job is running here.", glyph: .ring, tone: .neutral) }
        ForEach(jobs) { job in
            RowFrame {
                GlyphMark(glyph: .dot, tone: .blue).frame(width: 18).padding(.top, 4)
                VStack(alignment: .leading, spacing: 2) {
                    Text(job.name).fleetFont(.rowTitle, mono: true)
                    Text(detail(job)).fleetFont(.detail).foregroundStyle(Palette.secondary)
                }
            }
            .accessibilityElement(children: .combine)
        }
    }

    /// "plurx #1352 · runner 60 · 11 min, p50 17"
    private func detail(_ job: Snapshot.Job) -> String {
        let run = [Format.shortRepo(job.repo), job.pr ?? ""].filter { !$0.isEmpty }.joined(separator: " ")
        let time = job.started.map { clock.since($0) + (job.p50.map { ", p50 \(Span.text($0))" } ?? "") } ?? ""
        return [run, job.runner ?? "", time].filter { !$0.isEmpty }.joined(separator: " · ")
    }
}

// MARK: - Foot

private struct HostFoot<Cordon: View>: View {
    @ViewBuilder var cordon: Cordon

    var body: some View {
        HStack(alignment: .top, spacing: 12) {
            GlyphMark(glyph: .dashedRing, tone: .violet, size: 12).padding(.top, 3)
            Text("Controls are refused when this host agent has not reported for 60 s. A drain is an intent: "
                + "it reads requested until the owning tool confirms the unit stopped.")
                .fleetFont(.detail).foregroundStyle(Palette.secondary)
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 14)
        Hairline()
        cordon
            .padding(.horizontal, 16)
            .padding(.vertical, 14)
    }
}

/// The host's cordon as it stands, and the control that changes it: declare one, cancel the one that
/// holds the host, or withdraw the one still waiting behind other holds.
struct CordonControl: View {
    let host: String
    let runners: Int
    let claims: ClaimsView?
    let intents: ClaimsView?
    let inbox: ControllerInbox?
    let clock: Clock

    var body: some View {
        let waiting = (inbox?.open ?? []).filter { $0.kind == "intent" }
        if let cordon = intents?.active.first(where: { $0.isCordon(of: host) }) {
            VStack(alignment: .leading, spacing: 8) {
                StateWord(glyph: .pause, tone: .orange, text: "cordoned · \(clock.until(cordon.expiresAt)) left")
                ControlOffer(title: "Cancel cordon", systemImage: "lock.open", kind: .outline) {
                    ControlSpecs.release(cordon, clock: clock, account: $0)
                }
                .fixedSize()
            }
        } else if let queued = waiting.first(where: { $0.isCordon(of: host) }) {
            VStack(alignment: .leading, spacing: 8) {
                StateWord(glyph: .dashedRing, tone: .violet, text: "cordon queued · waits for the holds in its way")
                ControlOffer(title: "Withdraw cordon", kind: .outline) {
                    ControlSpecs.withdrawCordon(queued, host: host, clock: clock, account: $0)
                }
                .fixedSize()
            }
        } else {
            ControlOffer(title: "Cordon \(host)", systemImage: "lock", kind: .outline) {
                ControlSpecs.cordon(host, holds: (claims?.active ?? []) + (intents?.active ?? []), waiting: waiting,
                                    runners: runners, account: $0)
            }
            .fixedSize()
        }
    }
}
