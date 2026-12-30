import CIFleetKit
import SwiftUI

/// One incident: its cause and impact, the next useful action, and the journal of what was tried
/// (png/IOSIncident.png).
struct IncidentView: View {
    @Environment(Navigator.self) private var navigator
    let incidentID: String

    var body: some View {
        FleetScreen(needs: { [$0.incident(incidentID), $0.snapshot, $0.operations, $0.capacity] }) { fleet, clock in
            let attention = fleet.attention.value
            let detail = fleet.incident(incidentID).value
            // The attention item that holds this incident: one per pool, across repositories.
            let item = attention?.items.first { ($0.incidentIDs ?? [$0.id]).contains(incidentID) }
            if let detail {
                let incident = detail.incident
                head(incident, item, attention, clock)
                SectionHeading(title: "Cause and impact")
                if let pool = item?.pool, let snapshot = fleet.snapshot.value {
                    PoolFacts(pool: pool, snapshot: snapshot,
                              members: members(item, fleet.operations.value, incident), repo: incident.resource?["repo"]?.string)
                    Coverage(capacity: fleet.capacity.value, incident: incident)
                } else {
                    EvidenceFacts(incident: incident, clock: clock)
                }
                SectionHeading(title: "Next useful action")
                NextAction(plans: detail.plans ?? [], control: item?.control, snapshot: fleet.snapshot.value, clock: clock)
                closing
                let actions = detail.actions ?? []
                SectionHeading(title: "Action journal",
                               trailing: actions.count == 1 ? Format.shortAction(actions[0].actionID) : "\(actions.count)")
                if actions.isEmpty {
                    EmptyRow(text: "No action is recorded against this incident.", glyph: .ring, tone: .neutral)
                }
                ForEach(actions) { action in
                    Button { navigator.push(.action(action.actionID)) } label: {
                        (Text(action.title + " · ")
                            + Text(action.state.replacingOccurrences(of: "_", with: " ")).foregroundStyle(Palette.violetText))
                            .fleetFont(.link)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(.horizontal, 16).padding(.top, 14)
                    }
                    .buttonStyle(.plain)
                    ActionSteps(actionID: action.actionID, action: action, brief: true)
                }
            }
        }
        .detailBar("Incident", copy: incidentID, noun: "incident ID", link: Deeplink(destination: .now, path: [.incident(incidentID)]))
    }

    @ViewBuilder
    private func head(_ incident: Incident, _ item: Attention.Item?, _ attention: Attention?, _ clock: Clock) -> some View {
        let open = incident.lifecycle == "open"
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 8) {
                Chip(text: incident.kind.replacingOccurrences(of: "_", with: " "),
                     glyph: Glyph(item?.glyph ?? "triangle"), tone: Tone(item?.tone ?? "orange"))
                Chip(text: open ? "open \(clock.since(incident.firstSeenAt))"
                    : "\(incident.lifecycle ?? "closed") \(clock.since(incident.clearedAt)) ago")
            }
            CodeText(item?.headline ?? item?.title ?? incident.kind.replacingOccurrences(of: "_", with: " ").capitalized,
                     style: .headline, weight: .semibold, codeWeight: .semibold)
                .accessibilityAddTraits(.isHeader)
            Text(evidence(attention, clock)).fleetFont(.caption).foregroundStyle(Palette.secondary)
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 16)
        .frame(maxWidth: .infinity, alignment: .leading)
        Hairline()
    }

    private func evidence(_ attention: Attention?, _ clock: Clock) -> String {
        var parts = ["Evidence committed \(clock.since(attention?.committedAt)) ago"]
        if let sources = attention?.sources, let reporting = sources.reporting, let expected = sources.expected {
            let silent = (sources.silent ?? []).map { "\($0) agent silent" }.joined(separator: ", ")
            parts.append("sources \(reporting) of \(expected)" + (silent.isEmpty ? "" : " (\(silent))"))
        }
        return parts.joined(separator: " · ")
    }

    /// Every incident the item groups, as Operations lists them now; this one alone until that is read.
    private func members(_ item: Attention.Item?, _ operations: OperationsView?, _ incident: Incident) -> [Incident] {
        let ids = item?.incidentIDs ?? [incidentID]
        let found = (operations?.incidents ?? []).filter { ids.contains($0.incidentID) }
        return found.isEmpty ? [incident] : found
    }

    private var closing: some View {
        VStack(spacing: 0) {
            HStack(alignment: .top, spacing: 12) {
                GlyphMark(glyph: .triangle, tone: .orange, size: 12).padding(.top, 3)
                Text("This incident closes on evidence, not on a receipt. An agent receipt or an online "
                    + "registration does not establish that service is restored.")
                    .fleetFont(.detail).foregroundStyle(Palette.secondary)
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 14)
            .frame(maxWidth: .infinity, alignment: .leading)
            Hairline()
        }
    }
}

/// A pool incident's facts: the pool, the runners behind it, what waits on it and the pull requests held.
private struct PoolFacts: View {
    @Environment(Navigator.self) private var navigator
    let pool: String
    let snapshot: Snapshot
    let members: [Incident]
    let repo: String?

