import XCTest
@testable import CIFleetKit

final class MemoryDeviceToken: DeviceTokenStore, @unchecked Sendable {
    private let lock = NSLock()
    private var kept: String?

    init(_ token: String? = nil) { kept = token }
    func token() -> String? { lock.withLock { kept } }
    func store(_ token: String) { lock.withLock { kept = token } }
    func remove() { lock.withLock { kept = nil } }
}

/// The recorded control exchanges (`exchanges.json`); `PushTests` has a type of its own for the device ones.
private typealias ControlExchange = Exchange

/// Push, against what the collector and the notifier recorded (mobile/contract/fixtures: `push.json`,
/// `device-exchanges.json`, `devices*.json`, `action-watched.json`).
final class PushTests: XCTestCase {
    private struct Recording: Decodable {
        struct Message: Decodable {
            struct APNs: Decodable {
                let headers: [String: String]
                let payload: JSONValue
            }
            let name: String
            let channel: String
            let apns: APNs
        }
        let messages: [Message]
    }

    private struct Exchange: Decodable {
        let name: String
        let path: String
        let authorization: String
        let request: JSONValue?
        let status: Int
        let body: JSONValue
    }

    private func messages() throws -> [String: Recording.Message] {
        let recording = try Fixtures.decode(Recording.self, "push")
        return Dictionary(uniqueKeysWithValues: recording.messages.map { ($0.name, $0) })
    }

    /// The payload as the system hands it to the app.
    private func userInfo(_ payload: JSONValue) throws -> [AnyHashable: Any] {
        let object = try JSONSerialization.jsonObject(with: JSONEncoder().encode(payload))
        return try XCTUnwrap(object as? [String: Any])
    }

    // MARK: - Notifications

    func testEveryRecordedCategoryIsOneTheAppRegisters() throws {
        let known = Set(PushCategory.allCases.map(\.identifier))
        for message in try messages().values where message.channel == "alert" {
            let category = try XCTUnwrap(message.apns.payload["aps"]?["category"]?.string, message.name)
            XCTAssertTrue(known.contains(category), "\(message.name) names \(category)")
        }
        XCTAssertEqual(PushCategory.incidentWaiting.actions.map(\.title), ["Open incident", "Why waiting"])
        XCTAssertEqual(PushCategory.request.actions.map(\.identifier), [PushAction.openIdentifier])
        XCTAssertTrue(PushCategory.notice.actions.isEmpty)
    }

    func testANotificationAndItsButtonsOpenTheRightScreens() throws {
        let recorded = try messages()
        let pool = try XCTUnwrap(PushPayload(userInfo: userInfo(recorded["pool_offline"]!.apns.payload)))
        let incident = try XCTUnwrap(pool.target?.id)
        XCTAssertEqual(pool.kind, "pool_offline")
        XCTAssertEqual(pool.link(), Deeplink(destination: .now, path: [.incident(incident)]))
        XCTAssertEqual(pool.link(action: PushAction.openIdentifier), Deeplink(destination: .now, path: [.incident(incident)]))
        XCTAssertEqual(pool.link(action: PushAction.whyIdentifier), Deeplink(destination: .jobs, path: [.job(81)]))

        let request = try XCTUnwrap(PushPayload(userInfo: userInfo(recorded["request"]!.apns.payload)))
        XCTAssertEqual(request.link(), Deeplink(destination: .coordination), "a request is decided in Coordination")
        XCTAssertEqual(request.link(action: PushAction.whyIdentifier), Deeplink(destination: .coordination), "no job: the button's own target")

        let done = try XCTUnwrap(PushPayload(userInfo: userInfo(recorded["action-confirmed"]!.apns.payload)))
        XCTAssertEqual(done.link(), Deeplink(destination: .now, path: [.action(try XCTUnwrap(done.target?.id))]))

        // A cleared item leads nowhere in particular, and a payload this app cannot read opens Now.
        let cleared = try XCTUnwrap(PushPayload(userInfo: userInfo(recorded["item-cleared"]!.apns.payload)))
        XCTAssertEqual(cleared.link(), Deeplink(destination: .now))
        XCTAssertNil(PushPayload(userInfo: ["aps": ["alert": "hello"]]))
        let odd = try XCTUnwrap(PushPayload(userInfo: ["cifleet": ["target": ["route": "teleport", "id": "x"]]]))
        XCTAssertEqual(odd.link(), Deeplink(destination: .now))
    }

