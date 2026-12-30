import XCTest
@testable import CIFleetKit

final class MoreListTests: XCTestCase {
    func testCapacity() throws {
        let view = try Fixtures.decode(CapacityView.self, "capacity")
        XCTAssertEqual(view.items.count, 10)
        XCTAssertEqual(view.totals?.registered, 9)
        XCTAssertEqual(view.totals?.onlineRegistrations, 6)
        XCTAssertEqual(view.burden?.quality, "insufficient_samples")
        let store = try XCTUnwrap(view.items.first { $0.repo == "acme/api" && $0.labels == ["ci-nonvoter-store"] })
        XCTAssertEqual(store.readyJobsUncertain, 2)
        XCTAssertEqual(store.recommendation?.category, "qualify_alternative")
        XCTAssertEqual(store.recommendation?.executable, false)
    }

    func testOverflow() throws {
        let status = try Fixtures.decode(OverflowStatus.self, "overflow")
        XCTAssertEqual(status.state, "ok")
        XCTAssertEqual(status.live, true)
        XCTAssertEqual(status.age, 4)
        let silent = try JSONDecoder().decode(OverflowStatus.self, from: Data(#"{"state": "missing", "live": false, "age": null}"#.utf8))
        XCTAssertNil(silent.pools, "a scaler that has sent nothing has no pools, not empty ones")
    }

    func testPullRequestsTypedFromSnapshot() throws {
        let snapshot = try Fixtures.decode(Snapshot.self, "snapshot")
        XCTAssertEqual(snapshot.prs?.count, 7)
        let held = try XCTUnwrap(snapshot.prs?.first { $0.number == 1340 })
        XCTAssertEqual([held.checks?.passed, held.checks?.total], [0, 3])
        XCTAssertEqual(held.group, "attention")
        XCTAssertEqual(snapshot.forge?.repos?.map(\.pullsLoaded), [true, true])
        let json = #"{"hosts": [], "runners": [], "jobs": {"running": [], "waiting": [], "blocked": []}, "pools": [], "#
            + #""prs": [{"repo": "acme/api", "number": 7, "title": "t", "state": "running", "group": "ci", "#
            + #""conflict": null, "checks": {"passed": 1, "total": 3, "failed": 0, "green": false}, "#
            + #""approvals": {"required": 1, "given": null}, "eta": 120, "extra": 1}]}"#
        let typed = try JSONDecoder().decode(Snapshot.self, from: Data(json.utf8))
        let pr = try XCTUnwrap(typed.prs?.first)
        XCTAssertEqual(pr.id, "acme/api#7")
        XCTAssertEqual(pr.checks?.total, 3)
        XCTAssertNil(pr.conflict)
        XCTAssertNil(pr.approvals?.given)
    }

    func testLane() throws {
        let lane = try Fixtures.decode(LaneView.self, "lane")
        XCTAssertEqual(lane.mode?.mode, "off")
        XCTAssertEqual(lane.mode?.paused, false)
        XCTAssertEqual(lane.controller?.state, "idle")
        XCTAssertEqual(lane.controller?.explanation, "no evaluation yet")
        XCTAssertEqual(lane.kpis?.heavyRuns, 0)
        XCTAssertNil(lane.kpis?.runsPerMergedPR)
        XCTAssertEqual(lane.last24h?.count, 24)
        XCTAssertEqual(lane.active?.count, 0)
        XCTAssertEqual(lane.built?.batchExecution, false)
    }

    func testSchedulerUnconfigured() throws {
        let view = try Fixtures.decode(SchedulerView.self, "scheduler")
        XCTAssertFalse(view.configured)
        XCTAssertNil(view.controller)
    }

    func testSchedulerConfigured() throws {
        let json = #"{"configured": true, "now": 100, "received": 90, "controller": {"mode": "enabled", "#
            + #""generation": 3, "hosts": [{"name": "h1", "enabled": true, "drain": "none", "health": "reachable", "#
            + #""available": {"vcpus": 8, "memory_mib": 16384, "disk_bytes": 1}, "reserved": null, "valid_until": 120}], "#
            + #""queue_status": {"observed_at": 95, "attempts": [{"state": "waiting", "repo": "r"}]}}}"#
        let view = try JSONDecoder().decode(SchedulerView.self, from: Data(json.utf8))
        let host = try XCTUnwrap(view.controller?.hosts?.first)
        XCTAssertEqual(host.available?.memoryMiB, 16384)
        XCTAssertNil(host.reserved)
        XCTAssertEqual(view.controller?.queueStatus?.attempts?.first?.state, "waiting")
    }

    func testFailures() throws {
        let view = try Fixtures.decode(FailuresView.self, "failures")
        XCTAssertEqual(view.days, 7)
        XCTAssertEqual(view.total, 0)
        XCTAssertEqual(view.bySide?["runner"], 0)
        XCTAssertEqual(view.causes?.count, 0)
        XCTAssertEqual(view.pending, 0)
        XCTAssertNil(view.oldest)
    }

    func testCatalog() throws {
        let view = try Fixtures.decode(CatalogView.self, "catalog")
        XCTAssertEqual(view.revision, 0)
        XCTAssertEqual(view.repo, "acme/api")
        XCTAssertEqual(view.branch, "main")
        XCTAssertEqual(view.jobs?.count, 0)
        XCTAssertEqual(view.editable, false)
    }

    func testOperationsFields() throws {
        let view = try Fixtures.decode(OperationsView.self, "operations")
        XCTAssertEqual(view.observationStale, false)
        XCTAssertEqual(view.committedAt, 1795875476)
        XCTAssertEqual(view.sources?["agent:rack1"]?.quality, "unknown")
    }
}
