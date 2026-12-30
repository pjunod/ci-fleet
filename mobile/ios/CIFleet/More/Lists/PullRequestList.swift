import CIFleetKit
import SwiftUI

struct PullRequestList: View {
    var body: some View {
        FleetScreen(needs: { fleet in [fleet.snapshot] }) { fleet, clock in
            if let snapshot = fleet.snapshot.value {
                ReadLine(text: "Read \(clock.since(snapshot.generated)) ago from the collector's snapshot.")
                PullRequestRows(snapshot: snapshot, clock: clock, freshness: fleet.snapshot.freshness)
            }
        }
    }
}

/// The open pull requests and whether each repository's were loaded at all; Jobs shows them too.
struct PullRequestRows: View {
    let snapshot: Snapshot
    let clock: Clock
    let freshness: Freshness

    var body: some View {
        let prs = snapshot.prs ?? []
        let repos = snapshot.forge?.repos ?? []
        let unloaded = repos.filter { $0.pullsLoaded != true }
        SectionHeading(title: "Pull requests", trailing: "\(prs.count)")
        if prs.isEmpty { emptyRow(repos, unloaded) }
        ForEach(prs) { pr in row(pr, clock) }
        SectionHeading(title: "Repositories", trailing: "\(repos.count)")
        if repos.isEmpty { EmptyRow(text: "No repository is watched.", glyph: .ring, tone: .neutral) }
        ForEach(repos) { repo in
            let loaded = repo.pullsLoaded == true
            ItemRow(glyph: loaded ? .check : .triangle, tone: loaded ? .blue : .orange, title: repo.name,
                    mono: true,
                    details: [loaded ? "Pull requests loaded."
                        : repo.pullsError.flatMap { $0.isEmpty ? nil : $0 } ?? "Pull requests not loaded."])
        }
    }

    @ViewBuilder
    private func emptyRow(_ repos: [Snapshot.Repo], _ unloaded: [Snapshot.Repo]) -> some View {
        if repos.isEmpty || !unloaded.isEmpty {
            EmptyRow(text: "Pull requests are not loaded for "
                + (repos.isEmpty ? "any repository." : unloaded.map { Format.shortRepo($0.name) }.joined(separator: ", ")
                    + "; this is not a count of zero."), glyph: .triangle, tone: .orange)
        } else {
            EmptyRow(text: "No pull request is open in the watched repositories.")
        }
    }

    @ViewBuilder
    private func row(_ pr: PullRequest, _ clock: Clock) -> some View {
        let state = pr.state ?? "unknown"
        let attention = pr.group == "attention"
        let checks = pr.checks.map { "checks \(count($0.passed)) of \(count($0.total)) passed" }
        let eta = pr.eta.map { "ETA \(Span.text($0))" }
        ItemRow(glyph: attention ? .triangle : pr.group == "ready" ? .check : .dot,
                       tone: attention ? .orange : .blue, title: "#\(pr.number ?? 0) \(pr.title ?? "")",
                       details: [Format.shortRepo(pr.repo) + " · " + state.replacingOccurrences(of: "_", with: " ")
                           + (pr.draft == true ? " · draft" : "") + (pr.conflict == true ? " · conflict" : "")]
                           + [checks, eta].compactMap { $0 }.joined(separator: " · ").nonEmpty,
                       trailing: pr.updatedTS.map { clock.since($0) })
        EffortControls(attribution: pr.attribution, freshness: freshness)
    }
}

struct EffortControls: View {
    let attribution: Snapshot.EffortAttribution?
    let freshness: Freshness

    var body: some View {
        let efforts = (attribution?.efforts ?? []).filter { $0.id.wholeMatch(of: /E-[0-9A-F]{10}/) != nil }
        switch attribution?.state {
        case "ambiguous": Text("Effort ownership is ambiguous").font(.caption)
        case "automated": Text("Automated pull request").font(.caption)
        case "source-only": Text("Source reference only").font(.caption)
        default:
            if efforts.isEmpty { Text("Effort · Unlinked").font(.caption) }
        }
        ForEach(efforts) { effort in
            EffortAction(effort: effort, linksCurrent: freshness.isLive && freshness.missed == 0)
        }
    }
}

private extension String {
    /// A one-element list holding this, or none when it is empty.
    var nonEmpty: [String] { isEmpty ? [] : [self] }
}

private struct EffortAction: View {
    let effort: PullRequest.Effort
    let linksCurrent: Bool
    @State private var feedback: String?

    private var links: (native: URL, dashboard: URL)? {
        guard linksCurrent, let raw = effort.url, var parts = URLComponents(string: raw),
              ["http", "https"].contains(parts.scheme ?? ""), let host = parts.host,
              host.wholeMatch(of: /[a-zA-Z0-9._:\[\]-]+/) != nil, parts.percentEncodedHost == host,
              parts.user == nil, parts.password == nil, parts.query == nil,
              ["", "/"].contains(parts.percentEncodedPath), parts.percentEncodedFragment == effort.id,
              parts.port.map({ (1...65535).contains($0) }) ?? true, let dashboard = parts.url else { return nil }
        parts.fragment = nil
        parts.path = ""
        let authority = host + (parts.port.map { ":\($0)" } ?? "")
        guard parts.string == "\(parts.scheme ?? "")://\(authority)" else { return nil }
        var native = URLComponents()
        native.scheme = "effort"
        native.host = "record"
        native.path = "/" + effort.id
        native.queryItems = [URLQueryItem(name: "origin", value: parts.string)]
        guard let link = native.url else { return nil }
        return (link, dashboard)
    }

    var body: some View {
        VStack(alignment: .leading) {
            Button {
                if let links {
                    Task {
                        if !(await UIApplication.shared.open(links.native)),
                           !(await UIApplication.shared.open(links.dashboard)) {
                            report("No browser available")
                        }
                    }
                } else {
                    UIPasteboard.general.string = effort.id
                    report("Copied " + effort.id)
                }
            } label: {
                Label((links == nil ? "Copy effort ID " : "Open effort ") + effort.id,
                      systemImage: links == nil ? "doc.on.doc" : "arrow.up.forward.app")
                    .frame(minHeight: 44)
            }
            .buttonStyle(.borderless)
            if let feedback { Text(feedback).font(.caption) }
        }
    }

    private func report(_ message: String) {
        feedback = message
        UIAccessibility.post(notification: .announcement, argument: message)
    }
}
