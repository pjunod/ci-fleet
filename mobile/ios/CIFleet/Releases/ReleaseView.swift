import CIFleetKit
import SwiftUI

/// One app's test builds: what waits, the controls, who has it, and what went into each build.
struct ReleaseView: View {
    let appID: String
    @Environment(Fleet.self) private var fleet: Fleet?
    @State private var allBuilds = false

    private static let buildsShown = 6

    var body: some View {
        FleetScreen(needs: { fleet in [fleet.releases] }) { fleet, _ in
            if let view = fleet.releases.value {
                if let app = view.apps.first(where: { $0.id == appID }) {
                    content(app, view: view)
                } else {
                    EmptyRow(text: "The collector lists no app called \(appID).", glyph: .ring, tone: .neutral)
                }
            }
        }
        .detailBar(fleet?.releases.value?.apps.first { $0.id == appID }?.name ?? "Releases")
    }

    @ViewBuilder
    private func content(_ app: ReleaseApp, view: ReleasesView) -> some View {
        ReadLine(text: summary(app, view: view))
        if let error = app.error, !error.isEmpty { Notice(glyph: .triangle, title: "This app's record has a problem", detail: error) }
        if let failure = app.failure { failed(failure, app: app, view: view) }
        waiting(app, view: view)
        build(app, view: view)
        if app.isBuildable { before(app, view: view) }
        holders(app, view: view)
        history(app, view: view)
    }

    private func summary(_ app: ReleaseApp, view: ReleasesView) -> String {
        let count = app.waitingCount ?? app.waiting?.count ?? 0
        if count > 0, let oldest = app.oldestAt ?? app.waiting?.compactMap(\.at).min() {
            return "\(ReleaseText.plural(count, "change")) \(count == 1 ? "is" : "are") merged but not in any build. "
                + "The oldest has waited \(Span.text(view.generated - oldest))."
        }
        if app.isCurrent { return "Every merged change is in a build." }
        return app.isReported ? "Not every platform is known right now." : "No upload record yet, so what is waiting is unknown."
    }

