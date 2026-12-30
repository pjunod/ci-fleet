import CIFleetKit
import SwiftUI

/// The iPad shell (png/IPadFleet.png): a split view with a sidebar of places, and beside it the
/// place's screen. Fleet is a list with the chosen host's detail next to it; every other place is
/// one column that pushes as a phone's destination does. Panes are added, not features: each screen
/// is the phone's.
///
/// One split view serves every place. Fleet's two panes sit inside its detail rather than in a
/// third column: swapping a two-column split for a three-column one as the place changes leaves the
/// sidebar drawn over a detail laid out as if it were put away.
struct PadShell: View {
    @Environment(Navigator.self) private var navigator
    let session: Session?
    @State private var columns: NavigationSplitViewVisibility
    /// The window's width and the sidebar's, measured here: the detail's own size is not reported again
    /// while a screen is pushed over it, but these are.
    @State private var windowWidth: CGFloat?
    @State private var sidebarWidth: CGFloat?

    /// - Parameter wide: the place it opens at wants the whole width (Capacity), so the sidebar
    ///   starts put away. A split view takes that from its first layout, not from a change made during it.
    init(session: Session?, wide: Bool) {
        self.session = session
        _columns = State(initialValue: wide ? .detailOnly : .all)
    }

    var body: some View {
        let place = navigator.place
        NavigationSplitView(columnVisibility: $columns) {
            sidebar
        } detail: {
            if place == .fleet {
                PadFleet(session: session, reveal: reveal, width: detailWidth)
            } else {
                stack(place).overlay(alignment: .topLeading) { reveal }
            }
        }
        .navigationSplitViewStyle(.balanced)
        .onGeometryChange(for: CGFloat.self) { $0.size.width } action: { windowWidth = $0 }
        // Capacity is a matrix as wide as the screen: it opens with the sidebar put away.
        .onChange(of: place) { _, now in
            if now == .capacity { withAnimation { columns = .detailOnly } }
        }
    }

    /// What the split leaves its detail: the window less the sidebar while it is shown (the sidebar's own
    /// frame, 320 points; iOS 26 draws it 330 with its inset, so this reads up to 10 points high).
    private var detailWidth: CGFloat? {
        guard let windowWidth else { return nil }
        return columns == .detailOnly ? windowWidth : sidebarWidth.map { windowWidth - $0 }
    }

    private var sidebar: some View {
        PadSidebar(session: session) { withAnimation { columns = .detailOnly } }
            .onGeometryChange(for: CGFloat.self) { $0.size.width } action: { sidebarWidth = $0 }
            .navigationSplitViewColumnWidth(min: PadMetrics.sidebar, ideal: PadMetrics.sidebar, max: PadMetrics.sidebar)
            .toolbar(.hidden, for: .navigationBar)
            .toolbar(removing: .sidebarToggle)
    }

    /// The way back to a sidebar that was put away, where its own button would be. It floats over
    /// what scrolls beneath it, so it carries its own ground.
    @ViewBuilder
    private var reveal: some View {
        if columns == .detailOnly, navigator.place != .capacity {
            SidebarToggle { withAnimation { columns = .all } }
                .background(Palette.bar, in: Circle())
                .padding(.leading, 8)
                .padding(.top, 6)
        }
    }

    // MARK: - Every other place

    @ViewBuilder
    private func stack(_ place: Place?) -> some View {
        let destination = place?.destination ?? .more
        // A place that is one of More's lists has that list as its root; what is pushed comes after it.
        NavigationStack(path: navigator.path(for: destination, after: place?.list == nil ? 0 : 1)) {
            Group {
                if place == .capacity {
                    // It clips its own scrolling; its panel's ground runs to the screen's edge.
                    PadCapacityView(reveal: columns == .detailOnly ? { withAnimation { columns = .all } } : nil)
                        .background(Palette.canvas.ignoresSafeArea())
                        .toolbar(.hidden, for: .navigationBar).toolbar(removing: .sidebarToggle)
                } else if let list = place?.list {
                    MoreListView(list: list).toolbar(removing: .sidebarToggle)
                } else {
                    padColumn { Screens.root(destination, session: session) }
                }
            }
            .navigationDestination(for: Route.self) { Screens.pushed($0) }
        }
        .id(place)
    }
}

