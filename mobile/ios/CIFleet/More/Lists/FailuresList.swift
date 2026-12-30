import CIFleetKit
import SwiftUI

struct FailuresList: View {
    var body: some View {
        FleetScreen(needs: { fleet in [fleet.failures] }) { fleet, clock in
            if let view = fleet.failures.value {
                ReadLine(text: "\(count(view.total)) failed jobs in the last \(count(view.days)) days"
                    + (view.truncated == true ? ", counted over the newest rows only." : "."))
                if (view.pending ?? 0) > 0 {
                    Notice(glyph: .ring, tone: .neutral, title: "\(view.pending ?? 0) failures not read yet",
                           detail: "Their logs have not been classified; they are not in the counts below.")
                }
                SectionHeading(title: "By side")
                ForEach((view.bySide ?? [:]).keys.sorted(), id: \.self) { side in
                    Fact(name: side, value: count(view.bySide?[side]), mono: true)
                }
                causes(view.causes ?? [], clock)
                recent(view.recent ?? [], clock)
                if let oldest = view.oldest {
                    Fact(name: "Ledger begins", value: "\(clock.since(oldest)) ago")
                }
            }
        }
    }

    @ViewBuilder
    private func causes(_ causes: [FailuresView.Cause], _ clock: Clock) -> some View {
        SectionHeading(title: "Causes", trailing: "\(causes.count)")
        if causes.isEmpty { EmptyRow(text: "No failure is recorded in this window.") }
        ForEach(causes) { cause in
            let runners = (cause.runners ?? []).prefix(3).map { "\($0.runner) ×\(count($0.count))" }
            ItemRow(glyph: .triangle, tone: .orange, title: cause.title ?? cause.cause,
                    details: ["\(cause.side ?? "unknown side") · last \(clock.since(cause.last)) ago"]
                        + (runners.isEmpty ? [] : [runners.joined(separator: ", ")])
                        + (cause.example?.line.flatMap { $0.isEmpty ? nil : [$0] } ?? []),
                    trailing: count(cause.count))
        }
    }

    @ViewBuilder
    private func recent(_ rows: [FailuresView.Row], _ clock: Clock) -> some View {
        SectionHeading(title: "Recent", trailing: "\(rows.count)")
        if rows.isEmpty { EmptyRow(text: "Nothing has failed recently.") }
        ForEach(rows) { row in
            ItemRow(glyph: .triangle, tone: .orange, title: row.name ?? "job \(row.taskID)",
                    details: [[Format.shortRepo(row.repo), row.runner ?? "", row.cause ?? ""]
                        .filter { !$0.isEmpty }.joined(separator: " · ")],
                    trailing: row.stopped.map { clock.since($0) })
        }
    }
}
