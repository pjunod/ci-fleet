import CIFleetKit
import SwiftUI

/// One action as it stands (png/IOSInFlight.png): the journal's state in large words, what is known
/// and what nothing has observed, and the one control that undoes it. The screen moves only when the
/// collector's journal or the runner's owner does; the app never marks anything done.
struct InFlightView: View {
    @Environment(Navigator.self) private var navigator
    let actionID: String

    var body: some View {
        FleetScreen(needs: { [$0.action(actionID), $0.journal(action: actionID), $0.snapshot] }) { fleet, clock in
            let feed = fleet.action(actionID)
            if let action = feed.value?.action {
                let snapshot = fleet.snapshot.value
                let runner = snapshot?.runners.first { $0.name == action.target?["target"]?.string || $0.vm == action.target?["target"]?.string }
                let phase = ActionPhase(action: action, runner: action.action == "start_vm" ? nil : runner)
                head(action, phase: phase, runner: runner, busy: busy(runner, snapshot, clock) != nil)
                SectionHeading(title: "What is known", trailing: feed.sinceAnswer(at: clock.date).map { "updated \(Span.text($0)) ago" })
                known(action, runner: runner, fleet: fleet, clock: clock)
                Hairline()
                WatchRow(actionID: actionID, fleet: fleet, open: phase.isOpen)
                NavigationRow(glyph: .dash, action: { navigator.push(.journal(actionID)) }) {
                    Text("Inspect action and journal").fleetFont(.rowTitle, weight: .medium)
                    Text("Full fact history for \(Format.shortAction(actionID))").fleetFont(.detail).foregroundStyle(Palette.secondary)
                } trailing: {}
                .accessibilityIdentifier("action.journal")
                if action.action == "start_vm", phase == .reported {
                    caution("Do not send it again. Inspect before retrying; an uncertain start is never replayed.")
                }
            } else if feed.freshness.missed > 0 {
                Notice(glyph: .triangle, title: "The action could not be read",
                       detail: "The collector did not answer for \(Format.shortAction(actionID)). Nothing is known of it here.")
            }
        }
        .safeAreaInset(edge: .bottom, spacing: 0) { UndoBar(actionID: actionID) }
        .detailBar("Action", copy: actionID)
    }

    // MARK: - Head

    @ViewBuilder
    private func head(_ action: Action, phase: ActionPhase, runner: Snapshot.Runner?, busy: Bool) -> some View {
        let words = Words(action: action, phase: phase, busy: busy)
        VStack(alignment: .leading, spacing: 12) {
            CodeText([action.title, runner?.alias ?? "", "`\(Format.shortAction(actionID))`"].filter { !$0.isEmpty }
                .joined(separator: " · "), style: .caption)
                .foregroundStyle(Palette.secondary)
            HStack(alignment: .center, spacing: 12) {
                GlyphMark(glyph: words.glyph, tone: words.tone, size: 30)
                VStack(alignment: .leading, spacing: 0) {
                    Text(words.state).fleetFont(.headline, weight: .bold).foregroundStyle(words.tone.text)
                    Text(words.outcome).fleetFont(.rowTitle, weight: .semibold)
                }
            }
            .accessibilityElement(children: .combine)
            .accessibilityIdentifier("action.state")
            Text(words.body).fleetFont(.link).foregroundStyle(Palette.secondary).lineSpacing(3)
        }
        .padding(.horizontal, 16)
        .padding(.top, 18)
        .padding(.bottom, 16)
        .frame(maxWidth: .infinity, alignment: .leading)
        Hairline()
    }

    /// The fixed sentences for each phase of each control. They say what the journal's state does
    /// and does not establish, and nothing more.
    private struct Words {
        var glyph: Glyph = .dashedRing
        var tone: Tone = .violet
        var state = "Requested"
        var outcome: String
        var body: String

