import CIFleetKit
import SwiftUI

/// The app's shell: five tabs on a phone, a sidebar with its columns on an iPad. One `Fleet` holds
/// every read; it polls only while the scene is active, and only what the visible screen watches.
struct RootView: View {
    @Environment(\.scenePhase) private var scenePhase
    @Environment(\.horizontalSizeClass) private var sizeClass
    @Environment(Settings.self) private var settings
    @Environment(PushCenter.self) private var push
    @State private var navigator = Navigator()
    @State private var controls = Controls()
    @State private var session: Session?

    var body: some View {
        Group {
            if sizeClass == .regular {
                PadShell(session: session, wide: navigator.place == .capacity)
            } else {
                PhoneShell(session: session)
            }
        }
        .background(Palette.canvas.ignoresSafeArea())
        .foregroundStyle(Palette.text)
        .environment(navigator)
        .environment(controls)
        .environment(session?.fleet)
        .environment(session?.account)
        .sheet(item: Bindable(controls).sheet, onDismiss: { controls.close() }) { spec in
            if let account = session?.account {
                ConfirmSheet(spec: spec, account: account)
                    .environment(controls)
                    .environment(navigator)
                    .preferredColorScheme(.dark)
            }
        }
        .onChange(of: sizeClass, initial: true) { _, size in
            navigator.split = size == .regular
        }
        .onChange(of: settings.endpoint, initial: true) { _, endpoint in
            session?.poller.setVisible(false)
            session = endpoint.map { Session(endpoint: $0, account: Account(endpoint: $0)) }
            session?.poller.setVisible(scenePhase == .active)
        }
        // The in-flight list is the signed-in operator's own, so the reads are made again as them.
        .onChange(of: session?.account.who?.login) { _, _ in
            guard let current = session else { return }
            current.poller.setVisible(false)
            session = Session(endpoint: current.account.endpoint, account: current.account)
            session?.poller.setVisible(scenePhase == .active)
        }
        .onChange(of: scenePhase) { _, phase in
            session?.poller.setVisible(phase == .active)
        }
        // Push follows the collector in use and who is signed in to it.
        .onChange(of: session?.account.who?.login, initial: true) { was, now in
            if was != nil, now == nil { push.signedOut() }
            push.attach(session?.account)
        }
        .onChange(of: settings.endpoint) { _, _ in push.attach(session?.account) }
        // A tapped notification, its buttons and the Live Activity all open a screen the one way.
        .onChange(of: push.pendingLink, initial: true) { _, link in
            guard let link else { return }
            navigator.open(link)
            push.pendingLink = nil
        }
        .onOpenURL { url in
            if let link = Deeplink(url: url) { navigator.open(link) }
        }
        // Each poll: the watched actions as the collector words them now.
        .task(id: session?.fleet.attention.polls) {
            guard let fleet = session?.fleet, !push.watched.isEmpty else { return }
            let offset = fleet.attention.collectorNow(at: .now).map { Int(Date.now.timeIntervalSince1970) - $0 } ?? 0
            await push.sync(fleet: fleet, offset: offset)
        }
    }
}

/// The screens, by where they are: a destination's root and what is pushed on it. Both shells
/// draw from here, so a route opens the same screen on a phone and on an iPad.
@MainActor
enum Screens {
    @ViewBuilder
    static func root(_ destination: Destination, session: Session?) -> some View {
        switch destination {
        case .now: NowView(model: session?.fleet.attention)
        case .fleet: FleetView()
        case .jobs: JobsView()
        case .coordination: CoordinationView()
        case .more: MoreView()
        }
    }

    @ViewBuilder
    static func pushed(_ route: Route) -> some View {
        switch route {
        case .host(let name): HostView(name: name)
        case .job(let id): WaitingJobView(jobID: id)
        case .incident(let id): IncidentView(incidentID: id)
        case .action(let id): InFlightView(actionID: id)
        case .journal(let id): ActionJournalView(actionID: id)
        case .list(let list): MoreListView(list: list)
        case .release(let id): ReleaseView(appID: id)
        case .notifications: NotificationsView()
        case .devices: DevicesView()
        }
    }
}

/// The five-tab shell (the iPhone renderings).
struct PhoneShell: View {
    @Environment(Navigator.self) private var navigator
    let session: Session?

    var body: some View {
        VStack(spacing: 0) {
            NavigationStack(path: navigator.path(for: navigator.destination)) {
                Screens.root(navigator.destination, session: session)
                    // A destination has no bar above it, so what scrolls must stop at the safe area
                    // here, for every destination, instead of passing under the status bar.
                    .clipped()
                    .background(Palette.canvas.ignoresSafeArea())
                    .toolbar(.hidden, for: .navigationBar)
                    .navigationTitle(navigator.destination.title)
                    .navigationDestination(for: Route.self) { route in
                        Screens.pushed(route)
                    }
            }
            // Each destination keeps its own stack; changing destination changes the stack shown.
            .id(navigator.destination)
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            if navigator.showsTabBar {
                TabBar(selection: Bindable(navigator).destination, badges: badges)
            }
        }
    }

    private var badges: [Destination: Int] {
        guard let counts = session?.fleet.attention.value?.counts else { return [:] }
        return [.now: counts.attention ?? 0, .coordination: counts.requests ?? 0]
    }
}

/// One collector's reads, their poller and who is signed in to it; replaced as a whole when the
/// address changes, and its reads again when the operator does.
@MainActor
final class Session {
    let fleet: Fleet
    let poller: Poller
    let account: Account

    init(endpoint: CollectorEndpoint, account: Account) {
        let fleet = Fleet(client: CollectorClient(endpoint: endpoint), actor: account.who?.login)
        self.fleet = fleet
        self.account = account
        poller = Poller { await fleet.refreshWatched() }
    }
}
