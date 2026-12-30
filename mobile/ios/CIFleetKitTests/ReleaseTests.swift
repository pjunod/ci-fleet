import XCTest
@testable import CIFleetKit

/// Releases: the recorded view, what a build of an app would be, the three writes as the collector was
/// recorded taking them, and each way it refuses through the control machine.
final class ReleaseTests: XCTestCase {
    private let device = DeviceSession(session: "ios-0a1b2c3d")
    private let utc = TimeZone(identifier: "UTC")!

    private func view() throws -> ReleasesView { try Fixtures.decode(ReleasesView.self, "releases") }

    private func app(_ id: String) throws -> ReleaseApp {
        try XCTUnwrap(try view().apps.first { $0.id == id })
    }

    func testTheViewDecodes() throws {
        let view = try view()
        XCTAssertEqual(view.apps.map(\.id), ["cinema", "fleet", "curator", "link"])
        XCTAssertEqual(view.reporting.map(\.id), ["cinema", "fleet", "curator"])
        XCTAssertEqual(view.notReporting.map(\.id), ["link"])
        XCTAssertEqual(view.signingWords.line, "Signing Mac online, free")
        let cinema = try app("cinema")
        XCTAssertEqual(cinema.platforms.map(\.stateWord), ["2 waiting", "2 waiting", "2 waiting"])
        XCTAssertEqual(cinema.latestVersion, "0.12.0 (2841, 2848)")
        XCTAssertEqual(cinema.waiting?.first?.pr, 2134)
        XCTAssertEqual(cinema.builds?.first?.platforms["android"], 2845)
        XCTAssertEqual(cinema.builds?.last?.platforms.keys.sorted(), ["android", "ios", "tvos"], "a first build keeps its platforms")
        XCTAssertEqual(cinema.nextBuild(zone: utc), "Next \(Format.clock(1_795_891_260, zone: utc))")
        XCTAssertNil(cinema.progress(now: view.generated))
        XCTAssertEqual(cinema.pauses?.keys.sorted(), ["automatic", "external"])
        let fleet = try app("fleet")
        XCTAssertEqual(fleet.platforms.map(\.stateWord), ["Up to date", "Build failed"])
        XCTAssertEqual(fleet.failure?.platforms, ["android"])
        XCTAssertEqual(try app("link").platforms.map(\.stateWord), ["Unknown", "Unknown"])
    }

    func testAnAppWithOnlyWhatTheScreensNeedDecodes() throws {
        let text = #"{"generated": 1, "signing": {"state": "never"}, "apps": [{"id": "a", "name": "A", "platforms": [{"id": "ios"}], "new": 1}]}"#
        let view = try JSONDecoder().decode(ReleasesView.self, from: Data(text.utf8))
        XCTAssertEqual(view.signingWords.line, "Signing Mac not connected")
        XCTAssertEqual(view.notReporting.map(\.id), ["a"])
    }

    func testAPlatformNeverUploadedCanBeBuiltWhenTheOthersAreCurrent() throws {
        var app = try app("curator")
        XCTAssertFalse(app.hasSomethingToBuild)
        XCTAssertTrue(app.isCurrent)
        app.platforms[1].build = nil
        app.platforms[1].state = "unknown"
        XCTAssertTrue(app.hasSomethingToBuild)
        XCTAssertFalse(app.isCurrent)
        XCTAssertEqual(app.plan(), .init(platforms: [app.platforms[1]], rebuild: false))
    }

    func testThePlanTakesWhatChangedAndSaysWhenItRepeats() throws {
        XCTAssertEqual(try app("cinema").plan().platforms.map(\.id), ["ios", "tvos", "android"])
        XCTAssertFalse(try app("cinema").plan().rebuild)
        XCTAssertEqual(try app("fleet").plan().platforms.map(\.id), ["android"])
        XCTAssertTrue(try app("fleet").plan(only: ["ios"]).rebuild)
        XCTAssertEqual(try app("curator").plan().platforms, [])
        XCTAssertEqual(try app("link").plan().platforms.map(\.id), ["ios", "android"], "no upload yet")
        XCTAssertFalse(try app("link").plan().rebuild)
    }