        init(action: Action, phase: ActionPhase, busy: Bool) {
            let name = action.action ?? ""
            let unconfirmed = ["drain": "Not confirmed stopped", "resume": "Not confirmed resumed",
                               "start_vm": "Outcome not observed"][name] ?? "Outcome not observed"
            switch phase {
            case .requested:
                outcome = "Not yet offered to its owner"
                body = "The collector recorded your request. The owning agent collects it on its next report; "
                    + "one that is not collected within a minute expires and does nothing."
            case .offered:
                outcome = "Offered, no receipt yet"
                body = "The owning agent was handed the request and has not answered. Nothing says it was carried out."
            case .reported:
                outcome = unconfirmed
                switch name {
                case "drain":
                    body = "Your request was delivered and the pause marker is written. "
                        + (busy ? "The runner is still working and still polling. " : "")
                        + "This screen changes only when the watchdog says the unit stopped."
                case "resume":
                    body = "Your request was delivered and its owner answered. This screen changes only when the "
                        + "owner reports the marker gone."
                case "start_vm":
                    state = "Boot requested"
                    body = "The owner accepted the start. That is a receipt, not recovery: nothing here has seen the "
                        + "runner online or a job picked up."
                default:
                    body = "Its owner answered. Nothing has observed the outcome."
                }
            case .confirmed:
                (glyph, tone, state) = (.check, .blue, "Confirmed")
                outcome = ["drain": "Stopped", "resume": "Resumed", "start_vm": "Service restored",
                           "cancel_run": "The forge cancelled the run"][name] ?? "Done"
                body = name == "cancel_run" ? "The forge answered the request. Its jobs leave the queue on the next poll."
                    : "The owning tool reports it, not this app."
            case .refused:
                (glyph, tone, state) = (.triangle, .orange, "Refused")
                outcome = "Nothing was done"
                body = "The collector recorded the request and refused it. The journal keeps the refusal."
            case .expired:
                (glyph, tone, state) = (.triangle, .orange, "Expired")
                outcome = "Never delivered"
                body = "No agent collected the request within its minute, so nothing was done. Send it again if it is still wanted."
            case .uncertain:
                (glyph, tone, state) = (.diamond, .orange, "Uncertain")
                outcome = "Outcome not observed"
                body = "An effect may have happened and the collector cannot say. It is not replayed; inspect before retrying."
            case .closed:
                (glyph, tone, state) = (.ring, .neutral, action.state.replacingOccurrences(of: "_", with: " ").capitalized)
                outcome = "The journal has closed it"
                body = "No further observation is expected for this action."
            }
        }
    }

    // MARK: - What is known

    @ViewBuilder
    private func known(_ action: Action, runner: Snapshot.Runner?, fleet: Fleet, clock: Clock) -> some View {
        let journal = fleet.journal(action: actionID)
        if let page = journal.value {
            let steps = action.action == "drain" || action.action == "resume"
                ? JournalStep.runnerControl(events: page.events, action: action, runner: runner,
                                    receipt: runner?.pause?.actionID == actionID ? runner?.pause?.receipt : nil,
                                    busy: busy(runner, fleet.snapshot.value, clock))
                : JournalStep.steps(events: page.events, action: action, brief: true)
            StepColumn(steps: steps)
        } else if journal.freshness.missed > 0 {
            EmptyRow(text: "The action's journal could not be read.", glyph: .triangle, tone: .orange)
        }
    }

    /// "Busy at last probe: plurx #1352 heavy-test, 11 min in, p50 17 min."
    private func busy(_ runner: Snapshot.Runner?, _ snapshot: Snapshot?, _ clock: Clock) -> String? {
        guard let runner, (runner.busy ?? 0) > 0 else { return nil }
        guard let job = snapshot?.jobs.running.first(where: { $0.runner == runner.name }) else { return "Busy at last probe." }
        var text = "Busy at last probe: " + [Format.shortRepo(job.repo), job.pr ?? "", job.name].filter { !$0.isEmpty }.joined(separator: " ")
        if let started = job.started { text += ", \(clock.since(started)) in" }
        if let p50 = job.p50 { text += ", p50 \(Span.text(p50))" }
        return text + "."
    }

    // MARK: - Rows under the journal

