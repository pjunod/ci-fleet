import CIFleetKit
import SwiftUI

/// Why one job waits, what it holds up and what would clear it (png/IOSWhyWaiting.png).
struct WaitingJobView: View {
    let jobID: Int

    var body: some View {
        FleetScreen(needs: { [$0.snapshot] }) { fleet, clock in
            let attention = fleet.attention.value
            let snapshot = fleet.snapshot.value
            if let job = attention?.waiting.jobs.first(where: { $0.jobID == jobID }) {
                let verdict = snapshot.flatMap { ($0.jobs.waiting + $0.jobs.blocked).first { $0.jobID == jobID } }
                head(job, clock)
                if let snapshot, let verdict {
                    EligibleRunners(job: verdict, snapshot: snapshot)
                    AsksFor(labels: verdict.runsOn ?? [])
                    HoldingUp(job: verdict, snapshot: snapshot)
                }
                if let raw = job.pr ?? verdict?.pr,
                   let number = Int(raw.hasPrefix("#") ? String(raw.dropFirst()) : raw), number > 0 {
                    let repo = job.repo ?? verdict?.repo
                    SectionHeading(title: "Pull request", trailing: (repo ?? "") + " #\(number)")
                    EffortControls(attribution: snapshot?.attribution(repo: repo, number: number),
                                   freshness: fleet.snapshot.freshness)
                }
                SectionHeading(title: "What to do")
                if let advice = job.advice, !advice.isEmpty {
                    Text(advice).fleetFont(.link).foregroundStyle(Palette.secondary)
                        .padding(.horizontal, 16).padding(.vertical, 14)
                }
            } else if attention != nil {
                Notice(glyph: .check, tone: .blue, title: "This job is no longer waiting",
                       detail: "It started, finished or was cancelled since this screen was opened.")
            }
        }
        .safeAreaInset(edge: .bottom, spacing: 0) { JobActions(jobID: jobID) }
        .detailBar("Waiting job", copy: String(jobID), noun: "job ID", link: Deeplink(destination: .jobs, path: [.job(jobID)]))
    }

    @ViewBuilder
    private func head(_ job: Attention.Job, _ clock: Clock) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            Chip(text: job.label ?? job.kind, glyph: Glyph(job.glyph), tone: Tone(job.tone))
            Text(job.name).fleetFont(.headline, weight: .semibold, mono: true)
                .accessibilityAddTraits(.isHeader)
            (Text([job.repo, job.pr.map { "PR \($0)" }, job.runID.map { "run \($0)" }, "waiting"]
                .compactMap(\.self).joined(separator: " · ") + " ")
                .foregroundStyle(Palette.secondary)
                + Text(clock.since(job.since)).font(.system(size: 14, design: .monospaced)))
                .fleetFont(.detail)
            if let headline = job.headline, !headline.isEmpty {
                CodeText(headline, style: .lead).padding(.top, 6)
            }
        }
        .padding(.horizontal, 16)
        .padding(.top, 18)
        .padding(.bottom, 18)
        .frame(maxWidth: .infinity, alignment: .leading)
        Hairline()
    }
}

/// The screen ends in what can be done, held at the bottom as the rendering has it: the control the
/// cause's owner offers, the incident that tracks the cause, and cancelling the run.
private struct JobActions: View {
    @Environment(Fleet.self) private var fleet: Fleet?
    @Environment(Navigator.self) private var navigator
    let jobID: Int

    var body: some View {
        let attention = fleet?.attention.value
        if let job = attention?.waiting.jobs.first(where: { $0.jobID == jobID }) {
            let cause = attention?.items.first { ($0.jobIDs ?? []).contains(jobID) }
            VStack(spacing: 0) {
                Hairline()
                VStack(spacing: 6) {
                    if let control = cause?.control {
                        ControlOffer(title: control.title ?? control.action, systemImage: "play", kind: .primary, height: 50) {
                            ControlSpecs.offered(control, snapshot: fleet?.snapshot.value, account: $0)
                        }
                    }
                    HStack(spacing: 12) {
                        if let cause {
                            Button("Open incident") { navigator.push(.incident(cause.id)) }
                                .buttonStyle(FleetButtonStyle(kind: .plain))
                                .accessibilityIdentifier("job.incident")
                        }
                        if let run = job.runID {
                            ControlOffer(title: "Cancel run \(run)", kind: .plain) { ControlSpecs.cancelRun(job, account: $0) }
                        }
                    }
                }
                .padding(.horizontal, 16)
                .padding(.top, 12)
                .padding(.bottom, 4)
            }
            .background(Palette.bar.ignoresSafeArea(edges: .bottom))
        }
    }
}

private struct EligibleRunners: View {
    @Environment(Navigator.self) private var navigator
    let job: Snapshot.Job
    let snapshot: Snapshot

