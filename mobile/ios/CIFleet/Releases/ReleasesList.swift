import CIFleetKit
import SwiftUI

/// Releases: the signing Mac, then one block per app with what each platform waits for.
struct ReleasesList: View {
    @Environment(Navigator.self) private var navigator
    @State private var showSilent = false

    var body: some View {
        FleetScreen(needs: { fleet in [fleet.releases] }) { fleet, _ in
            if let view = fleet.releases.value {
                if view.configured == false {
                    EmptyRow(text: "No apps are set up on this collector yet.", glyph: .ring, tone: .neutral)
                } else {
                    content(view)
                }
            }
        }
    }

    @ViewBuilder
    private func content(_ view: ReleasesView) -> some View {
        SigningLine(words: view.signingWords).padding(.horizontal, 16).padding(.vertical, 12)
        ForEach(view.reporting) { block($0, view: view) }
        let silent = view.notReporting
        if !silent.isEmpty {
            Hairline()
            Button { showSilent.toggle() } label: {
                HStack(spacing: 8) {
                    GlyphMark(glyph: .ring, tone: .neutral, size: 12)
                    Text("\(ReleaseText.plural(silent.count, "app")) not reporting yet")
                        .fleetFont(.detail, weight: .medium).foregroundStyle(Palette.secondary)
                }
                .padding(.horizontal, 16)
                .frame(maxWidth: .infinity, minHeight: 44, alignment: .leading)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityIdentifier("releases.silent")
            if showSilent {
                ForEach(silent) { block($0, view: view) }
            }
        }
    }

    @ViewBuilder
    private func block(_ app: ReleaseApp, view: ReleasesView) -> some View {
        let next = app.hasWaiting || app.pauses?["automatic"]?.isPaused == true ? app.nextBuild() : nil
        VStack(alignment: .leading, spacing: 0) {
            Hairline()
            Button { navigator.push(.release(app.id)) } label: {
                HStack(alignment: .firstTextBaseline, spacing: 12) {
                    Text(app.name).fleetFont(.headline, weight: .bold)
                    Spacer(minLength: 0)
                    VStack(alignment: .trailing, spacing: 2) {
                        if let next { Text(next) }
                        if let version = app.latestVersion { Text(version) }
                    }
                    .fleetFont(.caption).foregroundStyle(Palette.secondary)
                    Chevron()
                }
                .padding(.horizontal, 16)
                .padding(.top, 14)
                .padding(.bottom, 8)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityIdentifier("releases.app.\(app.id)")
            if let error = app.error, !error.isEmpty {
                Text(error).fleetFont(.detail).foregroundStyle(Palette.orangeText)
                    .padding(.horizontal, 16).padding(.bottom, 8)
            }
            ForEach(app.platforms) { platform in
                VStack(spacing: 0) {
                    Hairline().padding(.leading, 16)
                    HStack {
                        Text(ReleaseText.platform(platform.id)).fleetFont(.link)
                        Spacer(minLength: 8)
                        PlatformState(platform: platform)
                    }
                    .padding(.horizontal, 16)
                    .frame(minHeight: 40)
                }
                .contentShape(Rectangle())
                .onTapGesture { navigator.push(.release(app.id)) }
                .accessibilityElement(children: .combine)
            }
            actions(app, view: view)
        }
        .padding(.bottom, 4)
    }

    @ViewBuilder
    private func actions(_ app: ReleaseApp, view: ReleasesView) -> some View {
        if let progress = app.progress(now: view.generated) {
            StateWord(glyph: .dashedRing, tone: .violet, text: progress).padding(.horizontal, 16).padding(.vertical, 10)
        } else if app.failure != nil || app.hasWaiting || (app.isBuildable && app.hasSomethingToBuild) {
            HStack(spacing: 10) {
                if app.isBuildable {
                    ControlOffer(title: app.failure == nil ? "Review build" : "Review retry", kind: .primary) { account in
                        ControlSpecs.releaseBuild(app, view: view, only: app.failure?.platforms, account: account)
                    }
                    .accessibilityIdentifier("releases.review.\(app.id)")
                    ControlButton(title: "See changes") { navigator.push(.release(app.id)) }
                } else if let blocked = app.blocked, !blocked.isEmpty {
                    Text(blocked).fleetFont(.detail).foregroundStyle(Palette.secondary)
                }
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 10)
        }
    }
}

/// The signing Mac's mark and word.
struct SigningLine: View {
    let words: ReleasesView.SigningWords

    var body: some View {
        StateWord(glyph: words.online ? .dot : .ring, tone: words.online ? .blue : .neutral, text: words.line)
    }
}

/// A platform's state as a mark and a word.
struct PlatformState: View {
    let platform: ReleaseApp.Platform

    var body: some View {
        let (glyph, tone): (Glyph, Tone) = switch platform.state {
        case "waiting": (.triangle, .orange)
        case "failed": (.diamond, .orange)
        case "current": (.check, .blue)
        default: (.ring, .neutral)
        }
        StateWord(glyph: glyph, tone: tone, text: platform.stateWord)
    }
}
