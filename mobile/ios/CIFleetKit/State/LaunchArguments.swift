import Foundation

extension UserDefaults {
    /// Stops these defaults answering from the process's launch arguments.
    ///
    /// The defaults database reads `-key value` arguments before anything a person set, which is how
    /// a simulator is pointed at the fixture (`-collectorURL http://127.0.0.1:8797`) and opened at a
    /// screen (`-route fleet/host/host2`). A release build calls this before it reads anything, so it
    /// takes its collector only from the person, in More, as the Android app's release build does:
    /// whatever can start the app with arguments cannot aim it, or a signed-in token, at another origin.
    public func ignoreLaunchArguments() {
        // Removing the domain alone leaves its values answering; an empty one in its place does not.
        removeVolatileDomain(forName: UserDefaults.argumentDomain)
        setVolatileDomain([:], forName: UserDefaults.argumentDomain)
    }
}
