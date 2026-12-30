import CIFleetKit
import SwiftUI

struct OperationsList: View {
    @Environment(Navigator.self) private var navigator

    var body: some View {
        FleetScreen(needs: { fleet in [fleet.operations] }) { fleet, clock in
            if let view = fleet.operations.value {
                ReadLine(text: "Committed \(clock.since(view.committedAt)) ago"
                    + (view.observationStale == true ? ", and the collector calls that observation stale." : "."))
                SectionHeading(title: "Incidents", trailing: view.total.map(String.init) ?? "\(view.incidents.count)")
                if view.incidents.isEmpty { EmptyRow(text: "No incident is open.") }
                ForEach(view.incidents) { incident in row(incident, clock) }
                if view.truncated == true {
                    EmptyRow(text: "The list is cut off; more incidents are open than shown.", glyph: .triangle,
                             tone: .orange)
                }
                facts(view)
                sources(view)
            }
        }
    }

    /// What the incident is about, as its resource names it: a pool's labels in a repository, an agent, a host.
    private func resource(_ incident: Incident) -> String {
        var parts: [String] = []
        if case .array(let labels)? = incident.resource?["labels"] {
            parts.append(Format.pool(labels: labels.compactMap(\.string)))
        }
        for key in ["repo", "agent", "host"] {
            if let value = incident.resource?[key]?.string { parts.append(key == "repo" ? Format.shortRepo(value) : value) }
        }
        return parts.filter { !$0.isEmpty }.joined(separator: " · ")
    }

    private func row(_ incident: Incident, _ clock: Clock) -> some View {
        let severity = incident.severity ?? ""
        let glyph: Glyph = severity == "blocking" ? .diamond : severity == "warn" ? .triangle : .ring
        return NavigationRow(glyph: glyph, tone: glyph == .ring ? .neutral : .orange) {
            navigator.push(.incident(incident.incidentID))
        } lines: {
            Text((incident.kind).replacingOccurrences(of: "_", with: " ")).fleetFont(.rowTitle, weight: .medium)
            Text([resource(incident), severity, incident.lifecycle ?? "", "first seen \(clock.since(incident.firstSeenAt)) ago"]
                .filter { !$0.isEmpty }.joined(separator: " · "))
                .fleetFont(.detail).foregroundStyle(Palette.secondary)
        } trailing: {}
        .accessibilityElement(children: .combine)
        .accessibilityAddTraits(.isButton)
    }

    @ViewBuilder
    private func facts(_ view: OperationsView) -> some View {
        SectionHeading(title: "Evidence")
        let coverage = view.coverage.flatMap { value -> [String: JSONValue]? in
            if case .object(let fields) = value { fields } else { nil }
        }
        if let coverage, case .bool(let complete)? = coverage["complete"] {
            Fact(name: "Coverage complete", value: complete ? "yes" : "no")
        }
        if let missing = coverage?["missing_source_count"]?.int {
            Fact(name: "Sources missing", value: String(missing))
        }
        Fact(name: "Open incidents", value: count(view.counts?.openIncidents))
        Fact(name: "Retained events", value: count(view.counts?.retainedEvents))
        Fact(name: "Retained actions", value: count(view.counts?.retainedActions))
        Fact(name: "Journal complete", value: view.journalComplete.map { $0 ? "yes" : "no" } ?? "–")
    }

    @ViewBuilder
    private func sources(_ view: OperationsView) -> some View {
        let sources = view.sources ?? [:]
        SectionHeading(title: "Sources by quality", trailing: "\(view.sourcesTotal ?? sources.count)")
        if sources.isEmpty { EmptyRow(text: "The collector sent no sources.", glyph: .ring, tone: .neutral) }
        let byQuality = Dictionary(grouping: sources.values) { $0.quality ?? "not stated" }
        ForEach(byQuality.keys.sorted(), id: \.self) { quality in
            let group = byQuality[quality] ?? []
            let notOK = group.filter { $0.status != "ok" }.count
            Fact(name: quality.replacingOccurrences(of: "_", with: " "),
                 value: "\(group.count)" + (notOK > 0 ? " · \(notOK) not ok" : ""))
        }
        if view.sourcesTruncated == true {
            EmptyRow(text: "Only part of the source list is shown.", glyph: .triangle, tone: .orange)
        }
    }
}
