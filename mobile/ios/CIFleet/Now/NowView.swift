import CIFleetKit
import SwiftUI

/// Now: what needs a person, what they have in flight, and what is waiting (png/Main.png).
struct NowView: View {
    @Environment(Navigator.self) private var navigator
    let model: AttentionModel?

    var body: some View {
        TimelineView(.periodic(from: .now, by: 1)) { timeline in
            ScrollView {
                VStack(alignment: .leading, spacing: 0) {
                    NowHeader(model: model, date: timeline.date)
                    if let model {
                        content(model, at: timeline.date)
                    } else {
                        Notice(glyph: .triangle, title: "No collector is set",
                               detail: "Give the collector's address to see the fleet.")
                        LinkRow(title: "Set the collector") { navigator.open(Deeplink(destination: .more)) }
                    }
                }
            }
            .refreshable { await model?.refresh() }
        }
    }

    @ViewBuilder
    private func content(_ model: AttentionModel, at date: Date) -> some View {
        if let notice = StaleNotice(freshness: model.freshness, held: model.hasValue,
                                    sinceAnswer: model.sinceAnswer(at: date)) {
            Notice(glyph: notice.glyph, title: notice.title, detail: notice.detail)
                .accessibilityIdentifier("now.notice")
        }
        if let attention = model.value {
            VStack(alignment: .leading, spacing: 0) {
                CountStrip(counts: attention.counts)
                if let unread = attention.unavailable, !unread.isEmpty {
                    Notice(glyph: .triangle, title: "Not everything could be read",
                           detail: "The collector could not read \(unread.joined(separator: ", ")). "
                               + "A dash is an unknown count, not zero.")
                }
                NeedsYou(items: attention.items, complete: attention.unavailable?.isEmpty ?? true)
                InFlightSection(actions: attention.inFlight, scope: attention.inFlightScope)
                UnansweredSection()
                WaitingSection(waiting: attention.waiting, now: model.collectorNow(at: date))
            }
            // What is shown is the last thing read. When that is no longer current it stays, dimmed.
            .opacity(model.freshness.isLive ? 1 : 0.55)
        }
    }
}

// MARK: - Header

private struct NowHeader: View {
    let model: AttentionModel?
    let date: Date

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 4) {
                Spacer()
                // Search arrives with the lists it searches, the account with sign-in.
                ToolbarGlyph(systemName: "magnifyingglass", label: "Search, not built yet")
                ToolbarGlyph(systemName: "person", label: "Account, not built yet")
            }
            .frame(height: 44)
            .padding(.trailing, -10)
            Text("Now")
                .fleetFont(.screenTitle, weight: .bold)
                .accessibilityAddTraits(.isHeader)
            if let model {
                StatusLine(model: model, date: date).padding(.top, 8)
            }
        }
        .padding(.horizontal, 16)
        .padding(.top, 6)
        .padding(.bottom, 10)
    }
}

/// "● collector live   polled 4 s ago   △ agents 5 of 6", or what is true instead.
private struct StatusLine: View {
    let model: AttentionModel
    let date: Date

    var body: some View {
        HStack(spacing: 10) {
            switch model.freshness.link {
            case .connecting:
                GlyphLabel(glyph: .ring, tone: .neutral, text: "reading the collector")
            case .live:
                GlyphLabel(glyph: .dot, tone: .blue, text: "collector live")
                aged("polled", model.age(at: date))
            case .collectorStale:
                GlyphLabel(glyph: .triangle, tone: .orange, text: "collector stale")
                aged("last forge poll", model.age(at: date))
            case .stale:
                GlyphLabel(glyph: .triangle, tone: .orange, text: "stale")
                aged("last answer", model.sinceAnswer(at: date))
            case .unavailable:
                GlyphLabel(glyph: .diamond, tone: .orange, text: "collector unavailable")
                aged("last answer", model.sinceAnswer(at: date))
            }
            if model.freshness.isLive, let sources = model.value?.sources,
               let reporting = sources.reporting, let expected = sources.expected {
                GlyphLabel(glyph: reporting < expected ? .triangle : .dot,
                           tone: reporting < expected ? .orange : .blue,
                           text: "agents \(reporting) of \(expected)")
            }
        }
        .accessibilityIdentifier("now.status")
    }

