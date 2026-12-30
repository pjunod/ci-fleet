import XCTest
@testable import CIFleetKit

/// What the device keeps, and what it will not read.
final class DeviceStateTests: XCTestCase {
    private func control(_ number: Int) -> PendingControl {
        PendingControl(request: .control("drain", target: "runner \(number)", reason: "", title: "Drain runner \(number)"),
                       sentAt: Date(timeIntervalSince1970: 1_000 + Double(number)), attempts: 1)
    }

    func testControlsKeptAtTheSameMomentAreAllKept() throws {
        let suite = "cifleet.tests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let endpoint = try CollectorEndpoint("http://127.0.0.1:8797")
        // Two stores on one list, as two accounts on one collector would be.
        let stores = [DefaultsPendingStore(endpoint: endpoint, defaults: defaults), DefaultsPendingStore(endpoint: endpoint, defaults: defaults)]
        let controls = (1...200).map(control)
        // Each put reads the list and writes it back: outside one lock, some would write a list without the others.
        DispatchQueue.concurrentPerform(iterations: controls.count) { stores[$0 % 2].put(controls[$0]) }
        XCTAssertEqual(Set(stores[0].all().map(\.id)), Set(controls.map(\.id)))
        // The same for the answers that settle them, with a retry counted on one meanwhile.
        var stays = controls[0]
        stays.attempts = 2
        DispatchQueue.concurrentPerform(iterations: controls.count) { index in
            if index == 0 { stores[1].put(stays) } else { stores[index % 2].remove(controls[index].id) }
        }
        XCTAssertEqual(stores[0].all(), [stays])
    }

