import XCTest
@testable import CIFleetKit

final class ContractModelTests: XCTestCase {
    func testSnapshot() throws {
        let snapshot = try Fixtures.decode(Snapshot.self, "snapshot")
        XCTAssertEqual(snapshot.counts?.registered, 9)
        XCTAssertEqual(snapshot.counts?.waiting, 6)
        XCTAssertEqual(snapshot.fresh, true)
        XCTAssertEqual(snapshot.oldestWait, 846)
        XCTAssertEqual(snapshot.classes?["offline_only"], 3)
        let runner = try XCTUnwrap(snapshot.runners.first { $0.name == "runner 60" })
        XCTAssertEqual(runner.draining, true)
        XCTAssertEqual(runner.paused, true)
        let waiting = try XCTUnwrap(snapshot.jobs.waiting.first { $0.name == "store-integration" })
        XCTAssertEqual(waiting.kind, "offline_only")
        XCTAssertEqual(waiting.pr, "#1340")
        XCTAssertEqual(snapshot.jobs.running.count, 5)
        XCTAssertEqual(snapshot.jobs.blocked.map(\.name), ["merge-gate"])
        XCTAssertEqual(snapshot.hosts.count, 6)
        XCTAssertEqual(snapshot.pools.count, 5)
        XCTAssertEqual(snapshot.drift?.count, 5)
        XCTAssertEqual(snapshot.agents?["api-heavy-60"]?.role, "guest")
        XCTAssertEqual(snapshot.overflow?.state, "ok")
    }

    func testSnapshotIgnoresUnknownKeysAndMissingOptionalFields() throws {
        let json = #"{"hosts": [], "runners": [{"id": 1, "name": "r", "future": {"a": 1}}], "#
            + #""jobs": {"running": [], "waiting": [], "blocked": []}, "pools": [], "brand_new": [1, 2]}"#
        let snapshot = try JSONDecoder().decode(Snapshot.self, from: Data(json.utf8))
        XCTAssertEqual(snapshot.runners.map(\.name), ["r"])
        XCTAssertNil(snapshot.runners[0].draining)
        XCTAssertNil(snapshot.counts)
        XCTAssertNil(snapshot.overflow)
    }

    func testOperations() throws {
        let view = try Fixtures.decode(OperationsView.self, "operations")
        XCTAssertEqual(view.incidents.count, 3)
        XCTAssertEqual(view.incidents.filter { $0.kind == "pool_offline" }.count, 2)
        XCTAssertEqual(view.incidents.filter { $0.kind == "agent_silent" }.count, 1)
        XCTAssertEqual(view.counts?.openIncidents, 3)
        XCTAssertEqual(view.sourcesTotal, 19)
        XCTAssertEqual(view.sources?["forge:poll"]?.status, "ok")
        XCTAssertEqual(view.aggregates?.actions?.first { $0.state == "agent_reported" }?.count, 2)
    }

    func testIncidents() throws {
        let page = try Fixtures.decode(IncidentsPage.self, "incidents")
        XCTAssertEqual(page.incidents.map(\.kind), ["pool_offline", "agent_silent", "pool_offline"])
        XCTAssertEqual(page.truncated, false)
        XCTAssertNil(page.nextAfter)
        XCTAssertEqual(page.incidents[0].lifecycle, "open")
    }

    func testIncidentDetail() throws {
        let detail = try Fixtures.decode(IncidentDetail.self, "incident")
        XCTAssertEqual(detail.incident.incidentID, "121f7305e164f98215c0e0b73abb1e85")
        XCTAssertEqual(detail.incident.kind, "pool_offline")
        XCTAssertEqual(detail.actions?.count, 0)
        XCTAssertEqual(detail.journalURL, "/api/journal?incident_id=121f7305e164f98215c0e0b73abb1e85")
        XCTAssertEqual(detail.incident.impact?["ready_jobs"]?.int, 2)
    }

    func testAction() throws {
        let detail = try Fixtures.decode(ActionDetail.self, "action")
        XCTAssertEqual(detail.action.state, "agent_reported")
        XCTAssertEqual(detail.action.action, "drain")
        XCTAssertEqual(detail.action.actor, "sam")
        XCTAssertEqual(detail.action.target?["target"]?.string, "runner 60")
        XCTAssertEqual(detail.action.verification?["level"]?.string, "unverified")
    }

    func testJournal() throws {
        let page = try Fixtures.decode(JournalPage.self, "journal-action")
        XCTAssertEqual(page.events.map(\.seq), [20, 19, 18, 17])
        XCTAssertEqual(page.events.first?.kind, "agent_result_observed")
        XCTAssertEqual(page.events.last?.kind, "control_request_observed")
        XCTAssertEqual(page.truncated, false)
    }

    func testClaims() throws {
        let view = try Fixtures.decode(ClaimsView.self, "claims")
        let claim = try XCTUnwrap(view.active.first)
        XCTAssertEqual(claim.kind, "host")
        XCTAssertEqual(claim.resources, ["host:host2"])
        XCTAssertEqual(claim.holder?.harness, "claude")
        XCTAssertEqual(claim.purpose, "release build")
        XCTAssertEqual(claim.need?.memoryMiB, 32768)
    }

    func testIntents() throws {
        let view = try Fixtures.decode(ClaimsView.self, "intents")
        XCTAssertEqual(view.active.count, 0)
        XCTAssertEqual(view.ended?.count, 0)
    }

    func testBrief() throws {
        let brief = try Fixtures.decode(Brief.self, "brief")
        XCTAssertEqual(brief.hosts.map(\.host), ["host1", "host2", "host3", "rack1", "ws1"])
        XCTAssertEqual(brief.waitingTotal, 6)
        XCTAssertEqual(brief.claims?.first?.holder?.harness, "claude")
        XCTAssertEqual(brief.controller?.role?.state, "held")
        XCTAssertEqual(brief.controller?.inbox?.pending, 1)
        XCTAssertEqual(brief.hosts.first { $0.host == "rack1" }?.cpus, 32)
    }

    func testController() throws {
        let view = try Fixtures.decode(ControllerView.self, "controller")
        XCTAssertEqual(view.role.state, "held")
        XCTAssertEqual(view.role.holder?.session, "7f3a91c2-claude-session")
        XCTAssertEqual(view.role.epoch, 1)
        XCTAssertEqual(view.role.timeout, 900)
        XCTAssertEqual(view.inbox?.latestSeq, 2)
    }

    func testControllerInbox() throws {
        let inbox = try Fixtures.decode(ControllerInbox.self, "controller-inbox")
        let pending = inbox.open.filter { $0.state == "pending" }
        XCTAssertEqual(pending.count, 1)
        XCTAssertEqual(pending[0].kind, "intent")
        XCTAssertEqual(pending[0].conflicts?.count, 1)
        XCTAssertEqual(pending[0].requester?.harness, "codex")
        XCTAssertEqual(inbox.open.first { $0.state == "queued" }?.decidedBy?.role, "controller")
    }

    func testRequest() throws {
        let detail = try Fixtures.decode(RequestDetail.self, "request")
        XCTAssertEqual(detail.request.id, "3f9c12abea602675de5e3a9f64cec5fe")
        XCTAssertEqual(detail.request.summary, "kernel update and reboot")
        XCTAssertEqual(detail.request.state, "pending")
        XCTAssertEqual(detail.request.resources, ["host:host2"])
        XCTAssertNil(detail.request.decidedBy)
        XCTAssertEqual(detail.request.conflicts?.first?.holder?.login, "sam")
    }
}
