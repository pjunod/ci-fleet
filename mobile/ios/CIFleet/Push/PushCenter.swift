@preconcurrency import ActivityKit
import CIFleetKit
import SwiftUI
import UIKit
@preconcurrency import UserNotifications

/// Push on this device: the permission, the push service's token, this device's registration with
/// the collector, and the Live Activities that follow watched actions.
///
/// Nothing here can act on the fleet. A notification's buttons open a screen; a decision is then made
/// in the app, through the confirm sheet and Face ID, like any other.
@MainActor
@Observable
final class PushCenter: NSObject {
    static let shared = PushCenter()

    /// What the person has allowed.
    private(set) var authorization: UNAuthorizationStatus = .notDetermined
    /// The push service's token for this install, hex; nil until it answers.
    private(set) var pushToken: String?
    /// Why the push service gave no token, in its words.
    private(set) var pushFailure: String?
    /// Registered with the collector now in use.
    private(set) var registered = false
    /// The collector let this device's registration lapse (it refuses the device token, or lists the
    /// device as lapsed): its operator signs in again and registers it again.
    private(set) var lapsed = false
    /// The collector lists this install's device id under another login: a new id can be registered.
    private(set) var ownedByAnother = false
    /// Actions this device asked to hear the end of.
    private(set) var watched: Set<String> = []
    /// What became of the last attempt to watch each action, when it was not simply "yes".
    private(set) var notes: [String: String] = [:]
    /// Where a tapped notification leads; the shell opens it and clears it.
    var pendingLink: Deeplink?

    @ObservationIgnored private var account: Account?
    @ObservationIgnored private var registrar: DeviceRegistrar?
    @ObservationIgnored private var tokenWaiters: [CheckedContinuation<Void, Never>] = []
    @ObservationIgnored private var tokenTasks: [String: Task<Void, Never>] = [:]
    @ObservationIgnored private let defaults = UserDefaults.standard

    // MARK: - Launch

    /// Called once at launch: the categories the notifier names, and a fresh push token when the
    /// person has already said yes.
    func start() {
        let center = UNUserNotificationCenter.current()
        center.delegate = self
        center.setNotificationCategories(Set(PushCategory.allCases.map { category in
            UNNotificationCategory(identifier: category.identifier,
                                   actions: category.actions.map {
                                       UNNotificationAction(identifier: $0.identifier, title: $0.title, options: [.foreground])
                                   },
                                   intentIdentifiers: [], options: [])
        }))
        Task {
            await refreshAuthorization()
            if authorization == .authorized || authorization == .provisional {
                UIApplication.shared.registerForRemoteNotifications()
            }
        }
    }

    func refreshAuthorization() async {
        authorization = await UNUserNotificationCenter.current().notificationSettings().authorizationStatus
    }

    /// The collector now in use changed, or who is signed in to it did.
    func attach(_ account: Account?) {
        self.account = account
        lapsed = false
        ownedByAnother = false
        guard let account else {
            registrar = nil
            registered = false
            watched = []
            return
        }
        let registrar = registrar(for: account)
        self.registrar = registrar
        registered = registrar.isRegistered
        watched = Set(defaults.stringArray(forKey: watchedKey) ?? [])
        if registered, let pushToken {
            Task { await self.refresh(pushToken) }
        }
    }

    /// This install's registration with the account's collector.
    func registrar(for account: Account) -> DeviceRegistrar {
        DeviceRegistrar(client: account.client, store: KeychainDeviceTokenStore(endpoint: account.endpoint),
                        identity: identity(session: account.device.session))
    }

    private var watchedKey: String { "watchedActions." + (account?.endpoint.base.absoluteString ?? "") }