/// A column's root: no bar of its own, and what scrolls stops at the safe area.
@MainActor
private func padColumn<Content: View>(@ViewBuilder _ content: () -> Content) -> some View {
    content()
        .clipped()
        .background(Palette.canvas.ignoresSafeArea())
        .toolbar(.hidden, for: .navigationBar)
        .toolbar(removing: .sidebarToggle)
}

/// Fleet in the split's detail: the host list with the chosen host's detail beside it, or, where the
/// window leaves too little width for them (`PadFleetLayout`), the list alone with a host pushed over
/// it as on a phone. The shell passes the width the split leaves the detail.
private struct PadFleet<Reveal: View>: View {
    @Environment(Navigator.self) private var navigator
    let session: Session?
    let reveal: Reveal

    private struct Choice: Hashable {
        let hosts: [String]
        let beside: Bool
    }

    /// The detail's width, once known; until then the list and host side by side (the ordinary case).
    let width: CGFloat?

    var body: some View {
        let layout = width.map(PadFleetLayout.resolve(width:)) ?? .resolve(width: PadFleetLayout.twoColumnMinimum)
        Group {
            if layout.mode == .beside {
                // The list and the chosen host's detail, side by side in the split's own detail.
                HStack(spacing: 0) {
                    padColumn { Screens.root(.fleet, session: session) }
                        .overlay(alignment: .topLeading) { reveal }
                        .frame(width: layout.list)
                    Rectangle().fill(Palette.rule).frame(width: 1).ignoresSafeArea().accessibilityHidden(true)
                    detail(layout)
                }
            } else {
                NavigationStack(path: navigator.path(for: .fleet)) {
                    padColumn { Screens.root(.fleet, session: session) }
                        .overlay(alignment: .topLeading) { reveal }
                        .navigationDestination(for: Route.self) { Screens.pushed($0) }
                }
            }
        }
        .environment(\.listBesideDetail, layout.mode == .beside)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .task(id: Choice(hosts: hosts, beside: layout.mode == .beside)) {
            if layout.mode == .beside { chooseHost() }
        }
        .toolbar(.hidden, for: .navigationBar)
    }

    private var hosts: [String] {
        (session?.fleet.attention.value?.hosts ?? []).padOrder.map(\.name)
    }

    /// With nothing chosen, Fleet shows its first host: the detail is never an empty pane.
    private func chooseHost() {
        guard navigator.place == .fleet, (navigator.paths[.fleet] ?? []).isEmpty, let first = hosts.first else { return }
        navigator.paths[.fleet] = [.host(first)]
    }

