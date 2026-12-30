import CIFleetKit
import SwiftUI
import UserNotifications

/// More → Notifications: what this device is set up for, whether push is delivering, and what is
/// sent. Nothing here is a switch that hides a feature: each line says what is in place and, where
/// something is missing, what it is.
struct NotificationsView: View {
    @Environment(PushCenter.self) private var push
    @Environment(Navigator.self) private var navigator
    @Environment(Account.self) private var account: Account?
    @State private var message: String?
    @State private var failed = false
    @State private var working = false

    var body: some View {
        FleetScreen(needs: { [$0.devices] }) { fleet, clock in
            SectionHeading(title: "This device", trailing: push.registered ? "registered" : "not registered")
            fact("Permission", permission.words, ok: permission.ok)
            fact("Push service", push.pushToken != nil ? "Token received" : (push.pushFailure ?? "No token yet"),
                 ok: push.pushToken != nil)
            fact("Collector", collector, ok: push.registered)
            if !push.registered, account?.who == nil {
                Button("Sign in") { navigator.open(Deeplink(destination: .more)) }
                    .fleetFont(.link).foregroundStyle(Palette.blueText).padding(.horizontal, 16).frame(minHeight: 44)
                    .accessibilityIdentifier("notifications.signin")
            }
            if let message {
                Text(message).fleetFont(.detail).foregroundStyle(failed ? Palette.orangeText : Palette.secondary)
                    .padding(.horizontal, 16).padding(.vertical, 10)
                Hairline()
            }
            Button(working ? "Working" : push.registered ? "Stop notifications on this device" : "Turn on notifications") {
                working = true
                Task {
                    let stopped = push.registered ? await push.disable() : await push.enable()
                    failed = stopped != nil
                    message = stopped ?? (push.registered ? "This device is registered. Face ID is not asked again when its push token changes."
                                          : "This device is no longer told anything.")
                    working = false
                    await fleet.devices.refresh()
                }
            }
            .fleetFont(.link).foregroundStyle(Palette.blueText).padding(.horizontal, 16).frame(minHeight: 44)
            .disabled(working)
            .accessibilityIdentifier("notifications.toggle")
            if push.ownedByAnother {
                // Another login registered this install's id: only they register or revoke it, so this one takes a new id.
                Button("Register as a new device") {
                    working = true
                    Task {
                        let stopped = await push.enableAsNewDevice()
                        failed = stopped != nil
                        message = stopped ?? "This device is registered under a new device id. The earlier one stays listed under its login until they revoke it."
                        working = false
                        await fleet.devices.refresh()
                    }
                }
                .fleetFont(.link).foregroundStyle(Palette.blueText).padding(.horizontal, 16).frame(minHeight: 44)
                .disabled(working)
                .accessibilityIdentifier("notifications.newdevice")
            }
            Hairline()

            let health = fleet.devices.value?.push ?? fleet.attention.value?.push
            SectionHeading(title: "Delivery", trailing: health.map { $0.state.replacingOccurrences(of: "_", with: " ") })
            if let health {
                RowFrame {
                    GlyphMark(glyph: health.isDelivering ? .dot : health.state == "idle" ? .ring : .triangle,
                              tone: health.isDelivering ? .blue : health.state == "idle" ? .neutral : .orange)
                        .frame(width: 18).padding(.top, 4)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(health.isDelivering ? "Push is delivering" : health.state == "idle" ? "Push is not set up" : "Push is not delivering")
                            .fleetFont(.rowTitle, weight: .medium)
                        CodeText(health.detail ?? "", style: .detail).foregroundStyle(Palette.secondary)
                    }
                }
                .accessibilityElement(children: .combine)
                .accessibilityIdentifier("notifications.health")
                if let notifier = health.notifier {
                    fact("Notifier", "Last report \(clock.since(notifier.reportedAt)) ago", ok: true)
                    service("APNs (iPhone, iPad)", notifier.apns)
                    service("FCM (Android)", notifier.fcm)
                } else {
                    fact("Notifier", health.configured == false ? "Not configured on this collector" : "Has never reported", ok: false)
                }
            } else if fleet.devices.freshness.missed > 0 {
                EmptyRow(text: "This collector does not serve push yet.", glyph: .triangle, tone: .orange)
            }
            NavigationRow(action: { navigator.push(.devices) }) {
                Text("Devices").fleetFont(.rowTitle, weight: .medium)
                Text(devices(fleet.devices.value)).fleetFont(.detail).foregroundStyle(Palette.secondary)
            } trailing: {}
            .accessibilityIdentifier("notifications.devices")
            // What the collector's list says of this device: a lapsed registration is said above.
            .task(id: fleet.devices.value) { push.reconcile(fleet.devices.value) }

            SectionHeading(title: "What is sent")
            sent(.diamond, .orange, "A pool nothing can serve", "Offline or without a runner, with jobs waiting. Time sensitive.")
            sent(.dashedRing, .violet, "A request waiting for a decision", "It opens Coordination. Nothing is decided from a notification.")
            sent(.triangle, .orange, "An agent that stopped reporting", "After two minutes of silence.")
            sent(.check, .blue, "An action you asked to follow", "A Live Activity while it is in flight, one notification at its end.")
        }
        .detailBar("Notifications")
        .task { await push.refreshAuthorization() }
    }

    /// Where this device stands with the collector, with what puts it right.
    private var collector: String {
        if push.registered { return "Registered" + (account?.who.map { " as \($0.login)" } ?? "") }
        // The forge stopped confirming the token that registered it, or rejected it.
        if push.lapsed {
            return account?.who == nil ? "Registration lapsed. Sign in again, then turn notifications on."
                : "Registration lapsed. Turn notifications on to register this device again."
        }
        return account?.who == nil ? "Not registered. Sign in, then turn notifications on." : "Not registered"
    }

    private var permission: (words: String, ok: Bool) {
        switch push.authorization {
        case .authorized: ("Allowed", true)
        case .provisional: ("Delivered quietly", true)
        case .ephemeral: ("Allowed for now", true)
        case .denied: ("Turned off in Settings", false)
        default: ("Not asked yet", false)
        }
    }

    private func devices(_ list: DeviceList?) -> String {
        guard let list else { return "Not read" }
        let dead = list.devices.filter { $0.hasToken == false }.count
        return "\(list.devices.count) registered" + (dead > 0 ? " · \(dead) cannot be pushed to" : "")
    }

    private func fact(_ name: String, _ value: String, ok: Bool) -> some View {
        FactRow(name: name) {
            HStack(spacing: 6) {
                GlyphMark(glyph: ok ? .dot : .triangle, tone: ok ? .blue : .orange, size: 11)
                Text(value).fleetFont(.link).multilineTextAlignment(.trailing)
            }
        }
    }

    @ViewBuilder
    private func service(_ name: String, _ service: PushHealth.Service?) -> some View {
        if let service {
            fact(name, service.state == "ok" ? "Ready" : (service.detail ?? "Unavailable"), ok: service.state == "ok")
        }
    }

    private func sent(_ glyph: Glyph, _ tone: Tone, _ title: String, _ detail: String) -> some View {
        RowFrame {
            GlyphMark(glyph: glyph, tone: tone).frame(width: 18).padding(.top, 4)
            VStack(alignment: .leading, spacing: 2) {
                Text(title).fleetFont(.rowTitle, weight: .medium)
                Text(detail).fleetFont(.detail).foregroundStyle(Palette.secondary)
            }
        }
        .accessibilityElement(children: .combine)
    }
}

