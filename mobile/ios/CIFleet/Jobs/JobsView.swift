import CIFleetKit
import SwiftUI

/// Jobs: what waits, grouped by whether a person is needed, then what runs, what finished and the
/// pull requests they belong to.
struct JobsView: View {
    enum Segment: String, CaseIterable {
        case waiting, running, done, prs
    }

    @Environment(Navigator.self) private var navigator

    var body: some View {
        FleetScreen(needs: { [$0.snapshot, $0.finished] }) { fleet, clock in
            let snapshot = fleet.snapshot.value
            let waiting = fleet.attention.value?.waiting
            ScreenTitle(title: "Jobs") {
                ToolbarGlyph(systemName: "line.3.horizontal.decrease", label: "Filter, not built yet")
                ToolbarGlyph(systemName: "magnifyingglass", label: "Search, not built yet")
            } subtitle: {
                Text(summary(waiting, snapshot)).fleetFont(.caption).foregroundStyle(Palette.secondary)
            }
            let segment = navigator.segment(.jobs, default: Segment.waiting)
            SegmentBar(options: [(.waiting, "Waiting" + count(waiting?.total)),
                                 (.running, "Running" + count(snapshot?.jobs.running.count)),
                                 (.done, "Done"), (.prs, "PRs" + count(snapshot?.prs?.count))],
                       selection: segment)
            switch segment.wrappedValue {
            case .waiting:
                if let waiting {
                    WaitingRows(waiting: waiting, items: fleet.attention.value?.items ?? [], now: clock.now)
                }
            case .running:
                RunningRows(jobs: snapshot?.jobs.running, clock: clock)
            case .done:
                FinishedRows(page: fleet.finished.value)
            case .prs:
                if let snapshot { PullRequestRows(snapshot: snapshot, clock: clock, freshness: fleet.snapshot.freshness) }
            }
        }
    }

    private func count(_ value: Int?) -> String { value.map { " \($0)" } ?? "" }

    private func summary(_ waiting: Attention.Waiting?, _ snapshot: Snapshot?) -> String {
        guard let waiting else { return "The waiting jobs have not been read." }
        let needs = waiting.needsPerson ?? 0
        return "\(waiting.total) waiting · \(needs) \(needs == 1 ? "needs" : "need") a person"
            + (snapshot.map { " · \($0.jobs.running.count) running" } ?? "")
    }
}

private struct WaitingRows: View {
    @Environment(Navigator.self) private var navigator
    @Environment(Fleet.self) private var fleet: Fleet?
    let waiting: Attention.Waiting
    let items: [Attention.Item]
    let now: Int?

    var body: some View {
        let stuck = waiting.jobs.filter { $0.needsPerson == true }
        let rest = waiting.jobs.filter { $0.needsPerson != true }
        // An attention item that holds any of these jobs is their cause.
        let causes = items.filter { item in stuck.contains { (item.jobIDs ?? []).contains($0.jobID) } }
        if waiting.total == 0 {
            EmptyRow(text: "No job is waiting.")
        } else {
            VStack(alignment: .leading, spacing: 8) {
                ClassBar(classes: waiting.byClass)
                HStack(spacing: 14) {
                    ForEach(waiting.byClass) { entry in
                        HStack(spacing: 4) {
                            Text("\(entry.count)").fleetFont(.legend, mono: true).foregroundStyle(Palette.text)
                            Text(entry.label).fleetFont(.legend).foregroundStyle(Palette.secondary)
                        }
                        .accessibilityElement(children: .combine)
                    }
                }
            }
            .padding(.horizontal, 16)
            .padding(.top, 12)
        }
        if !stuck.isEmpty {
            SectionHeading(title: "Needs a person", trailing: "\(stuck.count) \(stuck.count == 1 ? "job" : "jobs")"
                + (causes.isEmpty ? "" : " · \(causes.count) \(causes.count == 1 ? "cause" : "causes")"))
            ForEach(stuck) { JobRow(job: $0, now: now) }
            ForEach(causes) { cause in
                HStack(spacing: 12) {
                    Button("Open incident") { navigator.push(.incident(cause.id)) }
                        .buttonStyle(FleetButtonStyle(kind: .outline))
                    if let control = cause.control {
                        ControlOffer(title: control.title ?? control.action, systemImage: "play") {
                            ControlSpecs.offered(control, snapshot: fleet?.snapshot.value, account: $0)
                        }
                    }
                }
                .padding(.horizontal, 16)
                .padding(.vertical, 12)
                Hairline()
            }
        }
        if !rest.isEmpty {
            SectionHeading(title: "Will clear on its own", trailing: "\(rest.count) \(rest.count == 1 ? "job" : "jobs")")
            ForEach(rest) { JobRow(job: $0, now: now) }
        }
        if waiting.truncated == true {
            EmptyRow(text: "The first \(waiting.jobs.count) of \(waiting.total) are shown.", glyph: .ring, tone: .neutral)
        }
    }
}

private struct RunningRows: View {
    let jobs: [Snapshot.Job]?
    let clock: Clock

    var body: some View {
        SectionHeading(title: "Running", trailing: jobs.map { "\($0.count)" })
        if let jobs, jobs.isEmpty { EmptyRow(text: "No job is running.", glyph: .ring, tone: .neutral) }
        ForEach(jobs ?? []) { job in
            RowFrame(minHeight: 64) {
                GlyphMark(glyph: .dot, tone: .blue).frame(width: 18).padding(.top, 4)
                VStack(alignment: .leading, spacing: 2) {
                    Text(job.name).fleetFont(.rowTitle, mono: true).lineLimit(1)
                    Text([[job.repo, job.pr].compactMap(\.self).joined(separator: " "), job.runner ?? "",
                          job.p50.map { "p50 \(Span.text($0))" } ?? ""].filter { !$0.isEmpty }.joined(separator: " · "))
                        .fleetFont(.detail).foregroundStyle(Palette.secondary)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                Text(clock.since(job.started)).fleetFont(.detail, mono: true).foregroundStyle(Palette.secondary)
                    .padding(.top, 2)
            }
            .accessibilityElement(children: .combine)
        }
    }
}

private struct FinishedRows: View {
    let page: FinishedPage?

    var body: some View {
        if let page {
            SectionHeading(title: "Finished", trailing: page.since.map { "since \(Format.clock($0))" })
            if page.items.isEmpty {
                EmptyRow(text: "No job finished in this window.", glyph: .ring, tone: .neutral)
            }
            ForEach(page.items) { item in
                let passed = item.status == "success"
                RowFrame(minHeight: 64) {
                    GlyphMark(glyph: passed ? .check : .diamond, tone: passed ? .blue : .orange)
                        .frame(width: 18).padding(.top, 4)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(item.name ?? "job \(item.taskID)").fleetFont(.rowTitle, mono: true).lineLimit(1)
                        Text([item.repo ?? "", item.runner ?? "", item.status ?? ""].filter { !$0.isEmpty }
                            .joined(separator: " · ")).fleetFont(.detail).foregroundStyle(Palette.secondary)
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    if let started = item.started, let stopped = item.stopped {
                        Text(Span.text(stopped - started)).fleetFont(.detail, mono: true)
                            .foregroundStyle(Palette.secondary).padding(.top, 2)
                    }
                }
                .accessibilityElement(children: .combine)
            }
        }
    }
}