    private func identity(session: String) -> DeviceIdentity {
        let deviceID: String
        if let kept = defaults.string(forKey: "pushDeviceID") {
            deviceID = kept
        } else {
            deviceID = UUID().uuidString.lowercased()
            defaults.set(deviceID, forKey: "pushDeviceID")
        }
        let info = Bundle.main.infoDictionary ?? [:]
        let build = "\(info["CFBundleShortVersionString"] as? String ?? "?") (\(info["CFBundleVersion"] as? String ?? "?"))"
        // A build run from Xcode or in the Simulator is signed for development and talks to the push
        // service's sandbox; one from TestFlight or the App Store to production.
        #if DEBUG
        let environment = "development"
        #else
        let environment = "production"
        #endif
        return DeviceIdentity(deviceID: deviceID, name: UIDevice.current.name, appBuild: build, session: session,
                              environment: environment)
    }

    // MARK: - The push service's token

    func received(pushToken data: Data) {
        let token = data.map { String(format: "%02x", $0) }.joined()
        let changed = token != pushToken
        pushToken = token
        pushFailure = nil
        resumeWaiters()
        if changed, registered {
            Task { await self.refresh(token) }
        }
    }

    func failed(pushToken error: Error) {
        pushFailure = error.localizedDescription
        resumeWaiters()
    }

    private func resumeWaiters() {
        let waiting = tokenWaiters
        tokenWaiters = []
        waiting.forEach { $0.resume() }
    }

    /// Waits, briefly, for the push service to answer the registration made at launch or just now.
    private func awaitPushToken() async {
        guard pushToken == nil, pushFailure == nil else { return }
        let timeout = Task { @MainActor in
            try? await Task.sleep(for: .seconds(10))
            self.resumeWaiters()
        }
        await withCheckedContinuation { tokenWaiters.append($0) }
        timeout.cancel()
    }

    private func refresh(_ token: String) async {
        guard let registrar else { return }
        do {
            try await registrar.refresh(pushToken: token)
        } catch .notRegistered {
            refused()
        } catch {}  // the next launch hands the token over again
    }

    /// The collector refused this device's own token: it was revoked there, or its registration lapsed.
    private func refused() {
        if registered { lapsed = true }
        registered = false
    }

    /// The collector's device list was read: when it says this device's registration lapsed, the device
    /// forgets the token the collector now refuses and says so, with the way to register again.
    func reconcile(_ list: DeviceList?) {
        guard let list, let registrar, registrar.lapsed(in: list) else { return }
        registered = false
        lapsed = true
    }

    // MARK: - Turning notifications on and off

    /// Asks for permission, gets the push service's token and registers this device with the
    /// collector as the signed-in operator. Returns what stopped it, as a sentence, or nil.
    func enable() async -> String? {
        guard let account, let registrar else { return "Set the collector's address first." }
        let center = UNUserNotificationCenter.current()
        do {
            _ = try await center.requestAuthorization(options: [.alert, .sound, .badge])
        } catch {
            return "Notifications could not be asked for: \(error.localizedDescription)"
        }
        await refreshAuthorization()
        guard authorization == .authorized || authorization == .provisional || authorization == .ephemeral else {
            return "Notifications are turned off for CI Fleet in Settings."
        }
        pushFailure = nil
        UIApplication.shared.registerForRemoteNotifications()
        await awaitPushToken()
        guard let pushToken else {
            return "The push service gave this device no token. " + (pushFailure ?? "It has not answered yet; try again.")
        }
        guard account.vault.holdsToken() else {
            return "Sign in first: a device is registered by an operator, with their own token."
        }
        let token: String
        do {
            token = try await account.vault.read(reason: "Register this device for notifications")
        } catch {
            return "The token was not read, so nothing was registered."
        }
        do {
            try await registrar.register(pushToken: pushToken, operatorToken: token)
            registered = true
            lapsed = false
            ownedByAnother = false
            return nil
        } catch {
            if case .ownedByAnother = error { ownedByAnother = true } else { ownedByAnother = false }
            return error.words
        }
    }

