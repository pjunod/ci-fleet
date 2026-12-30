import XCTest
@testable import CIFleetKit

/// The coordination writes a person makes beside the decisions (cordon, host claim, controller role),
/// each as the collector was recorded accepting it, and through the machine to what it answered.
@MainActor
final class CoordinationRequestTests: XCTestCase {
    private let device = DeviceSession(session: "ios-0a1b2c3d")

    private func run(_ request: ControlRequest, _ answers: [Recorded.Answer]) async throws -> (ControlRunner, Recorded) {
        let transport = Recorded(answers)
        let client = ControlClient(endpoint: try CollectorEndpoint("http://127.0.0.1:8791"), transport: transport)
        let runner = ControlRunner(request: request, client: client, vault: FakeVault(), pending: MemoryPending(), sleep: { _ in })
        runner.send(.confirm)
        await runner.settle()
        return (runner, transport)
    }

    /// The request as sent, with the recorded request's ID in place of the one made here.
    private func sent(_ request: ControlRequest, like exchange: Exchange) -> JSONValue {
        var payload = request.payload
        if let recorded = exchange.request?["request_id"] { payload["request_id"] = recorded }
        return .object(payload)
    }

    func testACordonIsADisruptiveIntentOnTheHostAndIsAdmittedOrWaits() async throws {
        let exchanges = try Exchange.all()
        let free = try ControlRequest.cordon(host: "host3", ttl: 14400, reason: "disk swap", as: device)
        XCTAssertEqual(free.path, "/api/intents")
        XCTAssertEqual(sent(free, like: exchanges["cordon-admitted"]!), exchanges["cordon-admitted"]!.request)
        XCTAssertNotNil(free.payload["request_id"], "an intent is idempotent on its request ID")
        let (admitted, _) = try await run(free, [exchanges["cordon-admitted"]!.answer])
        guard case .accepted(let held) = admitted.state else { return XCTFail("\(admitted.state)") }
        XCTAssertEqual(held.record?["state"], "active")
        let claim = try JSONDecoder().decode(Claim.self, from: JSONEncoder().encode(try XCTUnwrap(held.record)))
        XCTAssertTrue(claim.isCordon(of: "host3"))
        XCTAssertFalse(claim.isCordon(of: "host2"))

        let behind = try ControlRequest.cordon(host: "host2", ttl: 14400, reason: "kernel update", as: device)
        XCTAssertEqual(sent(behind, like: exchanges["cordon-queued"]!), exchanges["cordon-queued"]!.request)
        let (queued, _) = try await run(behind, [exchanges["cordon-queued"]!.answer])
        guard case .accepted(let filed) = queued.state else { return XCTFail("\(queued.state)") }
        XCTAssertEqual(filed.record?["state"], "pending", "202: filed in the inbox, not admitted")
        XCTAssertEqual(filed.result, "it overlaps active holds")
        let request = try JSONDecoder().decode(FleetRequest.self, from: JSONEncoder().encode(try XCTUnwrap(filed.record)))
        XCTAssertTrue(request.isCordon(of: "host2"))

        let withdraw = ControlRequest.withdraw(request: request.id, as: device, title: "Withdraw the cordon of host2")
        XCTAssertEqual(withdraw.path, exchanges["cordon-withdrawn"]!.path)
        XCTAssertEqual(.object(withdraw.payload), exchanges["cordon-withdrawn"]!.request)
        let (withdrawn, _) = try await run(withdraw, [exchanges["cordon-withdrawn"]!.answer])
        guard case .accepted(let gone) = withdrawn.state else { return XCTFail("\(withdrawn.state)") }
        XCTAssertEqual(gone.record?["state"], "withdrawn")
    }

    func testACordonNeedsAReasonAndATermTheLedgerTakes() {
        XCTAssertThrowsError(try ControlRequest.cordon(host: "host2", ttl: 14400, reason: "", as: device))
        XCTAssertThrowsError(try ControlRequest.cordon(host: "host2", ttl: 30, reason: "x", as: device))
        XCTAssertThrowsError(try ControlRequest.cordon(host: "nuc 2", ttl: 3600, reason: "x", as: device))
        let long = try? ControlRequest.cordon(host: "host2", ttl: 3600, reason: String(repeating: "a", count: 400), as: device)
        XCTAssertEqual(long?.body["summary"]?.string?.count, 200, "the summary is cut to what the ledger takes")
    }