    @ViewBuilder
    private func detail(_ layout: PadFleetLayout) -> some View {
        if case .host(let name)? = navigator.paths[.fleet]?.first {
            NavigationStack(path: navigator.path(for: .fleet, after: 1)) {
                padColumn { HostView(name: name, pane: true, aside: layout.aside) }
                    .navigationDestination(for: Route.self) { Screens.pushed($0) }
            }
            .id(name)
        } else {
            padColumn {
                Text("No host is chosen.").fleetFont(.link).foregroundStyle(Palette.secondary)
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
    }
}

enum PadMetrics {
    /// The renderings' sidebar at 1180 points wide. The system keeps a sidebar at 320 or more (330 with
    /// its inset on iOS 26), so the two columns beside it give up what it takes.
    static let sidebar: CGFloat = 249
    /// The panel beside the capacity matrix.
    static let panel: CGFloat = 300
}

extension [Attention.HostState] {
    /// The iPad's host order: by name, the scaler's pool last. The phone lists the worst first; here
    /// the list stays put while one host's detail is open beside it.
    var padOrder: [Attention.HostState] {
        sorted { ($0.cloud == true ? 1 : 0, $0.name) < ($1.cloud == true ? 1 : 0, $1.name) }
    }
}

/// The renderings' sidebar mark: puts the sidebar away, or brings it back.
struct SidebarToggle: View {
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            Image(systemName: "sidebar.left")
                .font(.system(size: 19, weight: .regular))
                .foregroundStyle(Palette.blueText)
                .frame(width: 44, height: 44)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel("Sidebar")
        .accessibilityIdentifier("pad.sidebar.toggle")
    }
}

/// The sidebar: the places with what waits at each, and at its foot how current the screen is and
/// who is signed in.
private struct PadSidebar: View {
    @Environment(Navigator.self) private var navigator
    let session: Session?
    let hide: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                Text("ci-fleet_").font(.system(size: 20, weight: .bold, design: .monospaced))
                    .accessibilityLabel("ci-fleet")
                Spacer()
                SidebarToggle(action: hide)
            }
            .padding(.leading, 22)
            .padding(.trailing, 10)
            .frame(height: 64)
            ScrollView {
                VStack(alignment: .leading, spacing: 2) {
                    ForEach(Place.primary) { row($0) }
                    Text("MORE").fleetFont(.caption, weight: .semibold).tracking(0.78).foregroundStyle(Palette.tertiary)
                        .padding(.leading, 12).padding(.top, 24).padding(.bottom, 8)
                        .accessibilityAddTraits(.isHeader)
                    ForEach(Place.more) { row($0) }
                }
                .padding(.horizontal, 10)
            }
            .scrollBounceBehavior(.basedOnSize)
            Hairline().padding(.horizontal, 10)
            foot
        }
        .background(Palette.bar.ignoresSafeArea())
        .foregroundStyle(Palette.text)
    }

    private func row(_ place: Place) -> some View {
        let chosen = navigator.place == place
        let count = place.count(session?.fleet.attention.value?.counts) ?? 0
        return Button {
            navigator.open(place.link)
        } label: {
            HStack(spacing: 12) {
                PlaceIcon(place: place, selected: chosen).frame(width: 24, height: 24)
                Text(place.title).fleetFont(.rowTitle, weight: chosen ? .semibold : .regular).lineLimit(1)
                Spacer(minLength: 4)
                if count > 0 {
                    Text("\(count)").fleetFont(.link, weight: .medium, mono: true).foregroundStyle(Palette.orangeText)
                }
            }
            .padding(.horizontal, 12)
            .frame(height: 44)
            .background(chosen ? Palette.tonal : .clear, in: RoundedRectangle(cornerRadius: 9))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(count > 0 ? "\(place.title), \(count) waiting for you" : place.title)
        .accessibilityAddTraits(chosen ? [.isSelected] : [])
        .accessibilityIdentifier("place.\(place.rawValue)")
    }

    /// "collector live · 4 s", "agents 5 of 6", and who is signed in; the last opens the account.
    private var foot: some View {
        VStack(alignment: .leading, spacing: 8) {
            if let attention = session?.fleet.attention {
                TimelineView(.periodic(from: .now, by: 1)) { timeline in
                    let live = attention.freshness.isLive
                    StateWord(glyph: live ? .dot : .triangle, tone: live ? .blue : .orange,
                              text: live ? "collector live · \(attention.age(at: timeline.date).map { Span.text($0) } ?? "–")"
                                  : "collector not current")
                }
                if let sources = attention.value?.sources, let expected = sources.expected, let reporting = sources.reporting {
                    StateWord(glyph: reporting < expected ? .triangle : .dot, tone: reporting < expected ? .orange : .blue,
                              text: "agents \(reporting) of \(expected)")
                }
            } else {
                StateWord(glyph: .triangle, tone: .orange, text: "no collector set")
            }
            Button {
                navigator.open(Deeplink(destination: .more))
            } label: {
                Text(session?.account.who.map { "Signed in as \($0.login)" } ?? "Not signed in · collector")
                    .fleetFont(.detail).foregroundStyle(navigator.place == nil ? Palette.blueText : Palette.secondary)
                    .frame(maxWidth: .infinity, minHeight: 28, alignment: .leading)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityHint("Opens the collector's address and the account")
            .accessibilityIdentifier("place.account")
        }
        .padding(.horizontal, 22)
        .padding(.top, 12)
        .padding(.bottom, 10)
    }
}

/// A place's mark: the tab icons where the phone has one, the system's nearest elsewhere.
private struct PlaceIcon: View {
    let place: Place
    let selected: Bool

    var body: some View {
        if place.list == nil {
            TabIcon(destination: place.destination, selected: selected)
        } else {
            Image(systemName: symbol).font(.system(size: 19, weight: selected ? .medium : .regular))
                .foregroundStyle(selected ? Palette.blueText : Palette.tertiary)
                .accessibilityHidden(true)
        }
    }

    private var symbol: String {
        switch place {
        case .capacity: "square.grid.2x2"
        case .prs: "arrow.triangle.pull"
        case .releases: "shippingbox"
        case .operations: "shield"
        case .lane: "doc.text"
        case .scheduler: "clock"
        case .failures: "line.3.horizontal.decrease"
        default: "ellipsis"
        }
    }
}