    var body: some View {
        let names = job.eligible ?? []
        let runners = snapshot.runners.filter { names.contains($0.name) }
        SectionHeading(title: "Eligible runners",
                       trailing: "\(names.count) of \(snapshot.counts?.registered ?? snapshot.runners.count)")
        if names.isEmpty {
            EmptyRow(text: "No registered runner can take it.", glyph: .diamond, tone: .orange)
        }
        ForEach(runners) { runner in
            let state = runner.state
            NavigationRow(glyph: state.glyph, tone: state.tone) {
                navigator.push(.host(runner.alias ?? runner.name))
            } lines: {
                ViewThatFits(in: .horizontal) {
                    HStack(alignment: .firstTextBaseline, spacing: 12) { title(runner); word(state) }
                    VStack(alignment: .leading, spacing: 2) { title(runner); word(state) }
                }
                CodeText(detail(runner), style: .detail).foregroundStyle(Palette.secondary)
            } trailing: {}
            .accessibilityElement(children: .combine)
        }
    }

    private func title(_ runner: Snapshot.Runner) -> some View {
        Text(runner.name + (runner.alias.map { " on \($0)" } ?? "")).fleetFont(.rowTitle, weight: .medium)
    }

    private func word(_ state: RunnerState) -> some View {
        StateWord(glyph: state.glyph, tone: state.tone, text: state.label, style: .caption)
    }

    /// What the runner's owner says of it: its VM's state when it is one, else its offline reason.
    private func detail(_ runner: Snapshot.Runner) -> String {
        let host = snapshot.hosts.first { $0.alias == runner.alias }
        if let vm = runner.vm, let status = host?.vms?.first(where: { $0.name == vm })?.status,
           status.lowercased() != "running" {
            return "Incus VM `\(vm)` is \(status.lowercased())." + (runner.deferral().map { " " + $0 } ?? "")
        }
        if runner.state == .offline || runner.state == .drained || runner.state == .drainRequested {
            let reason = runner.offlineReason ?? ""
            return reason.isEmpty ? "Offline at the forge." : reason.prefix(1).uppercased() + reason.dropFirst() + "."
        }
        return [runner.form ?? "", Format.pool(labels: runner.labels)].filter { !$0.isEmpty }.joined(separator: " · ")
    }
}

private struct AsksFor: View {
    let labels: [String]

    var body: some View {
        SectionHeading(title: "Asks for")
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 8) {
                ForEach(labels, id: \.self) { label in
                    HStack(spacing: 6) {
                        GlyphMark(glyph: .check, tone: .blue, size: 10)
                        Text(label).fleetFont(.caption, mono: true)
                    }
                    .padding(.horizontal, 8)
                    .frame(minHeight: 26)
                    .overlay(RoundedRectangle(cornerRadius: 5).stroke(Palette.outline, lineWidth: 1))
                }
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 12)
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("Asks for " + labels.joined(separator: ", "))
        Hairline()
    }
}

private struct HoldingUp: View {
    @Environment(Navigator.self) private var navigator
    let job: Snapshot.Job
    let snapshot: Snapshot

    /// The flags the classifier can raise on a waiting job, and how each reads when it is not raised.
    private static let flags = [("superseded", "superseded", "not superseded"),
                                ("dead_on_pickup", "dead on pickup", "not dead on pickup"),
                                ("loaded_host", "loaded host", "no loaded host")]

    var body: some View {
        let behind = snapshot.jobs.blocked.filter { $0.runID == job.runID && ($0.needs ?? []).contains(job.name) }
        let pull = (snapshot.prs ?? []).first { $0.repo == job.repo && $0.number.map { "#\($0)" } == job.pr }
        SectionHeading(title: "Holding up")
        if behind.isEmpty {
            RowFrame {
                dash
                VStack(alignment: .leading, spacing: 2) {
                    Text("No job in this run needs it").fleetFont(.rowTitle, weight: .medium)
                }
            }
            .accessibilityElement(children: .combine)
        }
        // One row per blocked job, each opening that job's own screen.
        ForEach(behind, id: \.jobID) { blocked in
            NavigationRow(glyph: .dash, action: { navigator.push(.job(blocked.jobID)) }) {
                Text(blocked.name).fleetFont(.rowTitle, mono: true)
                Text("Blocked behind this job." + (checks(pull).map { " " + $0 } ?? ""))
                    .fleetFont(.detail).foregroundStyle(Palette.secondary)
            } trailing: {}
            .accessibilityElement(children: .combine)
            .accessibilityIdentifier("job.blocked")
        }
        RowFrame {
            dash
            VStack(alignment: .leading, spacing: 2) {
                Text("Flags").fleetFont(.rowTitle, weight: .medium)
                Text(Self.flags.map { (job.flags ?? []).contains($0.0) ? $0.1 : $0.2 }.joined(separator: " · ").capitalizedFirst)
                    .fleetFont(.detail).foregroundStyle(Palette.secondary)
            }
        }
        .accessibilityElement(children: .combine)
    }

    private var dash: some View {
        GlyphMark(glyph: .dash, tone: .neutral).frame(width: 18).padding(.top, 4)
    }

    /// The pull request's required checks, when the collector has loaded it.
    private func checks(_ pull: PullRequest?) -> String? {
        guard let pull, let passed = pull.checks?.passed, let total = pull.checks?.total else { return nil }
        return "PR #\(pull.number ?? 0): required checks \(passed) of \(total)."
    }
}

private extension String {
    var capitalizedFirst: String { prefix(1).uppercased() + dropFirst() }
}