    @ViewBuilder
    private func aged(_ what: String, _ seconds: Int?) -> some View {
        if let seconds {
            Text("\(what) \(Span.text(seconds)) ago")
                .fleetFont(.caption)
                .foregroundStyle(Palette.secondary)
                .fixedSize()
        }
    }
}

// MARK: - Counts

private struct CountStrip: View {
    let counts: Attention.Counts?

    var body: some View {
        VStack(spacing: 0) {
            Hairline()
            HStack(spacing: 0) {
                cell(counts?.incidents, "incident", glyph: .diamond, tone: .orange, leading: 0)
                divider
                cell(counts?.jobsWaiting, "job", suffix: " waiting", glyph: .triangle, tone: .orange, leading: 14)
                divider
                cell(counts?.requests, "request", glyph: .dashedRing, tone: .violet, leading: 14)
            }
            .fixedSize(horizontal: false, vertical: true)
            Hairline()
        }
        .padding(.horizontal, 16)
    }

    private var divider: some View {
        Rectangle().fill(Palette.rule).frame(width: 1).accessibilityHidden(true)
    }

    private func cell(_ count: Int?, _ noun: String, suffix: String = "", glyph: Glyph, tone: Tone,
                      leading: CGFloat) -> some View {
        let label = (count == 1 ? noun : noun + "s") + suffix
        return VStack(alignment: .leading, spacing: 4) {
            Text(count.map(String.init) ?? "–").fleetFont(.figure, weight: .medium, mono: true)
            GlyphLabel(glyph: glyph, tone: tone, text: label)
        }
        .padding(.vertical, 12)
        .frame(maxWidth: .infinity, minHeight: 44, alignment: .leading)
        .padding(.leading, leading)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(count.map { "\($0) \(label)" } ?? "\(label): not read")
    }
}

// MARK: - Needs you

private struct NeedsYou: View {
    @Environment(Navigator.self) private var navigator
    let items: [Attention.Item]
    let complete: Bool

    var body: some View {
        SectionHeading(title: "Needs you")
        if items.isEmpty {
            RowFrame {
                GlyphMark(glyph: complete ? .check : .ring, tone: complete ? .blue : .neutral)
                    .frame(width: 18).padding(.top, 4)
                Text(complete ? "Nothing needs you." : "Nothing that could be read needs you.")
                    .fleetFont(.rowTitle, weight: .medium)
            }
        }
        ForEach(items) { item in
            NavigationRow(glyph: Glyph(item.glyph), tone: Tone(item.tone)) {
                if let link = item.target.flatMap({ Deeplink(target: $0, from: .now) }) { navigator.open(link) }
            } lines: {
                CodeText(item.title, style: .rowTitle, weight: .medium)
                if let detail = item.detail {
                    CodeText(detail, style: .detail).foregroundStyle(Palette.secondary)
                }
            } trailing: {}
            .accessibilityElement(children: .combine)
            .accessibilityAddTraits(.isButton)
            .accessibilityLabel("\(Glyph(item.glyph).spoken): \(InlineCode(item.title).plain). "
                + InlineCode(item.detail ?? "").plain)
            .accessibilityIdentifier("now.item.\(item.kind)")
        }
    }
}

// MARK: - In flight

private struct InFlightSection: View {
    @Environment(Navigator.self) private var navigator
    let actions: [Attention.InFlight]
    let scope: String?

    var body: some View {
        if !actions.isEmpty {
            SectionHeading(title: "In flight", trailing: scope == "actor" ? "your actions" : "all operators")
            ForEach(actions) { action in
                NavigationRow(glyph: Glyph(action.glyph), tone: Tone(action.tone)) {
                    navigator.push(.action(action.actionID))
                } lines: {
                    Text(action.title).fleetFont(.rowTitle, weight: .medium)
                    Text(state(action)).fleetFont(.detail)
                } trailing: {
                    if let short = action.shortID {
                        Text(short).fleetFont(.detail, mono: true).foregroundStyle(Palette.secondary)
                            .padding(.top, 2)
                    }
                }
                .accessibilityElement(children: .combine)
                .accessibilityAddTraits(.isButton)
                .accessibilityIdentifier("now.inflight")
            }
        }
    }

