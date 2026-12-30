import CIFleetKit
import SwiftUI

/// The collector's clock at a moment on screen: every age is taken against `now`, never the device's
/// time of day.
struct Clock {
    let date: Date
    let now: Int?

    /// `14 min` since an instant the collector sent; a dash when either is unknown.
    func since(_ instant: Int?, precise: Bool = false) -> String {
        guard let now, let instant else { return "–" }
        return Span.text(now - instant, precise: precise)
    }

    /// `1 h 12 min` until an instant the collector sent.
    func until(_ instant: Int?) -> String {
        guard let now, let instant else { return "–" }
        return Span.text(instant - now)
    }
}

/// A toolbar mark whose destination is not built yet says so to VoiceOver and does nothing.
struct ToolbarGlyph: View {
    let systemName: String
    let label: String

    var body: some View {
        Image(systemName: systemName)
            .font(.system(size: 20, weight: .regular))
            .foregroundStyle(Palette.blueText)
            .frame(width: 44, height: 44)
            .accessibilityLabel(label)
    }
}

/// A destination's head: the toolbar marks, the large title, one line under it.
struct ScreenTitle<Marks: View, Subtitle: View>: View {
    let title: String
    @ViewBuilder var marks: Marks
    @ViewBuilder var subtitle: Subtitle

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 4) {
                Spacer()
                marks
            }
            .frame(height: 44)
            .padding(.trailing, -10)
            Text(title)
                .fleetFont(.screenTitle, weight: .bold)
                .accessibilityAddTraits(.isHeader)
            subtitle.padding(.top, 8)
        }
        .padding(.horizontal, 16)
        .padding(.top, 6)
        .padding(.bottom, 10)
    }
}

/// The renderings' segmented control: a well with the chosen segment raised in it.
struct SegmentBar<Value: Hashable>: View {
    let options: [(value: Value, title: String)]
    @Binding var selection: Value

    var body: some View {
        HStack(spacing: 2) {
            ForEach(options, id: \.value) { option in
                let chosen = option.value == selection
                Button {
                    selection = option.value
                } label: {
                    Text(option.title)
                        .fleetFont(.caption, weight: chosen ? .semibold : .medium)
                        .foregroundStyle(chosen ? Palette.text : Palette.secondary)
                        .lineLimit(1)
                        .minimumScaleFactor(0.8)
                        .frame(maxWidth: .infinity, minHeight: 32)
                        .background(chosen ? Palette.selected : .clear, in: RoundedRectangle(cornerRadius: 7))
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityAddTraits(chosen ? [.isSelected] : [])
            }
        }
        .padding(2)
        .background(Palette.track, in: RoundedRectangle(cornerRadius: 9))
        .padding(.horizontal, 16)
        .padding(.vertical, 4)
    }
}

/// A small outlined label in capitals with its mark: "◆ OFFLINE ONLY".
struct Chip: View {
    let text: String
    var glyph: Glyph?
    var tone: Tone = .neutral

    var body: some View {
        HStack(spacing: 5) {
            if let glyph { GlyphMark(glyph: glyph, tone: tone, size: 9) }
            Text(text.uppercased()).fleetFont(.chip, weight: .medium, mono: true).tracking(0.44)
        }
        .foregroundStyle(tone.text)
        .padding(.horizontal, 6)
        .padding(.vertical, 2)
        .overlay(RoundedRectangle(cornerRadius: 4).stroke(tone.text, lineWidth: 1))
        .fixedSize()
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(glyph.map { "\(text), \($0.spoken)" } ?? text)
    }
}

/// A state as its mark and its word, at the size a row's title line takes.
struct StateWord: View {
    let glyph: Glyph
    let tone: Tone
    let text: String
    var style: TextStyle = .detail

    var body: some View {
        HStack(spacing: 6) {
            GlyphMark(glyph: glyph, tone: tone, size: 12)
            Text(text).fleetFont(style, weight: .medium).foregroundStyle(tone.text)
        }
        .fixedSize()
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("\(text), \(glyph.spoken)")
    }
}

/// A name and its value on one line, the value to the right: "Pool        registered 1 · online 0".
struct FactRow<Value: View>: View {
    let name: String
    @ViewBuilder var value: Value

    var body: some View {
        VStack(spacing: 0) {
            HStack(alignment: .firstTextBaseline, spacing: 16) {
                Text(name).fleetFont(.link).foregroundStyle(Palette.secondary)
                Spacer(minLength: 0)
                value.fleetFont(.link).multilineTextAlignment(.trailing)
            }
            .padding(.horizontal, 16)
            .frame(minHeight: 43)
            Hairline()
        }
        .accessibilityElement(children: .combine)
    }
}

/// A row that leads somewhere: the mark, the lines, a trailing value, the chevron.
struct NavigationRow<Lines: View, Trailing: View>: View {
    var glyph: Glyph?
    var tone: Tone = .neutral
    /// Drawn where the row pushes a screen; a row that changes the pane beside it has none.
    var chevron = true
    let action: () -> Void
    @ViewBuilder var lines: Lines
    @ViewBuilder var trailing: Trailing