    /// Registers this install under a new device id: the one it had is listed under another login,
    /// who alone may register or revoke it. Returns what stopped it, as a sentence, or nil.
    func enableAsNewDevice() async -> String? {
        guard let account else { return "Set the collector's address first." }
        defaults.set(UUID().uuidString.lowercased(), forKey: "pushDeviceID")
        registrar = registrar(for: account)
        return await enable()
    }

    /// Removes this device's registration at the collector. Returns what went wrong, or nil.
    func disable() async -> String? {
        guard let registrar else { return nil }
        for id in watched { await endActivity(id, state: nil) }
        setWatched([])
        defer { registered = registrar.isRegistered }
        do {
            try await registrar.unregister()
            return nil
        } catch .notRegistered {
            return nil
        } catch {
            return "This device forgot its registration. The collector was not told: \(error.words) Revoke it from another device, or sign out."
        }
    }

    /// The account signed out, and with it this device's registration (`Account.signOut`): nothing is
    /// followed any more, so the Live Activities end and the list of followed actions is emptied.
    func signedOut() {
        let followed = watched
        setWatched([])
        notes = [:]
        registered = registrar?.isRegistered ?? false
        lapsed = false
        ownedByAnother = false
        Task { for id in followed { await self.endActivity(id, state: nil) } }
    }

    // MARK: - Watching an action

    func isWatching(_ actionID: String) -> Bool { watched.contains(actionID) }

    private func setWatched(_ ids: Set<String>) {
        watched = ids
        defaults.set(Array(ids).sorted(), forKey: watchedKey)
    }

    /// "Tell me when it is confirmed": a Live Activity on the lock screen now and, when this device is
    /// registered for push, its updates and one notification at the end from the notifier.
    /// - Parameter offset: this device's clock minus the collector's, in seconds.
    func watch(_ actionID: String, fleet: Fleet, offset: Int) async {
        notes[actionID] = nil
        setWatched(watched.union([actionID]))
        var said: [String] = []
        if !registered, account?.vault.holdsToken() == true {
            // The first watch sets this device up: permission, the push token, the registration.
            if let stopped = await enable() { said.append(stopped) }
        }
        if registered, let registrar {
            do {
                try await registrar.watch(actionID: actionID)
            } catch {
                if error == .notRegistered { refused() }
                said.append("The collector was not asked to notify this device: \(error.words)")
            }
        } else if said.isEmpty {
            said.append("This device is not registered for push, so nothing is sent when the app is closed. Turn notifications on in More.")
        }
        guard let state = await read(actionID, fleet: fleet) else {
            said.append("The action could not be read, so no Live Activity was started.")
            notes[actionID] = said.joined(separator: " ")
            return
        }
        if state.activity.isFinal {
            said = ["It has already ended: \(state.activity.state)."]
            setWatched(watched.subtracting([actionID]))
        } else if let refusal = startActivity(actionID, state: state.activity.shifted(by: offset)) {
            said.append(refusal)
        }
        notes[actionID] = said.isEmpty ? nil : said.joined(separator: " ")
    }

    func unwatch(_ actionID: String) async {
        notes[actionID] = nil
        setWatched(watched.subtracting([actionID]))
        await endActivity(actionID, state: nil)
        if registered, let registrar {
            try? await registrar.watch(actionID: actionID, watching: false)
        }
    }

    private func read(_ actionID: String, fleet: Fleet) async -> WatchedAction? {
        try? await fleet.client.read("/api/actions/\(actionID)/watched", as: WatchedAction.self).value
    }

    /// Once a poll: each watched action as the collector words it now. One that reached its end ends
    /// its Live Activity and is no longer watched; the notifier sends the notification.
    func sync(fleet: Fleet, offset: Int) async {
        for actionID in watched {
            guard let state = await read(actionID, fleet: fleet) else { continue }
            let content = state.activity.shifted(by: offset)
            if content.isFinal {
                await endActivity(actionID, state: content)
                setWatched(watched.subtracting([actionID]))
            } else if let activity = activity(actionID) {
                if activity.content.state != content {
                    await activity.update(Self.content(content))
                }
            } else {
                // The app was closed and its activity dismissed: it is put back, or the row says why not.
                notes[actionID] = startActivity(actionID, state: content)
            }
        }
    }

