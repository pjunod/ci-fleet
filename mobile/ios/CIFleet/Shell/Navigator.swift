import CIFleetKit
import SwiftUI

/// Where the app is: the chosen destination, what is pushed on each, and each root's segment.
/// Taps, links and the launch argument all move it through `open`.
@MainActor
@Observable
final class Navigator {
    var destination: Destination = .now
    var paths: [Destination: [Route]] = [:]
    var segments: [Destination: String] = [:]
    /// The shell shows a list and its detail side by side (iPad): choosing from a list replaces what
    /// the detail shows instead of pushing over the list.
    var split = false

    /// In a debug build `-route fleet/host/host2` on the launch arguments opens the app there (the
    /// screenshots do); a release build reads no launch argument (`CIFleetApp.init`).
    init(defaults: UserDefaults = .standard) {
        if let link = defaults.string(forKey: "route").flatMap(Deeplink.init) {
            open(link)
        }
    }

    func open(_ link: Deeplink) {
        destination = link.destination
        paths[link.destination] = link.path
        if let segment = link.segment { segments[link.destination] = segment }
    }

    /// Pushes a screen on the destination now shown.
    func push(_ route: Route) {
        paths[destination, default: []].append(route)
    }

    /// Opens what was chosen from a destination's own list: pushed on a phone, shown beside the list
    /// on an iPad.
    func show(_ route: Route) {
        if split {
            paths[destination] = [route]
        } else {
            push(route)
        }
    }

    /// The sidebar entry now shown; nil at More's root, where the account is.
    var place: Place? {
        Place(destination: destination, path: paths[destination] ?? [])
    }

    /// A destination's path after its first `fixed` screens, which a split shell shows as the
    /// column's root: the chosen host, or the list a place is.
    func path(for destination: Destination, after fixed: Int) -> Binding<[Route]> {
        Binding(get: { Array((self.paths[destination] ?? []).dropFirst(fixed)) },
                set: { self.paths[destination] = Array((self.paths[destination] ?? []).prefix(fixed)) + $0 })
    }

    func path(for destination: Destination) -> Binding<[Route]> {
        Binding(get: { self.paths[destination] ?? [] }, set: { self.paths[destination] = $0 })
    }

    /// A root's segment, kept across visits; `fallback` until one is chosen or linked.
    func segment<Value: RawRepresentable & Hashable & Sendable>(_ destination: Destination, default fallback: Value)
        -> Binding<Value> where Value.RawValue == String {
        Binding(get: { self.segments[destination].flatMap(Value.init(rawValue:)) ?? fallback },
                set: { self.segments[destination] = $0.rawValue })
    }

    /// The waiting-job and action screens end in their own controls, as their renderings do, and
    /// have no tab bar.
    var showsTabBar: Bool {
        switch paths[destination]?.last {
        case .job, .action: false
        default: true
        }
    }
}