    func testNoPayloadCarriesACredential() throws {
        for message in try messages().values {
            let text = String(decoding: try JSONEncoder().encode(message.apns.payload), as: UTF8.self)
            for word in ["token", "Authorization", "request_id"] {
                XCTAssertFalse(text.contains(word), "\(message.name) carries \(word)")
            }
        }
    }

    func testLinksRoundTripThroughTheAppsScheme() throws {
        let links = [Deeplink(destination: .now, path: [.action("52c9b76ae2e12a945b3a5a89cad3eb60")]),
                     Deeplink(destination: .jobs, path: [.job(81)]),
                     Deeplink(destination: .fleet, path: [.host("host2")], segment: "runners"),
                     Deeplink(destination: .more, path: [.notifications]),
                     Deeplink(destination: .more, path: [.devices]),
                     Deeplink(destination: .more, path: [.list(.capacity)]),
                     Deeplink(destination: .coordination)]
        for link in links {
            XCTAssertEqual(Deeplink(link.text), link, link.text)
            XCTAssertEqual(Deeplink(url: link.url), link, link.url.absoluteString)
        }
        XCTAssertEqual(links[0].url.absoluteString, "cifleet://now/action/52c9b76ae2e12a945b3a5a89cad3eb60")
        XCTAssertNil(Deeplink(url: try XCTUnwrap(URL(string: "https://now/action/x"))), "only the app's own scheme")
        XCTAssertNil(Deeplink(url: try XCTUnwrap(URL(string: "cifleet://nowhere"))))
        XCTAssertEqual(Deeplink(target: Attention.Target(route: "notifications", id: "push"), from: .now),
                       Deeplink(destination: .more, path: [.notifications]), "the push item on Now opens Notifications")
    }

    // MARK: - The Live Activity

    func testTheActivityStateIsTheCollectorsKeyForKey() throws {
        let attention = try Fixtures.decode(Attention.self, "attention")
        let row = try XCTUnwrap(attention.inFlight.first?.activity)
        XCTAssertEqual(row.title, "Drain runner 60 · host2")
        XCTAssertEqual(row.state, "Requested · not confirmed stopped")
        XCTAssertEqual([row.isFinal, row.isConfirmed], [false, false])
        let job = try XCTUnwrap(row.job)
        XCTAssertEqual(job.name, "heavy-test")
        XCTAssertEqual(job.usualEnd?.timeIntervalSince(job.started), 1020)
        XCTAssertEqual(row.requested?.timeIntervalSince1970, 1_795_875_320)

        // What the notifier pushes as `content-state` decodes as the same type, with nothing left over.
        let recorded = try messages()
        let pushed = try XCTUnwrap(recorded["activity-update"]?.apns.payload["aps"]?["content-state"])
        let state = try JSONDecoder().decode(ActionActivityAttributes.ContentState.self, from: JSONEncoder().encode(pushed))
        XCTAssertEqual(state.title, row.title)
        XCTAssertEqual(try JSONDecoder().decode(JSONValue.self, from: JSONEncoder().encode(state)), pushed,
                       "every key the collector sends is one the activity holds")
        let end = try XCTUnwrap(recorded["activity-end-drain-61"]?.apns.payload["aps"]?["content-state"])
        let ended = try JSONDecoder().decode(ActionActivityAttributes.ContentState.self, from: JSONEncoder().encode(end))
        XCTAssertEqual([ended.isFinal, ended.isConfirmed], [true, true])
        XCTAssertEqual(ended.state, "Confirmed stopped")
        XCTAssertNil(ended.job)

        let watched = try Fixtures.decode(WatchedAction.self, "action-watched")
        XCTAssertEqual(watched.activity, row, "the app's own read of a watched action says the same")
        XCTAssertEqual(watched.phase, "in_flight")
    }

    func testInstantsMoveToTheDevicesClock() {
        let state = ActionActivityAttributes.ContentState(title: "Drain runner 60 · host2", state: "Requested", phase: "in_flight",
                                                          requestedAt: 1000, jobName: "heavy-test", jobStarted: 400, jobP50: 600)
        let moved = state.shifted(by: 50)
        XCTAssertEqual([moved.requestedAt, moved.jobStarted, moved.jobP50], [1050, 450, 600], "a duration is not an instant")
        XCTAssertEqual(state.shifted(by: 0), state)
        let attributes = ActionActivityAttributes(actionID: "52c9b76ae2e12a945b3a5a89cad3eb60", shortID: "a-52c9b7")
        XCTAssertEqual(Deeplink(url: attributes.link), Deeplink(destination: .now, path: [.action(attributes.actionID)]))
    }

