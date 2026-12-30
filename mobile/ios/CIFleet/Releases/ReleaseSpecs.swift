import CIFleetKit

/// The releases controls' sheets: the console's three review sheets (ui/page-releases.js).
extension ControlSpecs {
    /// - Parameter only: the platforms to start ticked, for a retry or a rebuild.
    static func releaseBuild(_ app: ReleaseApp, view: ReleasesView, only: [String]? = nil, account: Account) -> ConfirmSpec {
        let ticked = Set(app.plan(only: only).platforms.map(\.id))
        var spec = releaseSheet(app, view: view, ticked: ticked, account: account)
        spec.revise = { releaseSheet(app, view: view, ticked: $0, account: account) }
        return spec
    }

    private static func releaseSheet(_ app: ReleaseApp, view: ReleasesView, ticked: Set<String>, account: Account) -> ConfirmSpec {
        let review = ReleaseReview(app: app, view: view, only: Array(ticked))
        var facts = [ConfirmSpec.Fact(name: "From", value: review.from)]
        if !review.goesTo.isEmpty { facts.append(.init(name: "Goes to", value: review.goesTo)) }
        facts += [.init(name: "Wait", value: review.wait, tone: review.waitsForSigning ? .orange : .neutral), signedAs(account)]
        var spec = ConfirmSpec(
            title: "Build \(app.name) now",
            explanation: review.lead,
            facts: facts,
            notes: review.blocked.map { [.init(glyph: .triangle, tone: .orange, title: "Cannot be built now", detail: $0)] } ?? [],
            reasonLabel: review.reasonRequired ? "Reason (required, recorded in the journal)"
                : "Reason (optional, recorded in the journal)",
            footnote: "Shows as requested until the upload is recorded. The Journal records who asked.",
            choices: review.blocked != nil ? [] : [.init(title: review.confirm, needsReason: review.reasonRequired) {
                review.request(app: app, reason: $0, as: account.device)
            }],
            told: { _ in .init(title: "Requested", detail: "It shows as requested until the upload is recorded.",
                               glyph: .dashedRing, tone: .violet) })
        spec.checks = app.platforms.map { platform in
            let waiting = platform.waiting ?? 0
            let detail = platform.build.map { waiting > 0 ? "\(ReleaseText.plural(waiting, "change")) since \($0)" : platform.isUnsure ? "Not known since \($0)" : "No change since \($0)" }
                ?? "First recorded build"
            return ConfirmSpec.Check(id: platform.id, title: ReleaseText.platform(platform.id), detail: detail)
        }
        spec.ticked = ticked
        return spec
    }

    static func releaseCancel(_ app: ReleaseApp, request: Int, account: Account) -> ConfirmSpec {
        ConfirmSpec(
            title: "Cancel the \(app.name) build request",
            explanation: "It has not started, so nothing has been built.",
            facts: [signedAs(account)],
            footnote: "The Journal records who cancelled it.",
            choices: [.init(title: "Cancel request", kind: .caution) { .releaseCancel(id: request, name: app.name, reason: $0) }],
            keep: "Keep the request",
            told: { _ in .init(title: "Cancelled", detail: "Nothing was built.") })
    }

    static func releasePause(_ app: ReleaseApp, kind: String, account: Account) -> ConfirmSpec {
        let resume = app.pauses?[kind]?.isPaused == true
        let what = kind == "automatic" ? "automatic builds" : "sending to external testers"
        let verb = resume ? "Resume" : "Pause"
        let applies = "Applies once the signing Mac confirms it, usually within a minute."
        return ConfirmSpec(
            title: "\(verb) \(what) for \(app.name)?",
            explanation: resume ? "What waited goes out on the next normal run."
                : kind == "automatic" ? "Nothing is built on its own until you resume. You can still build from here."
                : "New builds still reach internal testers. A build Apple is already reviewing is not withdrawn.",
            facts: [signedAs(account)],
            footnote: applies,
            choices: [.init(title: verb) { .releasePause(app: app.id, name: app.name, kind: kind, paused: !resume, reason: $0) }],
            told: { _ in .init(title: resume ? "Resuming" : "Pausing", detail: applies, glyph: .dashedRing, tone: .violet) })
    }
}
