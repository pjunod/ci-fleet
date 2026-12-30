import CIFleetKit
import SwiftUI

@main
struct CIFleetApp: App {
    @UIApplicationDelegateAdaptor(AppDelegate.self) private var delegate
    @State private var settings: Settings

    init() {
        // Launch arguments aim the app (`-collectorURL`, `-route`) in a debug build only; see
        // `UserDefaults.ignoreLaunchArguments`. Done before anything is read from the defaults.
        #if !DEBUG
        UserDefaults.standard.ignoreLaunchArguments()
        #endif
        _settings = State(initialValue: Settings())
    }

    var body: some Scene {
        WindowGroup {
            RootView()
                .environment(settings)
                .environment(PushCenter.shared)
                .preferredColorScheme(.dark)
                .tint(Palette.blueText)
        }
    }
}

/// What the person has told the app: where the collector is. Kept in the defaults database, so in a
/// debug build `-collectorURL http://127.0.0.1:8791` on the launch arguments points a simulator at
/// the fixture; a release build reads no launch argument.
@MainActor
@Observable
final class Settings {
    static let addressKey = "collectorURL"

    private(set) var address: String
    private(set) var endpoint: CollectorEndpoint?

    init(defaults: UserDefaults = .standard) {
        address = defaults.string(forKey: Self.addressKey) ?? ""
        endpoint = try? CollectorEndpoint(address)
    }

    /// Keeps a valid address; an invalid one is refused with the reason and changes nothing.
    func setAddress(_ text: String, defaults: UserDefaults = .standard) throws(CollectorEndpoint.Invalid) {
        let parsed = try CollectorEndpoint(text)
        address = parsed.base.absoluteString
        endpoint = parsed
        defaults.set(address, forKey: Self.addressKey)
    }
}