    func testAHostClaimIsGrantedReplayedAndRefusedWithTheReason() async throws {
        let exchanges = try Exchange.all()
        let claim = try ControlRequest.claim(host: "host1", memoryGiB: "4", cpus: "2", ttl: 3600, purpose: "bisect a flaky test",
                                             as: device)
        XCTAssertEqual(claim.path, "/api/claims")
        XCTAssertEqual(sent(claim, like: exchanges["claim-granted"]!), exchanges["claim-granted"]!.request)
        // The first answer is lost; the retry carries the same ID and finds the hold already made.
        let (runner, transport) = try await run(claim, [.failure(URLError(.networkConnectionLost)),
                                                        exchanges["claim-repeated"]!.answer])
        guard case .accepted(let outcome) = runner.state else { return XCTFail("\(runner.state)") }
        XCTAssertTrue(outcome.replayed)
        XCTAssertEqual(outcome.record?["resources"], .array(["host:host1"]))
        XCTAssertEqual(try transport.asked.map { try JSONDecoder().decode(JSONValue.self, from: $0.httpBody ?? Data())["request_id"] },
                       [.string(claim.id), .string(claim.id)])

        let (refused, _) = try await run(claim, [exchanges["claim-refused"]!.answer])
        XCTAssertEqual(refused.state, .refused(.conflict("a disruptive change intent holds it", actionID: nil)))
        let anywhere = try ControlRequest.claim(host: nil, memoryGiB: "512", cpus: "2", ttl: 3600, purpose: "a full link", as: device)
        XCTAssertEqual(sent(anywhere, like: exchanges["claim-refused-anywhere"]!), exchanges["claim-refused-anywhere"]!.request)
        let (nowhere, _) = try await run(anywhere, [.failure(URLError(.timedOut)), exchanges["claim-refused-anywhere"]!.answer])
        guard case .refused(.conflict(let said, nil)) = nowhere.state else { return XCTFail("\(nowhere.state)") }
        XCTAssertTrue(said.hasPrefix("no host can carry it (host1: "), said)
    }

    func testAClaimsFiguresAreCheckedBeforeThePrompt() {
        func refusal(_ memory: String, _ cpus: String, _ purpose: String = "p") -> String? {
            do {
                _ = try ControlRequest.claim(host: nil, memoryGiB: memory, cpus: cpus, ttl: 3600, purpose: purpose, as: device)
                return nil
            } catch {
                return error.message
            }
        }
        XCTAssertNil(refusal("0.5", "0"))
        XCTAssertEqual(try? ControlRequest.claim(host: nil, memoryGiB: "1,5", cpus: "1", ttl: 3600, purpose: "p", as: device)
            .body["need"]?["memory_mib"]?.int, 1536, "a decimal comma is a decimal point")
        XCTAssertNotNil(refusal("", "2"))
        XCTAssertNotNil(refusal("0", "2"))
        XCTAssertNotNil(refusal("2000", "2"))
        // Digits and one decimal mark: `Double` reads the rest of these, and "Infinity" as a number no `Int` holds.
        for odd in ["8f", "8d", "0x1p3", "Infinity", "inf", "NaN", "1e3", "-1", "1.2.3", "٨", String(repeating: "9", count: 400)] {
            XCTAssertNotNil(refusal(odd, "2"), odd)
        }
        XCTAssertNil(refusal("8.", "2"))
        XCTAssertNil(refusal(".5", "2"))
        XCTAssertNotNil(refusal("8", "many"))
        XCTAssertNotNil(refusal("8", "2", ""))
    }