    func testTheReview() throws {
        var view = try view()
        var cinema = try app("cinema")
        let review = ReleaseReview(app: cinema, view: view, only: nil)
        XCTAssertEqual(review.confirm, "Build 3 platforms")
        XCTAssertEqual(review.from, "main at 0000000000")
        XCTAssertEqual(review.goesTo, "TestFlight and Play internal testers, then external TestFlight testers automatically")
        XCTAssertEqual(review.wait, "The signing Mac is free. Starts within a minute.")
        XCTAssertNil(review.blocked)
        XCTAssertEqual(review.lead, "")

        XCTAssertEqual(ReleaseReview(app: cinema, view: view, only: []).blocked, "Choose at least one platform.")
        let repeated = ReleaseReview(app: try app("fleet"), view: view, only: ["ios"])
        XCTAssertEqual(repeated.confirm, "Build anyway")
        XCTAssertTrue(repeated.reasonRequired)
        XCTAssertEqual(repeated.blocked, "Fleet cannot be rebuilt unchanged.")

        var unread = cinema
        for index in unread.platforms.indices { unread.platforms[index].waiting = 0; unread.platforms[index].state = "unknown" }
        let blind = ReleaseReview(app: unread, view: view, only: ["ios"])
        XCTAssertTrue(blind.lead.hasPrefix("It is not known whether anything has changed"), blind.lead)
        XCTAssertTrue(blind.reasonRequired)
        for index in unread.platforms.indices { unread.platforms[index].state = "failed"; unread.platforms[index].known = true }
        XCTAssertTrue(unread.isCurrent)
        XCTAssertTrue(ReleaseReview(app: unread, view: view, only: ["ios"]).lead.hasPrefix("A new build would be identical"))
        for index in unread.platforms.indices { unread.platforms[index].known = false }
        XCTAssertFalse(unread.isCurrent)
        XCTAssertTrue(ReleaseReview(app: unread, view: view, only: ["ios"]).lead.hasPrefix("It is not known"))

        view.signing.state = "silent"
        view.signing.seenAt = view.generated - 840
        let silent = ReleaseReview(app: cinema, view: view, only: nil)
        XCTAssertEqual(silent.confirm, "Wait for it")
        XCTAssertEqual(silent.wait, "Signing Mac silent for 14 min")
        XCTAssertEqual(silent.request(app: cinema, reason: "", as: device).body["wait"], true)

        cinema.main?.state = "failure"
        cinema.main?.failing = ["unit / test"]
        XCTAssertEqual(ReleaseReview(app: cinema, view: view, only: nil).blocked, "Tests on main are failing: unit / test.")
    }

    func testTheWritesAreThoseTheCollectorWasRecordedTaking() throws {
        let exchanges = try Exchange.all()
        let cinema = try app("cinema")
        let build = ReleaseReview(app: cinema, view: try view(), only: nil).request(app: cinema, reason: "", as: device)
        XCTAssertEqual(build.path, exchanges["release-requested"]!.path)
        XCTAssertEqual(.object(build.payload), exchanges["release-requested"]!.request, "no request_id")
        let cancel = ControlRequest.releaseCancel(id: 1, name: "Cinema")
        XCTAssertEqual(cancel.path, exchanges["release-cancelled"]!.path)
        XCTAssertEqual(.object(cancel.payload), exchanges["release-cancelled"]!.request)
        XCTAssertEqual(String(decoding: try JSONEncoder().encode(cancel.payload), as: UTF8.self), #"{"id":1}"#,
                       "the collector takes a whole number only")
        let pause = ControlRequest.releasePause(app: "cinema", name: "Cinema", kind: "external", paused: true, reason: "bad build")
        XCTAssertEqual(pause.path, exchanges["release-paused"]!.path)
        XCTAssertEqual(.object(pause.payload), exchanges["release-paused"]!.request)
    }

    /// The state the machine is left in by one recorded answer to the first attempt.
    private func answered(_ name: String) throws -> ControlState {
        let exchange = try XCTUnwrap(try Exchange.all()[name])
        let answer = ControlAnswer(status: exchange.status, body: exchange.body)
        return ControlMachine.reduce(.sending(attempt: 1), .answered(answer)).state
    }

    func testEachAcceptance() throws {
        for name in ["release-requested", "release-cancelled", "release-paused"] {
            guard case .accepted(let outcome) = try answered(name) else { return XCTFail(name) }
            XCTAssertNil(outcome.actionID, "the sheet stays to say what happened")
        }
    }

    func testEachRefusalKeepsTheCollectorsReason() throws {
        XCTAssertEqual(try answered("release-unchanged"),
                       .refused(.conflict("ios has not changed since its last build", actionID: nil)))
        XCTAssertEqual(try answered("release-already-requested"),
                       .refused(.conflict("a Cinema build is already requested", actionID: nil)))
        XCTAssertEqual(try answered("release-signing-silent"),
                       .refused(.conflict("the signing Mac is not reporting", actionID: nil)))
        // The two the fixtures do not record, in cifleet/releases.py's words.
        for (code, said) in [("main_failing", "tests on main are failing: unit / test"),
                             ("not_buildable", "Its release process is not connected.")] {
            let answer = ControlAnswer(status: 409, body: .object(["code": .string(code), "error": .string(said)]))
            XCTAssertEqual(ControlMachine.reduce(.sending(attempt: 1), .answered(answer)).state,
                           .refused(.conflict(said, actionID: nil)))
        }
        let readOnly = try answered("release-read-only")
        XCTAssertEqual(readOnly, .identifying(message: "sam may not release Cinema"))
        XCTAssertEqual(ControlMachine.reduce(readOnly, .identified(canWrite: true, addressAllowed: true)).state,
                       .refused(.rejected(status: 403, "sam may not release Cinema")))
    }

    func testWhenIsSaidInTheReadersDays() {
        let now = 1_795_875_480
        XCTAssertEqual(ReleaseText.when(now - 60, now: now, zone: utc), "today \(Format.clock(now - 60, zone: utc))")
        XCTAssertEqual(ReleaseText.when(now - 86_400, now: now, zone: utc), "yesterday \(Format.clock(now, zone: utc))")
        XCTAssertEqual(ReleaseText.when(nil, now: now, zone: utc), "–")
    }

    func testALinkOpensAnAppsReleases() {
        XCTAssertEqual(Deeplink("more/releases/release/cinema")?.path, [.list(.releases), .release("cinema")])
        XCTAssertEqual(Deeplink("more/releases/release/cinema")?.text, "more/releases/release/cinema")
        XCTAssertEqual(Deeplink("more/releases").flatMap { Place(destination: $0.destination, path: $0.path) }, .releases)
    }
}
