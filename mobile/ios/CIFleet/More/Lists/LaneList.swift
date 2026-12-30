import CIFleetKit
import SwiftUI

struct LaneList: View {
    var body: some View {
        FleetScreen(needs: { fleet in [fleet.lane, fleet.snapshot] }) { fleet, clock in
            if let lane = fleet.lane.value {
                ReadLine(text: "Read \(clock.since(lane.now)) ago.")
                if let error = lane.error { Notice(glyph: .triangle, title: "The lane reports an error", detail: error) }
                SectionHeading(title: "Controller")
                let mode = lane.mode
                Fact(name: "Batching", value: (mode?.mode ?? "–") + (mode?.paused == true ? " · paused" : ""), mono: false)
                if let by = mode?.by { Fact(name: "Set by", value: by, mono: false) }
                if let at = mode?.at { Fact(name: "Set", value: "\(clock.since(at)) ago") }
                Fact(name: "State", value: lane.controller?.state ?? "–", mono: false)
                if let explanation = lane.controller?.explanation {
                    Text(explanation).fleetFont(.detail).foregroundStyle(Palette.secondary)
                        .padding(.horizontal, 16).padding(.vertical, 10)
                }
                if lane.built?.batchExecution == false {
                    Notice(glyph: .ring, tone: .neutral, title: "Requests run solo",
                           detail: lane.built?.why ?? "Batch execution is not built.")
                }
                kpis(lane.kpis)
                active(lane, clock, snapshot: fleet.snapshot.value, freshness: fleet.snapshot.freshness)
                last24h(lane.last24h ?? [])
            }
        }
    }

    @ViewBuilder
    private func kpis(_ kpis: LaneView.KPIs?) -> some View {
        SectionHeading(title: "Last seven days")
        if let kpis {
            Fact(name: "Heavy runs", value: count(kpis.heavyRuns))
            Fact(name: "Not requested", value: count(kpis.unrequestedRuns))
            Fact(name: "Passed / landed PRs", value: "\(count(kpis.passedPRs)) / \(count(kpis.landedPRs))")
            Fact(name: "Runs per merged PR", value: kpis.runsPerMergedPR.map { String($0) } ?? "–")
            Fact(name: "Shadow runs / solo", value: "\(count(kpis.shadowRuns)) / \(count(kpis.shadowSolo))")
            Fact(name: "Needs you", value: count(kpis.needsYou))
        } else {
            EmptyRow(text: "The collector sent no figures.", glyph: .ring, tone: .neutral)
        }
    }

    @ViewBuilder
    private func active(_ lane: LaneView, _ clock: Clock, snapshot: Snapshot?, freshness: Freshness) -> some View {
        let active = lane.active ?? []
        SectionHeading(title: "Active requests", trailing: "\(active.count)")
        if active.isEmpty { EmptyRow(text: "No lane request is active.") }
        ForEach(active) { request in
            ItemRow(glyph: .dot, tone: .blue, title: "#\(request.pr ?? 0) \(request.title ?? "")",
                    details: [Format.shortRepo(request.repo) + " · " + (request.state ?? "–")
                        + (request.reason.map { " · \($0)" } ?? "")],
                    trailing: request.stateAt.map { clock.since($0) })
            EffortControls(attribution: snapshot?.attribution(repo: request.repo, number: request.pr), freshness: freshness)
        }
        if let counts = lane.batchCounts, !counts.isEmpty {
            ForEach(counts.keys.sorted(), id: \.self) { key in
                Fact(name: "Batches, " + key.replacingOccurrences(of: "_", with: " "), value: count(counts[key]))
            }
        }
    }

    @ViewBuilder
    private func last24h(_ hours: [LaneView.Hour]) -> some View {
        SectionHeading(title: "Last 24 hours")
        if hours.isEmpty {
            EmptyRow(text: "The collector sent no hourly totals.", glyph: .ring, tone: .neutral)
        } else {
            Fact(name: "Requests", value: "\(hours.reduce(0) { $0 + ($1.requests ?? 0) })")
            Fact(name: "Engaged", value: "\(hours.reduce(0) { $0 + ($1.engaged ?? 0) })")
            Fact(name: "Saved", value: "\(hours.reduce(0) { $0 + ($1.saved ?? 0) })")
        }
    }
}
