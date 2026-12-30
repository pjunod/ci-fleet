import CIFleetKit
import SwiftUI

/// One control's journal: what was recorded, when, and what nothing has observed yet.
struct ActionJournalView: View {
    let actionID: String

    var body: some View {
        FleetScreen(needs: { [$0.action(actionID), $0.journal(action: actionID), $0.snapshot] }) { fleet, clock in
            let action = fleet.action(actionID).value?.action
            let flight = fleet.attention.value?.inFlight.first { $0.actionID == actionID }
            VStack(alignment: .leading, spacing: 6) {
                Text(flight?.title ?? action?.title ?? "Action").fleetFont(.headline, weight: .semibold)
                    .accessibilityAddTraits(.isHeader)
                Text(Format.shortAction(actionID)).fleetFont(.detail, mono: true).foregroundStyle(Palette.secondary)
                if let flight, let said = flight.stateText {
                    StateWord(glyph: Glyph(flight.glyph), tone: Tone(flight.tone), text: said).padding(.top, 4)
                } else if let action {
                    // A tick only for an outcome something confirmed; a receipt is still a dashed ring.
                    let phase = ActionPhase(action: action, runner: fleet.snapshot.value?.runners.first {
                        $0.name == action.target?["target"]?.string
                    })
                    StateWord(glyph: phase == .confirmed ? .check : phase.isOpen ? .dashedRing : .ring,
                              tone: phase == .confirmed ? .blue : phase.isOpen ? .violet : .neutral,
                              text: action.state.replacingOccurrences(of: "_", with: " "))
                        .padding(.top, 4)
                }
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 16)
            .frame(maxWidth: .infinity, alignment: .leading)
            Hairline()
            if let action {
                FactRow(name: "Requested by") { Text(action.actor ?? "–") }
                if let reason = action.target?["reason"]?.string, !reason.isEmpty {
                    FactRow(name: "Reason") { Text(reason) }
                }
                FactRow(name: "Updated") { Text("\(clock.since(action.updatedAt)) ago").fleetFont(.link, mono: true) }
                // What the owning agent answered, while the pause it made stands: where the marker is.
                if let receipt = fleet.snapshot.value?.runners.first(where: { $0.pause?.actionID == actionID })?.pause?.receipt {
                    VStack(alignment: .leading, spacing: 4) {
                        Text("Receipt").fleetFont(.link).foregroundStyle(Palette.secondary)
                        Text(receipt).fleetFont(.caption, mono: true)
                    }
                    .padding(.horizontal, 16)
                    .padding(.vertical, 12)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .accessibilityElement(children: .combine)
                    Hairline()
                }
            }
            SectionHeading(title: "Action journal", trailing: Format.shortAction(actionID))
            ActionSteps(actionID: actionID, action: action)
        }
        .detailBar("Journal", copy: actionID)
    }
}

/// The steps of one action, as a column joined by a rule: ticked when recorded, dashed when not
/// observed.
struct ActionSteps: View {
    @Environment(Fleet.self) private var fleet: Fleet?
    let actionID: String
    let action: Action?
    /// The request, the offer and the owner's answer only; the journal screen lists every event.
    var brief = false

    var body: some View {
        if let fleet {
            let journal = fleet.journal(action: actionID)
            // A container that is on screen before anything is read: it is what starts the read.
            VStack(alignment: .leading, spacing: 0) {
                if let page = journal.value {
                    let steps = JournalStep.steps(events: page.events, action: action, brief: brief)
                    if steps.isEmpty {
                        EmptyRow(text: "The journal holds no event for this action.", glyph: .ring, tone: .neutral)
                    }
                    StepColumn(steps: steps)
                    if page.truncated == true || page.journalComplete == false {
                        EmptyRow(text: "The journal is incomplete here; earlier events may be missing.",
                                 glyph: .triangle, tone: .orange)
                    }
                    Hairline()
                } else if journal.freshness.missed > 0 {
                    EmptyRow(text: "The action's journal could not be read.", glyph: .triangle, tone: .orange)
                }
            }
            .frame(maxWidth: .infinity, minHeight: 1, alignment: .leading)
            .watching([journal])
        }
    }
}