    var body: some View {
        Button(action: action) {
            RowFrame {
                if let glyph {
                    GlyphMark(glyph: glyph, tone: tone).frame(width: 18).padding(.top, 4)
                }
                VStack(alignment: .leading, spacing: 2) { lines }
                    .frame(maxWidth: .infinity, alignment: .leading)
                trailing
                if chevron { Chevron() }
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }
}

/// The three weights of button the renderings use.
struct FleetButtonStyle: ButtonStyle {
    enum Kind { case primary, tonal, outline, plain }

    let kind: Kind
    var height: CGFloat = 44

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .fleetFont(.link, weight: .semibold)
            .foregroundStyle(kind == .primary ? Palette.canvas : kind == .tonal ? Palette.text : Palette.blueText)
            // Room inside the edge; a label that is centred in a wide button never reaches it.
            .padding(.horizontal, 10)
            .frame(maxWidth: .infinity, minHeight: height)
            .background {
                switch kind {
                case .primary: RoundedRectangle(cornerRadius: 10).fill(Palette.blue)
                case .tonal: RoundedRectangle(cornerRadius: 10).fill(Palette.tonal)
                case .outline: RoundedRectangle(cornerRadius: 10).stroke(Palette.outline, lineWidth: 1)
                case .plain: EmptyView()
                }
            }
            .opacity(configuration.isPressed ? 0.7 : 1)
            .contentShape(Rectangle())
    }
}

/// A control: the owner offers it, and pressing it puts up the confirm sheet. Nothing is sent from
/// the button itself.
struct ControlButton: View {
    let title: String
    var systemImage: String?
    var kind: FleetButtonStyle.Kind = .tonal
    var height: CGFloat = 44
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            HStack(spacing: 8) {
                if let systemImage { Image(systemName: systemImage).font(.system(size: 15, weight: .medium)) }
                Text(title).lineLimit(1).minimumScaleFactor(0.75)
            }
        }
        .buttonStyle(FleetButtonStyle(kind: kind, height: height))
        .accessibilityIdentifier("control.\(title)")
    }
}

/// One sentence about the screen itself: stale, unread, or nothing to show.
struct Notice: View {
    let glyph: Glyph
    var tone: Tone = .orange
    let title: String
    let detail: String

    var body: some View {
        VStack(spacing: 0) {
            Hairline()
            RowFrame {
                GlyphMark(glyph: glyph, tone: tone).frame(width: 18).padding(.top, 4)
                VStack(alignment: .leading, spacing: 2) {
                    Text(title).fleetFont(.rowTitle, weight: .medium)
                    Text(detail).fleetFont(.detail).foregroundStyle(Palette.secondary)
                }
            }
        }
        .accessibilityElement(children: .combine)
    }
}

/// A flat row that says a section holds nothing, with the mark that says whether that is good.
struct EmptyRow: View {
    let text: String
    var glyph: Glyph = .check
    var tone: Tone = .blue

    var body: some View {
        RowFrame(minHeight: 44) {
            GlyphMark(glyph: glyph, tone: tone).frame(width: 18).padding(.top, 3)
            Text(text).fleetFont(.link).foregroundStyle(Palette.secondary)
        }
    }
}

struct LinkRow: View {
    let title: String
    let action: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            Button(title, action: action)
                .fleetFont(.link)
                .foregroundStyle(Palette.blueText)
                .padding(.horizontal, 16)
                .frame(minHeight: 44)
            Hairline()
        }
    }
}

/// The sentence shown above a screen's content when it is not current.
struct StaleNotice {
    let glyph: Glyph
    let title: String
    let detail: String

    /// - Parameters:
    ///   - held: something was read before, and is still shown below.
    ///   - sinceAnswer: seconds since the collector last answered.
    init?(freshness: Freshness, held: Bool, sinceAnswer: Int?) {
        let known = sinceAnswer.map { "What is below is what the collector said \(Span.text($0)) ago." }
        switch freshness.link {
        case .live:
            return nil
        case .connecting:
            guard !held else { return nil }
            (glyph, title, detail) = (.ring, "Reading the collector", "Nothing has been read yet.")
        case .collectorStale:
            (glyph, title) = (.triangle, "The collector's view is stale")
            detail = "It answers, but the forge has not answered it or its last poll is old. "
                + "Counts and states may have changed."
        case .stale(let missed):
            (glyph, title) = (.triangle, "No answer for \(missed) polls")
            detail = known ?? "Nothing has been read yet."
        case .unavailable(let reason):
            (glyph, title) = (.diamond, "The collector cannot be reached")
            detail = [reason, known ?? "Nothing has been read, so nothing is shown."].joined(separator: " ")
        }
    }
}