    // MARK: - Devices

    func testTheDeviceListAndPushHealthDecode() throws {
        let list = try Fixtures.decode(DeviceList.self, "devices-reported")
        XCTAssertEqual(list.devices.map(\.name), ["iPhone 17e", "Pixel 9"])
        let phone = try XCTUnwrap(list.devices.first)
        XCTAssertEqual([phone.platform, phone.environment, phone.login], ["ios", "development", "sam"])
        XCTAssertEqual(phone.hasToken, true)
        XCTAssertEqual(phone.lastDelivery?.outcome, "delivered")
        XCTAssertEqual(phone.watching, 2)
        let health = try XCTUnwrap(list.push)
        XCTAssertFalse(health.isDelivering)
        XCTAssertEqual(health.notifier?.apns?.state, "ok")
        XCTAssertEqual(health.notifier?.fcm?.state, "unavailable")
        XCTAssertEqual(try Fixtures.decode(DeviceList.self, "devices").push?.detail?.contains("never reported"), true)
        XCTAssertEqual(try Fixtures.decode(Attention.self, "attention").push?.state, "idle")

        struct PushAttention: Decodable { let push: PushHealth; let item: Attention.Item }
        let said = try Fixtures.decode(PushAttention.self, "push-attention")
        XCTAssertEqual([said.item.kind, said.item.title], ["push", "Push is not delivering"])
        XCTAssertEqual(said.item.notify, false)
        XCTAssertEqual(said.item.target.flatMap { Deeplink(target: $0, from: .now) }, Deeplink(destination: .more, path: [.notifications]))
    }

    // MARK: - Signing out

    private func signingOut(_ answers: [Recorded.Answer], store: MemoryDeviceToken) throws -> (ControlClient, DeviceRegistrar, Recorded) {
        let transport = Recorded(answers)
        let client = ControlClient(endpoint: try CollectorEndpoint("http://127.0.0.1:8793"), transport: transport)
        let identity = DeviceIdentity(deviceID: "android-5f6a7b8c9d0e", name: "iPhone 17e", appBuild: "0.1 (1)",
                                      session: "ios-0a1b2c3d", environment: "development")
        return (client, DeviceRegistrar(client: client, store: store, identity: identity), transport)
    }

    private func recorded(_ name: String) throws -> Recorded.Answer {
        let exchange = try exchange(name)
        return .success((exchange.status, [:], try JSONEncoder().encode(exchange.body)))
    }

    func testSigningOutRemovesTheDeviceWithItsOwnTokenBeforeTheOperatorsIsAskedFor() async throws {
        let vault = FakeVault()
        let store = MemoryDeviceToken("device-secret")
        let (client, registrar, transport) = try signingOut([try recorded("device-revoked"), try ControlExchange.all()["signout"]!.answer],
                                                            store: store)
        let out = await client.signOut(vault: vault, registrar: registrar)
        XCTAssertEqual(out, SignedOut(tokenForgotten: true, deviceRemoved: true))
        XCTAssertEqual(out.words, SignedOut.forgotten)
        XCTAssertEqual(transport.asked.map { $0.url?.path() }, ["/api/devices/android-5f6a7b8c9d0e/revoke", "/api/signout"])
        XCTAssertEqual(transport.asked.map { $0.value(forHTTPHeaderField: "Authorization") }, ["Device device-secret", "token fixture"])
        XCTAssertNil(store.token())
        XCTAssertFalse(vault.holdsToken())
    }

    func testACancelledPromptStillRemovesTheDevice() async throws {
        let vault = FakeVault(denial: "The prompt was cancelled.")
        let store = MemoryDeviceToken("device-secret")
        let (client, registrar, transport) = try signingOut([try recorded("device-revoked")], store: store)
        let out = await client.signOut(vault: vault, registrar: registrar)
        XCTAssertEqual(out, SignedOut(tokenForgotten: false, deviceRemoved: true))
        XCTAssertEqual(out.words, SignedOut.notTold)
        XCTAssertEqual(transport.asked.map { $0.url?.path() }, ["/api/devices/android-5f6a7b8c9d0e/revoke"],
                       "the device's own token needs no prompt")
        XCTAssertEqual(transport.asked.first?.value(forHTTPHeaderField: "Authorization"), "Device device-secret")
        XCTAssertNil(store.token())
        XCTAssertFalse(vault.holdsToken(), "the token is dropped from this device whatever the collector was told")
    }