/// More → Devices: every device registered for push with this collector, and the way to remove one.
struct DevicesView: View {
    @Environment(PushCenter.self) private var push
    @Environment(Account.self) private var account: Account?
    @State private var revoking: PushDevice?
    @State private var message: String?

    private var ownID: String? { UserDefaults.standard.string(forKey: "pushDeviceID") }

    var body: some View {
        FleetScreen(needs: { [$0.devices] }) { fleet, clock in
            let list = fleet.devices.value
            SectionHeading(title: "Registered for push", trailing: list.map { "\($0.devices.count)" })
            if let message {
                Text(message).fleetFont(.detail).foregroundStyle(Palette.orangeText).padding(.horizontal, 16).padding(.vertical, 10)
                Hairline()
            }
            if let list {
                if list.devices.isEmpty {
                    EmptyRow(text: "No device is registered. Turn notifications on under More → Notifications.", glyph: .ring, tone: .neutral)
                }
                ForEach(list.devices) { device in
                    row(device, clock: clock)
                }
            } else if fleet.devices.freshness.missed > 0 {
                EmptyRow(text: "This collector does not serve push yet.", glyph: .triangle, tone: .orange)
            }
        }
        .detailBar("Devices")
        .confirmationDialog(revoking.map { "Revoke \($0.name ?? "this device")?" } ?? "", isPresented: Binding(
            get: { revoking != nil }, set: { if !$0 { revoking = nil } }), titleVisibility: .visible) {
            Button("Revoke", role: .destructive) {
                if let device = revoking { Task { await revoke(device) } }
            }
        } message: {
            Text("It is told nothing more until its app registers again. Its sign-in is not touched.")
        }
    }