    /// The journal's state in the tone of "requested, not confirmed"; the probe's fact after it, plain.
    private func state(_ action: Attention.InFlight) -> AttributedString {
        var said = AttributedString(action.stateText ?? "")
        said.foregroundColor = Tone(action.tone).text
        var detail = AttributedString((action.detail ?? "").isEmpty ? "" : " " + (action.detail ?? ""))
        detail.foregroundColor = Palette.secondary
        return said + detail
    }
}

/// Controls this device sent that the collector never answered. Each stays here until the collector
/// says what became of it; asking sends its own request ID again.
private struct UnansweredSection: View {
    @Environment(Controls.self) private var controls
    @Environment(Account.self) private var account: Account?

    var body: some View {
        if let account, !account.unanswered.isEmpty {
            SectionHeading(title: "Sent, no answer", trailing: "this device")
            ForEach(account.unanswered) { kept in
                NavigationRow(glyph: .dashedRing, tone: .violet) {
                    controls.ask(ControlSpecs.unanswered(kept), account: account)
                } lines: {
                    Text(kept.request.title).fleetFont(.rowTitle, weight: .medium)
                    Text("Sent \(Format.clock(Int(kept.sentAt.timeIntervalSince1970))), \(kept.attempts) "
                        + "\(kept.attempts == 1 ? "attempt" : "attempts"). Outcome unknown.")
                        .fleetFont(.detail).foregroundStyle(Palette.violetText)
                } trailing: {}
                .accessibilityElement(children: .combine)
                .accessibilityAddTraits(.isButton)
                .accessibilityIdentifier("now.unanswered")
            }
        }
    }
}

// MARK: - Waiting jobs

private struct WaitingSection: View {
    @Environment(Navigator.self) private var navigator
    /// The renderings show the two jobs a person can do most about, then the way to the rest.
    static let preview = 2

    let waiting: Attention.Waiting
    let now: Int?

    var body: some View {
        SectionHeading(title: "Waiting jobs", trailing: "\(waiting.total)")
        if waiting.total == 0 {
            RowFrame {
                GlyphMark(glyph: .check, tone: .blue).frame(width: 18).padding(.top, 4)
                Text("No job is waiting.").fleetFont(.rowTitle, weight: .medium)
            }
        } else {
            VStack(alignment: .leading, spacing: 8) {
                ClassBar(classes: waiting.byClass)
                HStack(spacing: 14) {
                    ForEach(waiting.byClass) { entry in
                        HStack(spacing: 4) {
                            Text("\(entry.count)").fleetFont(.legend, mono: true).foregroundStyle(Palette.text)
                            Text(entry.label).fleetFont(.legend).foregroundStyle(Palette.secondary)
                        }
                        .accessibilityElement(children: .combine)
                    }
                }
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 14)
            Hairline()
            ForEach(waiting.jobs.prefix(Self.preview)) { job in
                JobRow(job: job, now: now)
            }
            LinkRow(title: "All \(waiting.total) waiting jobs") {
                navigator.open(Deeplink(destination: .jobs))
            }
        }
    }
}

/// The waiting jobs by class, one segment each: solid orange needs a person, hatched blue clears
/// on its own, grey only follows other jobs. The legend under it carries the words.
struct ClassBar: View {
    let classes: [Attention.ClassCount]

    var body: some View {
        GeometryReader { geometry in
            let total = max(1, classes.reduce(0) { $0 + $1.count })
            let gaps = CGFloat(max(0, classes.count - 1)) * 2
            HStack(spacing: 2) {
                ForEach(classes) { entry in
                    segment(Tone(entry.tone))
                        .frame(width: max(2, (geometry.size.width - gaps) * CGFloat(entry.count) / CGFloat(total)))
                }
            }
        }
        .frame(height: 8)
        .accessibilityHidden(true)
    }

    @ViewBuilder
    private func segment(_ tone: Tone) -> some View {
        if tone == .blue {
            Hatch(color: tone.mark)
        } else {
            Rectangle().fill(tone.mark)
        }
    }
}