    func testSigningOutOfACollectorThatDoesNotAnswerSaysWhatItStillLists() async throws {
        let vault = FakeVault()
        let store = MemoryDeviceToken("device-secret")
        let (client, registrar, _) = try signingOut([], store: store)
        let out = await client.signOut(vault: vault, registrar: registrar)
        XCTAssertEqual(out, SignedOut(tokenForgotten: false, deviceRemoved: false))
        XCTAssertEqual(out.words, SignedOut.notTold + " " + SignedOut.stillListed)
        XCTAssertNil(store.token())
        XCTAssertFalse(vault.holdsToken())
        // A device that was never registered has nothing to remove, and nothing is asked with a device token.
        let (bare, unregistered, asked) = try signingOut([try ControlExchange.all()["signout"]!.answer], store: MemoryDeviceToken())
        let plain = await bare.signOut(vault: FakeVault(), registrar: unregistered)
        XCTAssertEqual(plain, SignedOut(tokenForgotten: true, deviceRemoved: true))
        XCTAssertEqual(asked.asked.map { $0.url?.path() }, ["/api/signout"])
    }

    private func registrar(_ answers: [Exchange], store: MemoryDeviceToken) throws -> (DeviceRegistrar, Recorded) {
        let transport = Recorded(try answers.map { .success(($0.status, [:], try JSONEncoder().encode($0.body))) })
        let client = ControlClient(endpoint: try CollectorEndpoint("http://127.0.0.1:8793"), transport: transport)
        let identity = DeviceIdentity(deviceID: "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d", name: "iPhone 17e", appBuild: "0.1 (1)",
                                      session: "ios-0a1b2c3d", environment: "development")
        return (DeviceRegistrar(client: client, store: store, identity: identity), transport)
    }

    private func exchange(_ name: String) throws -> Exchange {
        try XCTUnwrap(try Fixtures.decode([Exchange].self, "device-exchanges").first { $0.name == name }, name)
    }

    private func body(_ request: URLRequest) throws -> JSONValue {
        try JSONDecoder().decode(JSONValue.self, from: try XCTUnwrap(request.httpBody))
    }

    func testRegisteringSendsWhatWasRecordedAndKeepsOnlyTheDeviceToken() async throws {
        let recorded = try exchange("device-registered")
        let store = MemoryDeviceToken()
        let (registrar, transport) = try registrar([recorded], store: store)
        XCTAssertFalse(registrar.isRegistered)
        let device = try await registrar.register(pushToken: String(repeating: "ab", count: 32), operatorToken: "fixture")
        XCTAssertEqual(device.login, "sam")
        let request = try XCTUnwrap(transport.asked.first)
        XCTAssertEqual(request.url?.path(), recorded.path)
        XCTAssertEqual(request.value(forHTTPHeaderField: "Authorization"), "token fixture")
        XCTAssertEqual(try body(request), recorded.request, "the registration is the recorded one, field for field")
        XCTAssertEqual(store.token(), recorded.body["device_token"]?.string)
        XCTAssertTrue(registrar.isRegistered)
    }

    func testTheDevicesOwnWritesCarryItsTokenNotTheOperators() async throws {
        let store = MemoryDeviceToken("device-secret")
        let (registrar, transport) = try registrar([try exchange("device-push-refreshed"), try exchange("watch-started"),
                                                     try exchange("watch-live-activity"), try exchange("watch-stopped"),
                                                     try exchange("device-revoked")], store: store)
        try await registrar.refresh(pushToken: String(repeating: "ef", count: 32))
        let action = "52c9b77861240d6e3be66fc8ce4055b0"
        try await registrar.watch(actionID: action)
        try await registrar.watch(actionID: action, activityToken: String(repeating: "cd", count: 32))
        try await registrar.watch(actionID: action, watching: false)
        try await registrar.unregister()
        let asked = transport.asked
        XCTAssertEqual(asked.map { $0.url?.lastPathComponent }, ["push", "watch", "watch", "watch", "revoke"])
        XCTAssertTrue(asked.allSatisfy { $0.value(forHTTPHeaderField: "Authorization") == "Device device-secret" })
        XCTAssertEqual(try body(asked[1]), try exchange("watch-started").request)
        XCTAssertEqual(try body(asked[2]), try exchange("watch-live-activity").request)
        XCTAssertEqual(try body(asked[3]), try exchange("watch-stopped").request)
        XCTAssertNil(store.token(), "a device that removed itself keeps no token")
    }