    private func row(_ device: PushDevice, clock: Clock) -> some View {
        let dead = device.hasToken == false
        let failed = device.lastDelivery?.outcome == "failed"
        return RowFrame {
            GlyphMark(glyph: dead || failed ? .triangle : .dot, tone: dead || failed ? .orange : .blue).frame(width: 18).padding(.top, 4)
            VStack(alignment: .leading, spacing: 2) {
                Text((device.name ?? device.deviceID) + (device.deviceID == ownID ? " · this device" : ""))
                    .fleetFont(.rowTitle, weight: .medium)
                Text([device.platform == "android" ? "Android" : "iOS", device.login ?? "", device.appBuild ?? "",
                      "registered \(clock.since(device.registeredAt)) ago"].filter { !$0.isEmpty }.joined(separator: " · "))
                    .fleetFont(.detail).foregroundStyle(Palette.secondary)
                Text(delivery(device, clock: clock)).fleetFont(.detail)
                    .foregroundStyle(dead || failed ? Palette.orangeText : Palette.secondary)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            Button("Revoke") { revoking = device }
                .fleetFont(.link).foregroundStyle(Palette.blueText).frame(minHeight: 44)
                .accessibilityIdentifier("device.revoke.\(device.deviceID)")
        }
    }

    private func delivery(_ device: PushDevice, clock: Clock) -> String {
        if let unreachable = device.unreachable { return unreachable }
        guard let last = device.lastDelivery, let outcome = last.outcome else { return "Nothing sent yet" }
        let when = "\(clock.since(last.at)) ago"
        return outcome == "delivered" ? "Last push accepted \(when)" : "Last push failed \(when): \(last.detail ?? "no reason given")"
    }

    private func revoke(_ device: PushDevice) async {
        message = nil
        if device.deviceID == ownID, push.registered {
            message = await push.disable()
            return
        }
        guard let account, account.vault.holdsToken() else {
            message = "Sign in to revoke another device."
            return
        }
        guard let token = try? await account.vault.read(reason: "Revoke \(device.name ?? "a device")") else {
            message = "The token was not read, so nothing was revoked."
            return
        }
        let answer = try? await account.client.post("/api/devices/\(device.deviceID)/revoke", body: [:], token: token)
        if answer?.status != 200 {
            message = answer?.body?["error"]?.string ?? "The collector did not answer; the device is still registered."
        }
    }
}