    @ViewBuilder
    private func failed(_ failure: ReleaseApp.Failure, app: ReleaseApp, view: ReleasesView) -> some View {
        Hairline()
        VStack(alignment: .leading, spacing: 8) {
            StateWord(glyph: .diamond, tone: .orange, text: "Did not go out", style: .rowTitle)
            Text("\(ReleaseText.platforms(failure.platforms)) · \(ReleaseText.when(failure.at, now: view.generated)). "
                 + (failure.platforms.count < app.platforms.count ? "Only this has to go again." : "Nothing from this run is recorded as uploaded."))
                .fleetFont(.detail).foregroundStyle(Palette.secondary)
            if let line = failure.line, !line.isEmpty {
                Text(line).fleetFont(.detail, mono: true).textSelection(.enabled)
                    .padding(10)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(Palette.bar, in: RoundedRectangle(cornerRadius: 8))
            }
            HStack(spacing: 10) {
                if app.isBuildable, app.progress(now: view.generated) == nil {
                    ControlOffer(title: "Review retry", kind: .primary) { account in
                        ControlSpecs.releaseBuild(app, view: view, only: failure.platforms, account: account)
                    }
                }
                if let url = failure.url.flatMap(URL.init(string:)) {
                    Link(destination: url) { Text("Open log").frame(maxWidth: .infinity) }
                        .buttonStyle(FleetButtonStyle(kind: .tonal))
                }
            }
        }
        .padding(16)
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    @ViewBuilder
    private func waiting(_ app: ReleaseApp, view: ReleasesView) -> some View {
        let changes = app.waiting ?? []
        let next = app.nextBuild().map { $0.hasPrefix("Next ") ? "next automatic " + $0.dropFirst(5) : $0 }
        SectionHeading(title: "Waiting for a build", trailing: next)
        if changes.isEmpty {
            EmptyRow(text: app.isCurrent ? "Nothing is waiting." : app.isReported ? "Not known for every platform."
                        : "Unknown until the first upload is recorded.",
                     glyph: app.isCurrent ? .check : .ring, tone: app.isCurrent ? .blue : .neutral)
        }
        ForEach(changes) { change in
            let platforms = change.platforms ?? []
            let reach = platforms.count == app.platforms.count && platforms.count > 1 ? "All platforms" : ReleaseText.platforms(platforms)
            RowFrame {
                ChangeNumber(change: change).frame(width: 52, alignment: .leading)
                VStack(alignment: .leading, spacing: 2) {
                    Text(change.title).fleetFont(.rowTitle, weight: .medium)
                    Text("\(reach) · merged \(ReleaseText.when(change.at, now: view.generated))")
                        .fleetFont(.detail).foregroundStyle(Palette.secondary)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
    }

    @ViewBuilder
    private func build(_ app: ReleaseApp, view: ReleasesView) -> some View {
        let busy = app.progress(now: view.generated)
        SectionHeading(title: "Build now")
        VStack(alignment: .leading, spacing: 10) {
            if let busy {
                StateWord(glyph: .dashedRing, tone: .violet, text: busy)
            } else {
                Text(said(app)).fleetFont(.link)
            }
            if app.request == nil, let last = app.lastRequest, ["expired", "unconfirmed", "cancelled"].contains(last.state) {
                Text("Last request, \(ReleaseText.when(last.stateAt, now: view.generated)): \(last.state). \(last.detail ?? "")")
                    .fleetFont(.detail).foregroundStyle(Palette.secondary)
            }
            ForEach(applied(app), id: \.self) { line in
                Text(line).fleetFont(.detail).foregroundStyle(Palette.orangeText)
            }
            if busy == nil, app.isBuildable {
                if app.hasSomethingToBuild {
                    ControlOffer(title: "Review build", kind: .primary) { account in
                        ControlSpecs.releaseBuild(app, view: view, account: account)
                    }
                    .accessibilityIdentifier("release.review")
                } else if app.canRebuild == true {
                    ControlOffer(title: "Build anyway") { account in
                        ControlSpecs.releaseBuild(app, view: view, only: app.platforms.map(\.id), account: account)
                    }
                }
            }
            if let request = app.request, request.state == "queued" {
                ControlOffer(title: "Cancel request") { account in
                    ControlSpecs.releaseCancel(app, request: request.id, account: account)
                }
            }
            if let pause = app.pauses?["automatic"] {
                pauseOffer(app, kind: "automatic", title: pause.isPaused ? "Resume automatic builds" : "Pause automatic builds")
            }
            if let pause = app.pauses?["external"] {
                pauseOffer(app, kind: "external", title: pause.isPaused ? "Resume external testers" : "Pause external testers")
            }
        }
        .padding(16)
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func pauseOffer(_ app: ReleaseApp, kind: String, title: String) -> some View {
        ControlOffer(title: title) { account in ControlSpecs.releasePause(app, kind: kind, account: account) }
    }

    private func said(_ app: ReleaseApp) -> String {
        guard app.isBuildable else {
            let blocked = app.blocked ?? ""
            return blocked.isEmpty ? "This app cannot be built from here." : blocked
        }
        if app.hasSomethingToBuild {
            let skips = !app.hasWaiting || app.pauses?["automatic"]?.isPaused == true ? "" : app.nextAt.map { "Skips the wait until \(Format.clock($0)). " } ?? ""
            return skips + "You review what goes out first."
        }
        return app.isCurrent ? "Nothing has changed, so a build would be identical."
            : "It is not known whether anything has changed since the last build."
    }

    /// The pauses that are not simply on, each with who asked and why.
    private func applied(_ app: ReleaseApp) -> [String] {
        [("automatic", "Automatic builds"), ("external", "Sending to external testers")].compactMap { kind, word in
            guard let pause = app.pauses?[kind], pause.state != "on" else { return nil }
            var line = "\(word): " + (["paused": "paused", "pausing": "pausing, waiting for the signing Mac",
                                       "resuming": "resuming, waiting for the signing Mac"][pause.state] ?? pause.state)
            if let actor = pause.actor, !actor.isEmpty { line += " by \(actor)" }
            if let reason = pause.reason, !reason.isEmpty { line += ". \(reason)" }
            return line
        }
    }

    @ViewBuilder
    private func before(_ app: ReleaseApp, view: ReleasesView) -> some View {
        SectionHeading(title: "Before you build")
        FactRow(name: "Tests on main") {
            switch app.main?.state {
            case "success": StateWord(glyph: .check, tone: .blue, text: "Passing")
            case "failure": StateWord(glyph: .diamond, tone: .orange, text: "Failing")
            case "pending": StateWord(glyph: .ring, tone: .neutral, text: "Still running")
            case .some: StateWord(glyph: .ring, tone: .neutral, text: "None for this commit")
            case nil: StateWord(glyph: .ring, tone: .neutral, text: "Not read yet")
            }
        }
        if app.main?.state == "failure", let failing = app.main?.failing {
            Text(failing.joined(separator: ", ")).fleetFont(.detail).foregroundStyle(Palette.secondary)
                .padding(.horizontal, 16).padding(.vertical, 8)
        }
        FactRow(name: "Signing Mac") {
            let words = view.signingWords
            StateWord(glyph: words.online ? .dot : .ring, tone: words.online ? .blue : .neutral,
                      text: words.online ? words.busy.map { "Online, building \($0)" } ?? "Online, free" : words.word)
        }
    }

    @ViewBuilder
    private func holders(_ app: ReleaseApp, view: ReleasesView) -> some View {
        let asked = app.pauses?["external"] == nil ? nil : view.testers?.checked.map { "Apple asked \(Span.text(view.generated - $0)) ago" }
        SectionHeading(title: "Who has it", trailing: asked)
        ForEach(app.platforms) { platform in
            RowFrame(minHeight: 44) {
                Text(ReleaseText.platform(platform.id)).fleetFont(.link).foregroundStyle(Palette.secondary)
                    .frame(width: 100, alignment: .leading)
                VStack(alignment: .leading, spacing: 2) {
                    if let build = platform.build {
                        Text(String(build)).fleetFont(.link, weight: .semibold, mono: true)
                        let testers = ReleaseText.testers(platform.testers)
                        if !testers.isEmpty { Text(testers).fleetFont(.detail).foregroundStyle(Palette.secondary) }
                    } else {
                        Text("No upload record").fleetFont(.link).foregroundStyle(Palette.secondary)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            .accessibilityElement(children: .combine)
        }
    }

    @ViewBuilder
    private func history(_ app: ReleaseApp, view: ReleasesView) -> some View {
        let builds = app.builds ?? []
        SectionHeading(title: "Builds and what went in")
        if builds.isEmpty { EmptyRow(text: "No upload record.", glyph: .ring, tone: .neutral) }
        ForEach(allBuilds ? builds : Array(builds.prefix(Self.buildsShown))) { build in
            buildRow(build, app: app, now: view.generated)
        }
        if builds.count > Self.buildsShown {
            LinkRow(title: allBuilds ? "Newest only" : "All builds") { allBuilds.toggle() }
        }
    }

    private func buildRow(_ build: ReleaseApp.Build, app: ReleaseApp, now: Int) -> some View {
        let order = app.platforms.map(\.id)
        let included = order.filter { build.platforms.keys.contains($0) }
        let since = Set(included.compactMap { build.platforms[$0] ?? nil })
        let changes = build.changes ?? []
        let touched = order.filter { id in build.touched?.contains(id) ?? changes.contains { ($0.platforms ?? []).contains(id) } }
        var said = ReleaseText.plural(build.changeCount ?? changes.count, "change")
        if touched.count < included.count {
            said += ", \(ReleaseText.platforms(touched)) only"
        } else if since.count == 1, let before = since.first {
            said += " since \(before)"
        }
        return RowFrame {
            VStack(alignment: .leading, spacing: 4) {
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    Text(String(build.build)).fleetFont(.rowTitle, weight: .semibold, mono: true)
                    Text(ReleaseText.platforms(included)).fleetFont(.link)
                }
                Text(ReleaseText.when(build.at, now: now)).fleetFont(.caption).foregroundStyle(Palette.secondary)
                if since.isEmpty {
                    Text("First build on record here").fleetFont(.detail).foregroundStyle(Palette.secondary)
                } else if changes.isEmpty {
                    StateWord(glyph: .triangle, tone: .orange, text: "No app change since the build before it")
                } else {
                    Text(said).fleetFont(.detail).foregroundStyle(Palette.secondary)
                }
                ForEach(changes) { change in
                    HStack(alignment: .firstTextBaseline, spacing: 8) {
                        Text("•").foregroundStyle(Palette.tertiary).accessibilityHidden(true)
                        Text(change.title).fleetFont(.detail)
                        Spacer(minLength: 0)
                        ChangeNumber(change: change)
                    }
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

/// `#2134`, leading to the pull request where the collector gives its address.
private struct ChangeNumber: View {
    let change: ReleaseApp.Change

    var body: some View {
        let text = change.pr.map { "#\($0)" } ?? String(change.sha.prefix(7))
        if change.pr != nil, let url = change.url.flatMap(URL.init(string:)) {
            Link(destination: url) { Text(verbatim: text).fleetFont(.detail, mono: true).foregroundStyle(Palette.blueText) }
        } else {
            Text(verbatim: text).fleetFont(.detail, mono: true).foregroundStyle(Palette.secondary)
        }
    }
}