    func testARegistrationRemovedAtTheCollectorIsForgottenHere() async throws {
        let store = MemoryDeviceToken("stale-secret")
        let (registrar, _) = try registrar([try exchange("device-push-wrong-token")], store: store)
        do {
            try await registrar.refresh(pushToken: String(repeating: "ef", count: 32))
            XCTFail("the collector refused it")
        } catch {
            XCTAssertEqual(error, .notRegistered)
        }
        XCTAssertNil(store.token())
        do {
            try await registrar.watch(actionID: "52c9b77861240d6e3be66fc8ce4055b0")
            XCTFail("nothing is sent without a device token")
        } catch {
            XCTAssertEqual(error, .notRegistered)
        }
    }

    /// What the collector lists once a registration lapsed (`devices-lapsed` in `device-exchanges.json`).
    private func lapsedList() throws -> DeviceList {
        try JSONDecoder().decode(DeviceList.self, from: try JSONEncoder().encode(try exchange("devices-lapsed").body))
    }

    private func listed(_ deviceID: String, _ reason: String?) throws -> DeviceList {
        let dead = reason.map { "\"\($0)\"" } ?? "null"
        return try JSONDecoder().decode(DeviceList.self, from: Data("""
            {"schema":1,"devices":[{"device_id":"\(deviceID)","name":"iPhone 17e","platform":"ios","login":"sam",
             "has_token":\(reason == nil),"dead_at":\(reason == nil ? "null" : "1795000000"),"dead_reason":\(dead)}]}
            """.utf8))
    }

    /// The same cases as `PushTest.aLapsedRegistrationIsForgottenAndSaysHowToRegisterAgain` on Android.
    func testALapsedRegistrationIsForgottenAndSaysHowToRegisterAgain() async throws {
        // The device token of a lapsed registration is refused like one the collector never issued.
        let refusal = try exchange("device-push-lapsed")
        XCTAssertEqual(refusal.status, 401)
        XCTAssertEqual(refusal.body["error"]?.string,
                       "that is not this device's token, or its registration has lapsed; register the device again")
        let store = MemoryDeviceToken("device-secret")
        let (registrar, _) = try registrar([refusal], store: store)
        do {
            try await registrar.watch(actionID: "52c9b77861240d6e3be66fc8ce4055b0")
            XCTFail("the collector refused it")
        } catch {
            XCTAssertEqual(error, .notRegistered)
        }
        XCTAssertNil(store.token())

        // The device list says so before any write is tried: the device's own row, lapsed.
        let kept = MemoryDeviceToken("device-secret")
        let (own, _) = try self.registrar([], store: kept)
        let id = own.identity.deviceID
        XCTAssertFalse(own.lapsed(in: try listed(id, nil)), "a device that can be pushed to")
        XCTAssertFalse(own.lapsed(in: try listed(id, "Unregistered")), "a dead push token is not a lapsed registration")
        let lapsed = try lapsedList()
        let row = try XCTUnwrap(lapsed.devices.first { $0.deviceID == id })
        let reason = try XCTUnwrap(row.deadReason)
        XCTAssertTrue(reason.hasPrefix("Registration lapsed: "), reason)
        XCTAssertFalse(own.lapsed(in: try listed("ffffffff-4e5f-4a6b-8c7d-9e0f1a2b3c4d", reason)), "another device's registration")
        XCTAssertEqual(kept.token(), "device-secret")
        XCTAssertTrue(row.lapsed)
        XCTAssertEqual(row.unreachable, reason + ".")
        XCTAssertTrue(own.lapsed(in: lapsed))
        XCTAssertNil(kept.token(), "the token the collector refuses is forgotten")
        XCTAssertFalse(own.isRegistered)
        XCTAssertEqual(try listed(id, "Unregistered").devices.first?.unreachable,
                       "The push service no longer knows it (Unregistered). Open the app on it to register again.")
        XCTAssertNil(try listed(id, nil).devices.first?.unreachable)
    }