    private func caution(_ text: String) -> some View {
        VStack(spacing: 0) {
            HStack(alignment: .top, spacing: 12) {
                GlyphMark(glyph: .triangle, tone: .orange, size: 12).padding(.top, 3)
                Text(text).fleetFont(.detail).foregroundStyle(Palette.secondary)
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 14)
            .frame(maxWidth: .infinity, alignment: .leading)
            Hairline()
        }
    }

}

/// The control that undoes it: a drain that still stands can be cancelled, while the runner's owner
/// offers the resume.
private struct UndoBar: View {
    @Environment(Fleet.self) private var fleet: Fleet?
    @Environment(Controls.self) private var controls
    @Environment(Account.self) private var account: Account?
    let actionID: String

    var body: some View {
        if let fleet, let account, let action = fleet.action(actionID).value?.action, action.action == "drain",
           let runner = fleet.snapshot.value?.runners.first(where: { $0.name == action.target?["target"]?.string }),
           runner.pause?.actionID == actionID, (runner.controls ?? []).contains("resume") {
            let draining = runner.draining == true
            VStack(spacing: 8) {
                SheetButton(title: draining ? "Cancel drain (Resume)" : "Resume", systemImage: "play", kind: .tonal) {
                    controls.ask(ControlSpecs.resume(runner, probeAge: nil, account: account))
                }
                .accessibilityIdentifier("action.undo")
                Text(draining ? "Removes the marker. The runner keeps taking jobs; nothing is restarted."
                    : "Removes the marker and starts the runner unit again.")
                    .fleetFont(.caption).foregroundStyle(Palette.secondary).multilineTextAlignment(.center)
            }
            .padding(.horizontal, 16)
            .padding(.top, 12)
            .padding(.bottom, 6)
            .frame(maxWidth: .infinity)
            .background(Palette.bar.ignoresSafeArea(edges: .bottom))
            .overlay(alignment: .top) { Hairline() }
        }
    }
}

/// Steps as a column joined by a rule: ticked and solid when recorded, dashed and dotted when not
/// observed.
struct StepColumn: View {
    let steps: [JournalStep]

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            ForEach(Array(steps.enumerated()), id: \.element.id) { index, step in
                let last = index == steps.count - 1
                HStack(alignment: .top, spacing: 12) {
                    VStack(spacing: 4) {
                        GlyphMark(glyph: step.observed ? .check : .dashedRing, tone: step.observed ? .blue : .violet, size: 14)
                            .padding(.top, 5)
                        if !last {
                            if step.observed {
                                Rectangle().fill(Palette.outline).frame(width: 2).frame(maxHeight: .infinity)
                            } else {
                                Line().stroke(Palette.outline, style: StrokeStyle(lineWidth: 2, dash: [2, 3]))
                                    .frame(width: 2).frame(maxHeight: .infinity)
                            }
                        }
                    }
                    .frame(width: 18)
                    VStack(alignment: .leading, spacing: 3) {
                        HStack(alignment: .firstTextBaseline) {
                            Text(step.name).fleetFont(.detail, weight: .medium, mono: true)
                                .foregroundStyle(step.observed ? Palette.blueText : Palette.violetText)
                            Spacer(minLength: 8)
                            Text(step.at.map { Format.clock($0, seconds: true) }
                                ?? (step.observed ? "recorded" : step.name == "unit stop" ? "waiting" : "not observed"))
                                .fleetFont(.legend, mono: true).foregroundStyle(Palette.tertiary)
                        }
                        if !step.detail.isEmpty {
                            Text(step.detail).fleetFont(.detail).foregroundStyle(Palette.secondary)
                        }
                    }
                    .padding(.bottom, 16)
                }
                .accessibilityElement(children: .combine)
                .accessibilityLabel("\(step.name), \(step.observed ? "recorded" : "not observed"). \(step.detail)")
            }
        }
        .padding(.horizontal, 16)
        .padding(.top, 14)
    }

    private struct Line: Shape {
        func path(in rect: CGRect) -> Path {
            Path { path in
                path.move(to: CGPoint(x: rect.midX, y: rect.minY))
                path.addLine(to: CGPoint(x: rect.midX, y: rect.maxY))
            }
        }
    }
}