    var body: some View {
        let row = snapshot.pools.first { $0.name == pool }
        let runners = snapshot.runners.filter { (row?.runners ?? []).contains($0.name) }
        FactRow(name: "Pool") {
            Text(row.map { "registered \($0.registered ?? 0) · online \($0.online ?? 0)" } ?? "not in the snapshot")
        }
        ForEach(runners) { runner in
            FactRow(name: "Runner") {
                Text(runner.name + (runner.alias.map { " on \($0)" } ?? "")
                    + ((runner.offlineReason ?? "").isEmpty ? "" : ", \(runner.offlineReason ?? "")"))
            }
        }
        FactRow(name: "Waiting") {
            let waiting = row?.waiting ?? 0
            Button("\(waiting) \(waiting == 1 ? "job" : "jobs")" + (row?.oldestWait.map { ", oldest \(Span.text($0))" } ?? "")) {
                navigator.open(Deeplink(destination: .jobs))
            }
            .foregroundStyle(Palette.blueText)
        }
        let held = pulls
        if !held.isEmpty {
            FactRow(name: "PRs held") { Text(held.joined(separator: ", ")) }
        }
    }

    /// "#1340, #1347, curator #212": this incident's repository bare, the others by name.
    private var pulls: [String] {
        var seen: [String] = []
        // This incident's repository first, as the rendering lists them.
        for incident in members.sorted(by: { ($0.resource?["repo"]?.string == repo ? 0 : 1) < ($1.resource?["repo"]?.string == repo ? 0 : 1) }) {
            guard case .array(let rows)? = incident.impact?["prs"] else { continue }
            for row in rows {
                guard case .array(let pair) = row, pair.count == 2, let name = pair[0].string, let number = pair[1].string
                else { continue }
                let text = name == repo ? number : "\(Format.shortRepo(name)) \(number)"
                if !seen.contains(text) { seen.append(text) }
            }
        }
        return seen
    }
}

/// How many physical hosts stand behind the incident's pool, when the capacity view knows and the
/// answer is one: losing that host is losing the pool.
private struct Coverage: View {
    let capacity: CapacityView?
    let incident: Incident

    var body: some View {
        if let row = capacity?.items.first(where: {
            $0.repo == incident.resource?["repo"]?.string && .array(($0.labels ?? []).map(JSONValue.string)) == incident.resource?["labels"]
        }), row.knownPhysicalHosts == 1 {
            FactRow(name: "Coverage") {
                StateWord(glyph: .triangle, tone: .orange,
                          text: "hangs on one physical host" + ((row.hostExcerpt ?? []).first.map { ", \($0)" } ?? ""))
            }
        }
    }
}

/// Any other incident: what its resource is and when its evidence was last confirmed.
private struct EvidenceFacts: View {
    let incident: Incident
    let clock: Clock

    var body: some View {
        if let agent = incident.resource?["agent"]?.string {
            FactRow(name: "Agent") { Text(agent).fleetFont(.link, mono: true) }
        }
        if let host = incident.resource?["host"]?.string {
            FactRow(name: "Host") { Text(host).fleetFont(.link, mono: true) }
        }
        if let last = incident.evidence?["last_received_at"]?.int {
            FactRow(name: "Last report") { Text("\(clock.since(last, precise: true)) ago") }
        }
        FactRow(name: "Evidence") { Text(incident.evidenceQuality ?? "unknown") }
        FactRow(name: "Last confirmed") { Text("\(clock.since(incident.lastConfirmedAt)) ago") }
    }
}

private struct NextAction: View {
    let plans: [IncidentDetail.Plan]
    let control: Attention.Control?
    let snapshot: Snapshot?
    let clock: Clock

    var body: some View {
        if plans.isEmpty {
            VStack(alignment: .leading, spacing: 10) {
                Text(control == nil ? "Nothing here can act on it"
                    : "\(control?.title ?? "A control") is offered by its owner")
                    .fleetFont(.rowTitle, weight: .semibold)
                Text("No guarded recovery is registered for this incident's runners"
                    + (control == nil ? "." : ", so no plan with checked preconditions exists. The control is unguarded."))
                    .fleetFont(.detail).foregroundStyle(Palette.secondary)
                if let control {
                    ControlOffer(title: control.title ?? control.action, systemImage: "play", kind: .primary) {
                        ControlSpecs.offered(control, snapshot: snapshot, account: $0)
                    }
                }
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 14)
            .frame(maxWidth: .infinity, alignment: .leading)
            Hairline()
        }
        ForEach(plans) { PlanBlock(plan: $0, clock: clock) }
    }
}

private struct PlanBlock: View {
    @Environment(Fleet.self) private var fleet: Fleet?
    let plan: IncidentDetail.Plan
    let clock: Clock

    var body: some View {
        if let fleet {
            let feed = fleet.recoveryPlan(plan.resourceID)
            VStack(alignment: .leading, spacing: 10) {
                Text("Guarded \(plan.operation == "start_vm" ? "start" : (plan.operation ?? "recovery").replacingOccurrences(of: "_", with: " ")) of \(plan.name ?? plan.resourceID)")
                    .fleetFont(.rowTitle, weight: .semibold)
                if let current = feed.value {
                    let refusals = current.refusals?.count ?? 0
                    Text([(current.effect ?? "").trimmingCharacters(in: CharacterSet(charactersIn: ". ")), "Plan is current for \(clock.until(current.validUntil))",
                          "policy \(current.mode ?? "unknown")", refusals == 0 ? "no refusals" : "\(refusals) refusals"]
                        .filter { !$0.isEmpty }.joined(separator: " · "))
                        .fleetFont(.detail).foregroundStyle(Palette.secondary)
                } else if feed.freshness.missed > 0 {
                    Text("The plan could not be read.").fleetFont(.detail).foregroundStyle(Palette.orangeText)
                }
                ControlOffer(title: "Review recovery plan", kind: .primary) {
                    ControlSpecs.guardedStart(plan, feed: feed, clock: clock, account: $0)
                }
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 14)
            .frame(maxWidth: .infinity, alignment: .leading)
            .watching([feed])
            Hairline()
        }
    }
}