    /// The same cases as `PushTest.aDeviceAnotherLoginRegisteredAndATokenTheForgeRejects` on Android.
    func testADeviceAnotherLoginRegisteredAndATokenTheForgeRejects() async throws {
        func refused(_ status: Int, _ error: String) -> Exchange {
            Exchange(name: "refused", path: "/api/devices", authorization: "token", request: nil, status: status,
                     body: .object(["error": .string(error)]))
        }
        let refusal = try exchange("device-owned-by-another")
        XCTAssertEqual(refusal.status, 403)
        let owned = try XCTUnwrap(refusal.body["error"]?.string)
        XCTAssertEqual(owned, "this device is registered to sam; they register it again, or revoke it first")
        let (registrar, _) = try registrar([refusal], store: MemoryDeviceToken())
        do {
            try await registrar.register(pushToken: String(repeating: "ab", count: 32), operatorToken: "fixture")
            XCTFail("another login owns it")
        } catch {
            XCTAssertEqual(error, .ownedByAnother(owned))
            XCTAssertEqual(error.words, "The collector says: \(owned). To be told under your own login, register this install as a new device.")
        }
        XCTAssertFalse(registrar.isRegistered)

        // The forge rejects the token kept on the device: it is no sign-in any more.
        let (stale, _) = try self.registrar([refused(401, "the forge rejected that token")], store: MemoryDeviceToken())
        do {
            try await stale.register(pushToken: String(repeating: "ab", count: 32), operatorToken: "fixture")
            XCTFail("the forge rejected the token")
        } catch {
            XCTAssertEqual(error, .notSignedIn("the forge rejected that token"))
            XCTAssertEqual(error.words, "The collector did not accept the token kept on this device (the forge rejected that token). "
                + "Sign out and sign in again under More, then turn notifications on.")
        }
        // Any other 403 is the collector's own sentence, as before.
        let (readOnly, _) = try self.registrar([try exchange("device-read-only")], store: MemoryDeviceToken())
        do {
            try await readOnly.register(pushToken: String(repeating: "ab", count: 32), operatorToken: "fixture-ro")
            XCTFail("a read-only account registers nothing")
        } catch {
            XCTAssertEqual(error, .refused("sam cannot operate the acme fleet"))
        }
    }

    func testRefusalsAreTheCollectorsWords() async throws {
        let (readOnly, _) = try registrar([try exchange("device-read-only")], store: MemoryDeviceToken())
        do {
            try await readOnly.register(pushToken: String(repeating: "ab", count: 32), operatorToken: "fixture-ro")
            XCTFail("a read-only account registers nothing")
        } catch {
            XCTAssertEqual(error.words, "sam cannot operate the acme fleet")
        }
        XCTAssertFalse(readOnly.isRegistered)
        // A collector that predates push answers 404 "not found".
        let old = Exchange(name: "old", path: "/api/devices", authorization: "token", request: nil, status: 404,
                           body: .object(["error": .string("not found")]))
        let (legacy, _) = try registrar([old], store: MemoryDeviceToken())
        do {
            try await legacy.register(pushToken: String(repeating: "ab", count: 32), operatorToken: "fixture")
            XCTFail("not served")
        } catch {
            XCTAssertEqual(error, .collector(.notServed))
            XCTAssertEqual(error.words, "This collector does not serve push registrations yet.")
        }
    }

    func testADeviceTokenLeavesOnlyWhereTheCollectorTakesOne() async throws {
        // The device's credential follows the operator's rule: none over plain HTTP on a tailnet, and
        // plain HTTP off the operator's networks is no endpoint at all.
        let transport = Recorded([])
        let tailnet = ControlClient(endpoint: try CollectorEndpoint("http://100.101.102.103:8790"), transport: transport)
        do {
            _ = try await tailnet.post("/api/devices/watch", body: [:], authorization: "Device d")
            XCTFail("a device token left over plain HTTP on a tailnet")
        } catch {
            XCTAssertTrue(transport.asked.isEmpty)
        }
        XCTAssertThrowsError(try CollectorEndpoint("http://203.0.113.7:8790"))
    }
}