    func testACancelledRunAndOneTheForgeNeverAnswered() async throws {
        let exchanges = try Exchange.all()
        let cancel = ControlRequest.control("cancel_run", target: "8855", reason: "superseded", repo: "acme/api",
                                            title: "Cancel run 8855")
        XCTAssertEqual(sent(cancel, like: exchanges["cancel-run-accepted"]!), exchanges["cancel-run-accepted"]!.request)
        let (done, _) = try await run(cancel, [exchanges["cancel-run-accepted"]!.answer])
        XCTAssertEqual(done.state, .accepted(ControlOutcome(actionID: "139c93207f7dcaefeda54f6e28b0f89f", result: "cancelled")))

        // The forge never answered the collector: recorded, not known to have happened, never said to be refused.
        let (lost, _) = try await run(cancel, [exchanges["cancel-run-uncertain"]!.answer])
        XCTAssertEqual(lost.state, .refused(.uncertain("forge request outcome is uncertain; not replayed",
                                                       actionID: "100db1f687e9d220cfd5f872fb95c97f")))
        let (again, _) = try await run(cancel, [.failure(URLError(.timedOut)), exchanges["cancel-run-uncertain-repeated"]!.answer])
        guard case .accepted(let outcome) = again.state else { return XCTFail("\(again.state)") }
        XCTAssertTrue(outcome.replayed, "the collector does not send it to the forge a second time")
    }

    func testTheRoleIsHandedOverAndRevokedAsAPerson() async throws {
        let exchanges = try Exchange.all()
        let holder = Holder(login: "sam", harness: "claude", session: "7f3a91c2-claude-session", effort: nil)
        let handover = try ControlRequest.handover(toSession: "41b0e7d2-codex-thread", harness: "codex", login: "", current: holder,
                                                   signedIn: "sam", reason: "claude is winding down", as: device)
        XCTAssertEqual(handover.path, "/api/controller/handover")
        XCTAssertEqual(.object(handover.payload), exchanges["role-handed-over"]!.request)
        XCTAssertNil(handover.payload["request_id"], "the role routes take no request ID; the role's state refuses a second one")
        let (handed, _) = try await run(handover, [exchanges["role-handed-over"]!.answer])
        guard case .accepted(let outcome) = handed.state else { return XCTFail("\(handed.state)") }
        XCTAssertEqual(outcome.record?["holder"]?["session"], "41b0e7d2-codex-thread")
        XCTAssertEqual(outcome.record?["epoch"]?.int, 2)
        let (twice, _) = try await run(handover, [.failure(URLError(.networkConnectionLost)),
                                                  exchanges["role-handover-repeated"]!.answer])
        XCTAssertEqual(twice.state, .refused(.settledBefore("that session already holds the role")))

        let revoke = ControlRequest.revokeRole(reason: "nobody is at that session", as: device)
        XCTAssertEqual(.object(revoke.payload), exchanges["role-revoked"]!.request)
        let (revoked, _) = try await run(revoke, [exchanges["role-revoked"]!.answer])
        guard case .accepted(let vacant) = revoked.state else { return XCTFail("\(revoked.state)") }
        XCTAssertEqual(vacant.record?["state"], "vacant")
        let (late, _) = try await run(revoke, [exchanges["role-already-vacant"]!.answer])
        XCTAssertEqual(late.state, .refused(.conflict("the controller role is already vacant", actionID: nil)))
    }

    func testAHandoverNamesAnotherSession() {
        let holder = Holder(login: "sam", harness: "claude", session: "7f3a91c2-claude-session", effort: nil)
        func refusal(_ session: String, _ harness: String = "claude", _ login: String = "") -> String? {
            do {
                _ = try ControlRequest.handover(toSession: session, harness: harness, login: login, current: holder,
                                                signedIn: "sam", reason: "", as: device)
                return nil
            } catch {
                return error.message
            }
        }
        XCTAssertEqual(refusal("7f3a91c2-claude-session"), "That session already holds the role.")
        XCTAssertNil(refusal("7f3a91c2-claude-session", "claude", "someone-else"), "the same session name under another login")
        XCTAssertNotNil(refusal(""))
        XCTAssertNotNil(refusal("has space"))
        XCTAssertNotNil(refusal("ok", "gpt"))
        XCTAssertNotNil(refusal("ok", "codex", "not a login"))
        let plain = try? ControlRequest.handover(toSession: "s1", harness: "codex", login: "", current: holder, signedIn: "sam",
                                                 reason: "", as: device)
        XCTAssertNil(plain?.body["reason"], "an empty reason is not sent: the ledger takes one or none")
    }
}
