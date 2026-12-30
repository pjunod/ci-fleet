import CIFleetKit
import SwiftUI

/// More: the read lists that are not a destination of their own, the collector's address, and who
/// is signed in to it.
struct MoreView: View {
    @Environment(Settings.self) private var settings
    @Environment(Navigator.self) private var navigator
    @Environment(Account.self) private var account: Account?

    /// What each list holds, in the collector's own terms.
    private static let summary: [MoreList: String] = [
        .capacity: "Pools, physical hosts behind them, and overflow",
        .prs: "Open pull requests and their checks",
        .releases: "Test builds of the mobile apps: what is waiting and who has it",
        .operations: "Open incidents and what Operations can see",
        .lane: "The merge lane: mode, batches, last 24 hours",
        .scheduler: "Firecracker workers and leased-VM attempts",
        .failures: "Failed jobs by cause, last 7 days",
        .catalog: "Jobs and images the fleet is declared to run",
    ]
    @State private var draft = ""
    @State private var refusal: String?
    @FocusState private var editing: Bool

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 0) {
                CollectorNotice()
                // Beside a sidebar that lists the places, this screen is the collector and the account.
                Text(navigator.split ? "Collector" : "More")
                    .fleetFont(.screenTitle, weight: .bold)
                    .padding(.horizontal, 16)
                    .padding(.top, 50)
                    .accessibilityAddTraits(.isHeader)
                if !navigator.split {
                    SectionHeading(title: "Fleet")
                    ForEach(MoreList.allCases) { list in
                        NavigationRow(action: { navigator.push(.list(list)) }) {
                            Text(list.title).fleetFont(.rowTitle, weight: .medium)
                            Text(Self.summary[list] ?? "").fleetFont(.detail).foregroundStyle(Palette.secondary)
                        } trailing: {}
                        .accessibilityIdentifier("more.\(list.rawValue)")
                    }
                }
                SectionHeading(title: "This device")
                NavigationRow(action: { navigator.push(.notifications) }) {
                    Text("Notifications").fleetFont(.rowTitle, weight: .medium)
                    Text("What this device is told, and whether push is delivering").fleetFont(.detail).foregroundStyle(Palette.secondary)
                } trailing: {}
                .accessibilityIdentifier("more.notifications")
                NavigationRow(action: { navigator.push(.devices) }) {
                    Text("Devices").fleetFont(.rowTitle, weight: .medium)
                    Text("Phones and tablets registered for push").fleetFont(.detail).foregroundStyle(Palette.secondary)
                } trailing: {}
                .accessibilityIdentifier("more.devices")
                SectionHeading(title: "Collector")
                VStack(alignment: .leading, spacing: 8) {
                    TextField("https://collector.example.ts.net:8443", text: $draft)
                        .fleetFont(.rowTitle, mono: true)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                        .keyboardType(.URL)
                        .submitLabel(.done)
                        .focused($editing)
                        .onSubmit(save)
                        .accessibilityIdentifier("more.collector")
                    Text(refusal ?? (settings.endpoint?.carriesToken == false
                        // Said before anyone tries to sign in: the collector takes no token this way.
                        ? "Reads only at this address: the collector takes a token over HTTPS or on its LAN, not over plain HTTP on a tailnet."
                        : "HTTPS, or HTTP to a LAN or tailnet address. Reads need no sign-in."))
                        .fleetFont(.detail)
                        .foregroundStyle(refusal == nil ? Palette.secondary : Palette.orangeText)
                }
                .padding(.horizontal, 16)
                .padding(.vertical, 12)
                Hairline()
                Button("Use this collector", action: save)
                    .fleetFont(.link)
                    .foregroundStyle(Palette.blueText)
                    .padding(.horizontal, 16)
                    .frame(minHeight: 44)
                    .disabled(draft == settings.address)
                Hairline()
                if let account {
                    AccountSection(account: account)
                }
            }
        }
        .onAppear { draft = settings.address }
    }

    private func save() {
        do {
            try settings.setAddress(draft)
            draft = settings.address
            refusal = nil
            editing = false
        } catch .needsHTTPS {
            refusal = "Plain HTTP is for an address on your own network (10.x, 172.16–31.x, 192.168.x or a tailnet 100.64–127.x). Anything else is HTTPS."
        } catch {
            refusal = "That is not a collector address. Give its name and port, like host3.example.ts.net:8443."
        }
    }
}

/// Sign-in: the operator's own Forgejo token, checked with the collector and then kept in the
/// Keychain, where reading it needs the person every time.
private struct AccountSection: View {
    @Environment(PushCenter.self) private var push
    let account: Account
    @State private var token = ""
    @State private var message: String?
    @State private var failed = false
    @State private var working = false

    var body: some View {
        SectionHeading(title: "Operator", trailing: account.who == nil ? "not signed in" : "signed in")
        if let who = account.who {
            RowFrame {
                GlyphMark(glyph: who.canWrite && who.addressAllowed != false ? .dot : .triangle,
                          tone: who.canWrite && who.addressAllowed != false ? .blue : .orange).frame(width: 18).padding(.top, 4)
                VStack(alignment: .leading, spacing: 2) {
                    Text(who.login).fleetFont(.rowTitle, weight: .medium)
                    Text(standing(who)).fleetFont(.detail).foregroundStyle(Palette.secondary)
                }
            }
            .accessibilityElement(children: .combine)
            .accessibilityIdentifier("more.operator")
            FactRow(name: "Coordination session") { Text(account.device.session).fleetFont(.link, mono: true) }
            Button(working ? "Signing out" : "Sign out") {
                working = true
                Task {
                    // The device's registration goes first, with its own token (RootView then clears what it followed).
                    let out = await account.signOut(registrar: push.registrar(for: account))
                    failed = !out.deviceRemoved
                    message = out.words
                    working = false
                }
            }
            .fleetFont(.link)
            .foregroundStyle(Palette.blueText)
            .padding(.horizontal, 16)
            .frame(minHeight: 44)
            .disabled(working)
            .accessibilityIdentifier("more.signout")
            Hairline()
        } else {
            VStack(alignment: .leading, spacing: 8) {
                SecureField("Forgejo token", text: $token)
                    .fleetFont(.rowTitle, mono: true)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                    .textContentType(.password)
                    .submitLabel(.go)
                    .onSubmit(signIn)
                    .accessibilityIdentifier("more.token")
                Text(message ?? "Controls are signed with your own token: one per device, made in Forgejo. It is kept in the "
                    + "Keychain on this device only, and Face ID, Touch ID or the passcode is asked before every control.")
                    .fleetFont(.detail)
                    .foregroundStyle(failed ? Palette.orangeText : Palette.secondary)
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 12)
            Hairline()
            Button(working ? "Checking the token" : "Sign in", action: signIn)
                .fleetFont(.link)
                .foregroundStyle(Palette.blueText)
                .padding(.horizontal, 16)
                .frame(minHeight: 44)
                .disabled(working || token.isEmpty)
                .accessibilityIdentifier("more.signin")
            Hairline()
        }
    }

    private func standing(_ who: Operator) -> String {
        var parts = [who.canWrite ? "May operate the \(who.org ?? "fleet") fleet" : "Read-only: controls will be refused"]
        if let address = who.address {
            parts.append(who.addressAllowed == false ? "controls are not accepted from \(address)" : "seen at \(address)")
        }
        return parts.joined(separator: " · ")
    }

    private func signIn() {
        guard !working, !token.isEmpty else { return }
        working = true
        Task {
            message = await account.signIn(token: token)
            failed = message != nil
            if message == nil { token = "" }
            working = false
        }
    }
}