    func testANumberNoIntCanHoldIsNoIntAndNoTrap() throws {
        let decoded = try JSONDecoder().decode([String: JSONValue].self, from: Data(
            #"{"whole":3,"big":1e300,"edge":9223372036854775808,"negative":-1e300,"part":2.5,"text":"3"}"#.utf8))
        XCTAssertEqual(decoded["whole"]?.int, 3)
        for key in ["big", "edge", "negative", "part", "text", "absent"] { XCTAssertNil(decoded[key]?.int, key) }
        XCTAssertNil(JSONValue.number(.infinity).int)
        XCTAssertNil(JSONValue.number(.nan).int)
        XCTAssertEqual(JSONValue.number(-0.0).int, 0)
    }

    func testMemoryInMiBIsWordedWithoutMultiplyingItUp() {
        XCTAssertEqual(Format.gib(mib: 32768), "32 GiB")
        XCTAssertEqual(Format.gib(mib: 6963), Format.gib(6963 * 1_048_576))
        XCTAssertEqual(Format.need(memoryMiB: 8192, cpus: 4), "mem=8G cpu=4")
        // A number of MiB that is not a number of bytes an Int holds is still only a number.
        XCTAssertEqual(Format.gib(mib: .max), "9007199254740992 GiB")
        XCTAssertEqual(Format.percent(.max, of: 1), "9223372036854775807%", "a share past an Int is held, not a trap")
        XCTAssertEqual(Format.percent(.min, of: 1), "-9223372036854775808%")
        XCTAssertEqual(Format.need(memoryMiB: .max, cpus: nil), "mem=9007199254740992G")
    }

    func testLaunchArgumentsCanBeIgnored() {
        let defaults = UserDefaults.standard
        let before = defaults.volatileDomain(forName: UserDefaults.argumentDomain)
        defer {
            defaults.removeVolatileDomain(forName: UserDefaults.argumentDomain)
            defaults.setVolatileDomain(before, forName: UserDefaults.argumentDomain)
        }
        defaults.removeVolatileDomain(forName: UserDefaults.argumentDomain)
        defaults.setVolatileDomain(["cifleet.test.collectorURL": "http://127.0.0.1:1", "cifleet.test.route": "more"],
                                   forName: UserDefaults.argumentDomain)
        XCTAssertEqual(defaults.string(forKey: "cifleet.test.route"), "more", "an argument is read before anything kept")
        defaults.ignoreLaunchArguments()
        XCTAssertNil(defaults.string(forKey: "cifleet.test.collectorURL"))
        XCTAssertNil(defaults.string(forKey: "cifleet.test.route"))
    }
}

final class FreshnessTests: XCTestCase {
    func testOneMissIsToleratedAndTheSecondIsStale() {
        var freshness = Freshness()
        XCTAssertEqual(freshness.link, .connecting)
        freshness.answered(fresh: true)
        XCTAssertTrue(freshness.isLive)
        freshness.failed(.timedOut)
        XCTAssertEqual(freshness.link, .live)
        freshness.failed(.status(503))
        XCTAssertEqual(freshness.link, .stale(missed: 2))
        freshness.failed(.undecodable("x"))
        XCTAssertEqual(freshness.link, .stale(missed: 3))
        freshness.answered(fresh: true)
        XCTAssertEqual([freshness.isLive, freshness.missed == 0], [true, true])
    }

    func testAConnectionThatCannotBeMadeIsUnavailableAtOnce() {
        var freshness = Freshness()
        freshness.answered(fresh: true)
        freshness.failed(.unreachable("Could not connect to the server."))
        XCTAssertEqual(freshness.link, .unavailable("Could not connect to the server."))
        freshness.failed(.timedOut)
        XCTAssertEqual(freshness.link, .stale(missed: 2), "a hang after a refusal is still not current")
    }

    func testAnAnsweringCollectorWithAnOldSnapshotIsNotLive() {
        var freshness = Freshness()
        freshness.answered(fresh: false)
        XCTAssertEqual(freshness.link, .collectorStale)
        XCTAssertFalse(freshness.isLive)
    }

    func testNeverLiveBeforeAnAnswer() {
        var freshness = Freshness()
        freshness.failed(.timedOut)
        XCTAssertEqual(freshness.link, .connecting)
        freshness.failed(.notServed)
        XCTAssertEqual(freshness.link, .unavailable("This collector does not serve what needs you yet."))
    }
}

@MainActor
final class ModelTests: XCTestCase {
    func testAgesComeFromTheCollectorsClockPlusTimeSinceItsAnswer() async throws {
        let body = try Fixtures.data("attention")
        let transport = Recorded([
            .success((200, ["ETag": "\"a\"", "X-CI-Fleet-Now": "1000", "X-CI-Fleet-Generated": "996"], body)),
            .failure(URLError(.cannotConnectToHost)),
        ])
        let start = Date(timeIntervalSince1970: 50)
        let model = AttentionModel(client: CollectorClient(endpoint: try CollectorEndpoint("http://localhost"), transport: transport),
                                   clock: { start })
        XCTAssertNil(model.age(at: start))

        await model.refresh()
        XCTAssertTrue(model.freshness.isLive)
        XCTAssertEqual(model.age(at: start), 4)
        XCTAssertEqual(model.age(at: start.addingTimeInterval(3)), 7)
        XCTAssertEqual(model.collectorNow(at: start.addingTimeInterval(3)), 1003)

        await model.refresh()
        XCTAssertEqual(model.freshness.link, .unavailable(URLError(.cannotConnectToHost).localizedDescription))
        XCTAssertNotNil(model.value, "what was read stays, to be shown as old")
        XCTAssertEqual(model.sinceAnswer(at: start.addingTimeInterval(9)), 9)
    }
}

@MainActor
final class PollerTests: XCTestCase {
    func testPollsAtOnceWhenVisibleAndNotAtAllWhenHidden() async {
        let (sleeps, wake) = AsyncStream.makeStream(of: Void.self)
        var ticks = 0
        let ticked = expectation(description: "ticked twice")
        ticked.expectedFulfillmentCount = 2
        let poller = Poller(sleep: { _ in
            var iterator = sleeps.makeAsyncIterator()
            _ = await iterator.next()
            try Task.checkCancellation()
        }, tick: {
            ticks += 1
            ticked.fulfill()
        })
        XCTAssertFalse(poller.isRunning)

        poller.setVisible(true)
        poller.setVisible(true)
        wake.yield()
        await fulfillment(of: [ticked], timeout: 5)
        XCTAssertEqual(ticks, 2, "one on becoming visible, one after the interval")

        poller.setVisible(false)
        XCTAssertFalse(poller.isRunning)
        wake.yield()
        try? await Task.sleep(for: .milliseconds(50))
        XCTAssertEqual(ticks, 2, "hidden: no further polls")
        wake.finish()
    }
}