/// The frame every screen but Now shares: it watches the feeds the screen reads, says when the
/// collector's view is not current and which reads have no value, and dims what is shown when it is
/// old. A screen never reads as healthy on silence.
struct FleetScreen<Content: View>: View {
    @Environment(Fleet.self) private var fleet: Fleet?
    @Environment(Navigator.self) private var navigator

    /// The feeds this screen shows, besides the attention view.
    let needs: (Fleet) -> [any PolledFeed]
    @ViewBuilder var content: (Fleet, Clock) -> Content

    var body: some View {
        TimelineView(.periodic(from: .now, by: 1)) { timeline in
            ScrollView {
                VStack(alignment: .leading, spacing: 0) {
                    if let fleet {
                        let clock = Clock(date: timeline.date, now: fleet.attention.collectorNow(at: timeline.date))
                        notices(fleet, at: timeline.date)
                        content(fleet, clock)
                            .opacity(fleet.attention.freshness.isLive ? 1 : 0.55)
                    } else {
                        Notice(glyph: .triangle, title: "No collector is set",
                               detail: "Give the collector's address to see the fleet.")
                        LinkRow(title: "Set the collector") { navigator.open(Deeplink(destination: .more)) }
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            .refreshable { await fleet?.refreshWatched() }
            .clipped()
        }
        .background(Palette.canvas)
        .foregroundStyle(Palette.text)
        .watching(fleet.map(needs) ?? [])
    }

    @ViewBuilder
    private func notices(_ fleet: Fleet, at date: Date) -> some View {
        let attention = fleet.attention
        if let notice = StaleNotice(freshness: attention.freshness, held: attention.hasValue,
                                    sinceAnswer: attention.sinceAnswer(at: date)) {
            Notice(glyph: notice.glyph, title: notice.title, detail: notice.detail)
                .accessibilityIdentifier("screen.notice")
        }
        // A read that has never answered is named: its section below is empty because it is unread.
        let unread = needs(fleet).filter { !$0.hasValue && $0.freshness.missed > 0 }
        if attention.freshness.isLive, !unread.isEmpty {
            Notice(glyph: .triangle, title: "Not everything could be read",
                   detail: "The collector did not answer for \(unread.map(\.name).joined(separator: ", ")). "
                       + "What is missing below is unread, not empty.")
        }
    }
}

/// The collector's state for a screen that reads nothing else: said when it is not current, silent when it is.
struct CollectorNotice: View {
    @Environment(Fleet.self) private var fleet: Fleet?

    var body: some View {
        if let attention = fleet?.attention {
            TimelineView(.periodic(from: .now, by: 1)) { timeline in
                if let notice = StaleNotice(freshness: attention.freshness, held: attention.hasValue,
                                            sinceAnswer: attention.sinceAnswer(at: timeline.date)) {
                    Notice(glyph: notice.glyph, title: notice.title, detail: notice.detail)
                        .accessibilityIdentifier("screen.notice")
                }
            }
        }
    }
}

private struct Watching: ViewModifier {
    let feeds: [any PolledFeed]
    /// The feeds this view is counted on now; they change when the collector does.
    @State private var held: [any PolledFeed] = []

    func body(content: Content) -> some View {
        content
            .onAppear(perform: attach)
            .onDisappear(perform: detach)
            .onChange(of: feeds.map { ObjectIdentifier($0) }) {
                detach()
                attach()
            }
    }

    private func attach() {
        held = feeds
        for feed in held {
            feed.watchers += 1
            if !feed.hasValue { Task { await feed.refresh() } }
        }
    }

    private func detach() {
        for feed in held { feed.watchers = max(0, feed.watchers - 1) }
        held = []
    }
}

extension View {
    /// Polls these feeds while this view is on screen.
    func watching(_ feeds: [any PolledFeed]) -> some View {
        modifier(Watching(feeds: feeds))
    }

    /// A pushed screen's bar: the title centred, the back label the destination's name. The mark at
    /// its trailing edge copies `copy` (the screen's identifier: an action's ID, a host's name, a
    /// job's or incident's ID, named `noun`) and shares the screen's deep link, or the identifier
    /// itself where the screen has no link of its own.
    func detailBar(_ title: String, copy: String? = nil, noun: String = "action ID", link: Deeplink? = nil) -> some View {
        navigationTitle(title)
            .navigationBarTitleDisplayMode(.inline)
            .toolbarBackground(Palette.canvas, for: .navigationBar)
            .toolbarBackground(.visible, for: .navigationBar)
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    if let copy {
                        Menu {
                            Button("Copy \(noun)", systemImage: "doc.on.doc") { UIPasteboard.general.string = copy }
                            if let link {
                                ShareLink("Share link", item: link.url)
                            } else {
                                ShareLink("Share \(noun)", item: copy)
                            }
                        } label: {
                            Image(systemName: "ellipsis").font(.system(size: 17, weight: .semibold))
                                .foregroundStyle(Palette.blueText)
                        }
                        .accessibilityLabel("Share or copy \(noun)")
                    }
                }
            }
    }
}
