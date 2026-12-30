import XCTest
@testable import CIFleetKit

final class AttentionTests: XCTestCase {
    func testDecodesTheNowRenderingsState() throws {
        let attention = try Fixtures.decode(Attention.self, "attention")
        let now = try Fixtures.now()

        XCTAssertEqual(attention.counts?.incidents, 2)
        XCTAssertEqual(attention.counts?.jobsWaiting, 7)
        XCTAssertEqual(attention.counts?.requests, 1)
        XCTAssertEqual(attention.counts?.attention, 3)
        XCTAssertEqual(attention.fresh, true)
        XCTAssertEqual(attention.generated.map { now - $0 }, 4)
        XCTAssertEqual(attention.sources?.reporting, 5)
        XCTAssertEqual(attention.sources?.expected, 6)
        XCTAssertEqual(attention.unavailable, [])

        XCTAssertEqual(attention.items.map(\.kind), ["pool_offline", "request", "agent_silent"])
        XCTAssertEqual(attention.items.map(\.glyph), ["diamond", "dashed_ring", "triangle"])
        XCTAssertEqual(attention.items[0].title, "Offline pool `ci-nonvoter-store`")
        XCTAssertEqual(attention.items[0].incidentIDs?.count, 2)
        XCTAssertEqual(attention.items[1].target?.route, "request")

        XCTAssertEqual(attention.inFlightScope, "all")
        XCTAssertEqual(attention.inFlight.map(\.shortID), ["a-52c9b7"])
        XCTAssertEqual(attention.inFlight[0].stateText, "Requested 2 min ago, not confirmed stopped.")
        XCTAssertEqual(attention.inFlight[0].detail, "Busy at last probe.")

        XCTAssertEqual(attention.waiting.total, 7)
        XCTAssertEqual(attention.waiting.byClass.map(\.label), ["offline only", "busy", "blocked"])
        XCTAssertEqual(attention.waiting.byClass.map(\.count), [3, 3, 1])
        let first = try XCTUnwrap(attention.waiting.jobs.first)
        XCTAssertEqual(first.name, "store-integration")
        XCTAssertEqual(first.pr, "#1340")
        XCTAssertEqual(first.since.map { Span.text(now - $0) }, "14 min")
        XCTAssertEqual(first.why, "Only runner store-01 (rack1) is offline: VM stopped.")
    }

    func testTheActorReadNarrowsTheScope() throws {
        XCTAssertEqual(try Fixtures.decode(Attention.self, "attention-actor").inFlightScope, "actor")
    }

    func testUnknownKeysAndMissingOptionalFieldsDoNotBreakDecoding() throws {
        let later = #"{"items": [{"id": "1", "kind": "new_kind", "title": "t", "added": {"x": 1}}], "in_flight": [],"#
            + #" "waiting": {"total": 0, "by_class": [], "jobs": []}, "counts": {"incidents": null}, "future": [1]}"#
        let attention = try JSONDecoder().decode(Attention.self, from: Data(later.utf8))
        XCTAssertEqual(attention.items[0].kind, "new_kind")
        XCTAssertNil(attention.counts?.incidents, "a count the collector could not read is nil, not zero")
        XCTAssertNil(attention.fresh)
    }

    func testARemovedRequiredFieldFails() {
        let broken = #"{"items": [], "waiting": {"total": 0, "by_class": [], "jobs": []}}"#
        XCTAssertThrowsError(try JSONDecoder().decode(Attention.self, from: Data(broken.utf8)))
    }

    func testEveryFixtureIsJSONTheAppCanHold() throws {
        for name in try Fixtures.names() {
            XCTAssertNoThrow(try Fixtures.decode(JSONValue.self, name), name)
        }
    }
}

final class TextTests: XCTestCase {
    func testSpansMatchTheCollectors() {
        XCTAssertEqual([4, 132, 840, 4320, 7200].map { Span.text($0) }, ["4 s", "2 min", "14 min", "1 h 12 min", "2 h"])
        XCTAssertEqual(Span.text(132, precise: true), "2 min 12 s")
        XCTAssertEqual(Span.text(-3), "0 s")
    }

    func testBackticksMarkIdentifiers() {
        let line = InlineCode("3 jobs. `store-01` on rack1")
        XCTAssertEqual(line.segments, [.init("3 jobs. "), .init("store-01", isCode: true), .init(" on rack1")])
        XCTAssertEqual(line.plain, "3 jobs. store-01 on rack1")
        XCTAssertEqual(InlineCode("an odd ` stays text").segments, [.init("an odd ` stays text")])
        XCTAssertEqual(InlineCode("`a``b`").segments, [.init("a", isCode: true), .init("b", isCode: true)])
    }
}