    // MARK: - Live Activities

    private func activity(_ actionID: String) -> Activity<ActionActivityAttributes>? {
        Activity<ActionActivityAttributes>.activities.first { $0.attributes.actionID == actionID && $0.activityState == .active }
    }

    /// When its job passes its usual time, the lock screen stops saying when it ends.
    private static func content(_ state: ActionActivityAttributes.ContentState) -> ActivityContent<ActionActivityAttributes.ContentState> {
        ActivityContent(state: state, staleDate: state.isFinal ? nil : state.job?.usualEnd)
    }

    /// Returns why no activity was started, or nil.
    private func startActivity(_ actionID: String, state: ActionActivityAttributes.ContentState) -> String? {
        if activity(actionID) != nil { return nil }
        guard ActivityAuthorizationInfo().areActivitiesEnabled else {
            return "Live Activities are turned off for CI Fleet in Settings."
        }
        do {
            let attributes = ActionActivityAttributes(actionID: actionID, shortID: Format.shortAction(actionID))
            let activity = try Activity.request(attributes: attributes, content: Self.content(state),
                                                pushType: registered ? .token : nil)
            if registered { follow(activity) }
            return nil
        } catch {
            return "The Live Activity could not be started: \(error.localizedDescription)"
        }
    }

    /// Hands the activity's own push token to the collector, whenever ActivityKit makes or renews it,
    /// so the notifier can update and end it while the app is closed.
    private func follow(_ activity: Activity<ActionActivityAttributes>) {
        let actionID = activity.attributes.actionID
        tokenTasks[actionID]?.cancel()
        tokenTasks[actionID] = Task { [weak self] in
            for await data in activity.pushTokenUpdates {
                let token = data.map { String(format: "%02x", $0) }.joined()
                guard let self, let registrar = self.registrar else { return }
                try? await registrar.watch(actionID: actionID, activityToken: token)
            }
        }
    }

    private func endActivity(_ actionID: String, state: ActionActivityAttributes.ContentState?) async {
        tokenTasks.removeValue(forKey: actionID)?.cancel()
        for activity in Activity<ActionActivityAttributes>.activities where activity.attributes.actionID == actionID {
            // An end the collector worded stays a quarter of an hour; one the person asked for goes at once.
            await activity.end(state.map(Self.content), dismissalPolicy: state == nil ? .immediate : .after(.now + 900))
        }
    }
}

extension PushCenter: UNUserNotificationCenterDelegate {
    /// A notification that arrives while the app is open is still shown: the screen in front may not be the one it is about.
    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter,
                                            willPresent notification: UNNotification) async -> UNNotificationPresentationOptions {
        [.banner, .list, .sound]
    }

    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter,
                                            didReceive response: UNNotificationResponse) async {
        let payload = PushPayload(userInfo: response.notification.request.content.userInfo)
        let action = response.actionIdentifier
        guard action != UNNotificationDismissActionIdentifier else { return }
        let link = payload?.link(action: action == UNNotificationDefaultActionIdentifier ? nil : action) ?? Deeplink(destination: .now)
        await MainActor.run { self.pendingLink = link }
    }
}

/// The app delegate exists for the two callbacks the push service's token arrives through.
final class AppDelegate: NSObject, UIApplicationDelegate {
    func application(_ application: UIApplication,
                     didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]? = nil) -> Bool {
        PushCenter.shared.start()
        return true
    }

    func application(_ application: UIApplication, didRegisterForRemoteNotificationsWithDeviceToken deviceToken: Data) {
        PushCenter.shared.received(pushToken: deviceToken)
    }

    func application(_ application: UIApplication, didFailToRegisterForRemoteNotificationsWithError error: Error) {
        PushCenter.shared.failed(pushToken: error)
    }
}
