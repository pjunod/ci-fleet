import XCTest
@testable import CIFleetKit

/// A vault that holds a token in memory and answers its prompt as the test says.
final class FakeVault: TokenVault, @unchecked Sendable {
    private let lock = NSLock()
    private var token: String?
    private var denial: String?
    private(set) var prompts: [String] = []

    init(token: String? = "fixture", denial: String? = nil) {
        self.token = token
        self.denial = denial
    }

    func store(_ token: String) throws(VaultError) { lock.withLock { self.token = token } }
    func holdsToken() -> Bool { lock.withLock { token != nil } }
    func remove() throws(VaultError) { lock.withLock { token = nil } }

    func read(reason: String) async throws(VaultError) -> String {
        let (held, denied): (String?, String?) = lock.withLock {
            prompts.append(reason)
            return (token, denial)
        }
        if let denied { throw .denied(denied) }
        guard let held else { throw .empty }
        return held
    }

    var asked: [String] { lock.withLock { prompts } }
}

final class MemoryPending: PendingControlStore, @unchecked Sendable {
    private let lock = NSLock()
    private var kept: [PendingControl] = []

    func all() -> [PendingControl] { lock.withLock { kept } }
    func put(_ control: PendingControl) { lock.withLock { kept = kept.filter { $0.id != control.id } + [control] } }
    func remove(_ id: String) { lock.withLock { kept = kept.filter { $0.id != id } } }
}

/// The collector's recorded answers to the writes the apps make (mobile/contract/fixtures/exchanges.json).
struct Exchange: Decodable {
    let name: String
    let path: String
    let token: String
    let request: JSONValue?
    let status: Int
    let body: JSONValue

    static func all() throws -> [String: Exchange] {
        Dictionary(uniqueKeysWithValues: try Fixtures.decode([Exchange].self, "exchanges").map { ($0.name, $0) })
    }

    var answer: Recorded.Answer {
        .success((status, ["Content-Type": "application/json"], (try? JSONEncoder().encode(body)) ?? Data()))
    }
}

@MainActor
final class ControlRunnerTests: XCTestCase {
    private let drain = ControlRequest.control("drain", target: "runner 61", reason: "ahead of host2 kernel update",
                                               title: "Drain runner 61")

    private func runner(_ request: ControlRequest, _ answers: [Recorded.Answer], vault: FakeVault = FakeVault(),
                        pending: MemoryPending = MemoryPending(), resuming: PendingControl? = nil)
        throws -> (ControlRunner, Recorded, MemoryPending) {
        let transport = Recorded(answers)
        let client = ControlClient(endpoint: try CollectorEndpoint("http://127.0.0.1:8791"), transport: transport)
        return (ControlRunner(request: request, client: client, vault: vault, pending: pending, resuming: resuming,
                              sleep: { _ in }), transport, pending)
    }

    private func body(_ request: URLRequest) throws -> JSONValue {
        try JSONDecoder().decode(JSONValue.self, from: request.httpBody ?? Data())
    }

    func testADrainIsPromptedSentOnceAndAccepted() async throws {
        let exchanges = try Exchange.all()
        let vault = FakeVault()
        let (runner, transport, pending) = try runner(drain, [exchanges["drain-accepted"]!.answer], vault: vault)
        XCTAssertEqual(runner.state, .confirming)
        XCTAssertTrue(transport.asked.isEmpty, "nothing is sent before the person confirms")
        runner.send(.confirm)
        await runner.settle()
        XCTAssertEqual(runner.state, .accepted(ControlOutcome(actionID: "0ff98a772f76e2fa7861240d6e3be66f", result: "queued for host2")))
        XCTAssertEqual(vault.asked, ["Drain runner 61"], "one prompt, saying what it is for")
        let sent = try XCTUnwrap(transport.asked.first)
        XCTAssertEqual(transport.asked.count, 1)
        XCTAssertEqual(sent.url?.path, "/api/control")
        XCTAssertEqual(sent.value(forHTTPHeaderField: "Authorization"), "token fixture")
        XCTAssertEqual(try body(sent), .object(["action": "drain", "target": "runner 61",
                                                "reason": "ahead of host2 kernel update", "request_id": .string(drain.id)]))
        XCTAssertTrue(pending.all().isEmpty, "a definite answer leaves nothing kept")
    }

    func testARefusalIsShownWithItsJournalEntry() async throws {
        let exchanges = try Exchange.all()
        let request = ControlRequest.control("drain", target: "store-01", reason: "", title: "Drain store-01")
        let (runner, _, _) = try runner(request, [exchanges["drain-refused"]!.answer])
        runner.send(.confirm)
        await runner.settle()
        XCTAssertEqual(runner.state, .refused(.conflict("no reporting agent can drain store-01",
                                                        actionID: "0a0c06b2af33d15ec69dc791de96e2b5")))
    }

    func testAReadOnlyTokenAndARefusedAddressAreToldApart() async throws {
        let exchanges = try Exchange.all()
        let (readOnly, asked, _) = try runner(drain, [exchanges["control-read-only"]!.answer, exchanges["whoami-read-only"]!.answer])
        readOnly.send(.confirm)
        await readOnly.settle()
        XCTAssertEqual(readOnly.state, .refused(.readOnly(
            "sam cannot operate the acme fleet: it needs to own or administer acme or push to acme/api")))
        XCTAssertEqual(asked.asked.map { $0.url?.path }, ["/api/control", "/api/whoami"])

        let (address, _, _) = try runner(drain, [exchanges["control-address-refused"]!.answer,
                                                 exchanges["whoami-address-refused"]!.answer])
        address.send(.confirm)
        await address.settle()
        XCTAssertEqual(address.state, .refused(.address("controls are not accepted from this address")))
    }

    func testNoTokenAndARejectedTokenAreNotSignedIn() async throws {
        let exchanges = try Exchange.all()
        let (empty, transport, _) = try runner(drain, [], vault: FakeVault(token: nil))
        empty.send(.confirm)
        await empty.settle()
        XCTAssertEqual(empty.state, .refused(.notSignedIn(nil)))
        XCTAssertTrue(transport.asked.isEmpty)

        let (rejected, _, _) = try runner(drain, [exchanges["control-no-token"]!.answer])
        rejected.send(.confirm)
        await rejected.settle()
        XCTAssertEqual(rejected.state, .refused(.notSignedIn("sign in with your Forgejo token")))
    }

    func testAFailedPromptSendsNothing() async throws {
        let (runner, transport, pending) = try runner(drain, [], vault: FakeVault(denial: "The prompt was cancelled."))
        runner.send(.confirm)
        await runner.settle()
        XCTAssertEqual(runner.state, .refused(.notAuthenticated("The prompt was cancelled.")))
        XCTAssertTrue(transport.asked.isEmpty)
        XCTAssertTrue(pending.all().isEmpty)
    }

    func testADroppedConnectionRetriesWithTheSameRequestID() async throws {
        let exchanges = try Exchange.all()
        let vault = FakeVault()
        let (runner, transport, pending) = try runner(drain, [.failure(URLError(.networkConnectionLost)),
                                                              exchanges["drain-repeated"]!.answer], vault: vault)
        runner.send(.confirm)
        await runner.settle()
        XCTAssertEqual(runner.history, [.confirming, .authorizing(sent: 0), .sending(attempt: 1), .waitingToRetry(attempt: 1),
                                        .sending(attempt: 2), runner.state])
        guard case .accepted(let outcome) = runner.state else { return XCTFail("\(runner.state)") }
        XCTAssertEqual(outcome.actionID, "0ff98a772f76e2fa7861240d6e3be66f")
        XCTAssertTrue(outcome.replayed, "the first attempt had arrived; the collector did not carry it out twice")
        XCTAssertEqual(try transport.asked.map { try body($0)["request_id"] }, [.string(drain.id), .string(drain.id)])
        XCTAssertEqual(vault.asked.count, 1, "one prompt covers the retries of one control")
        XCTAssertTrue(pending.all().isEmpty)
    }

    func testThreeDropsLeaveTheOutcomeUnknownAndKept() async throws {
        let lost: Recorded.Answer = .failure(URLError(.timedOut))
        let exchanges = try Exchange.all()
        let (runner, transport, pending) = try runner(drain, [lost, lost, lost])
        runner.send(.confirm)
        await runner.settle()
        XCTAssertEqual(runner.state, .unknown(attempts: 3, .noAnswer))
        XCTAssertEqual(transport.asked.count, 3)
        XCTAssertEqual(pending.all().map(\.request), [drain])
        XCTAssertEqual(pending.all().first?.attempts, 3)

        // The app is opened again later: the kept control is asked about with its own request ID.
        let kept = try XCTUnwrap(pending.all().first)
        let vault = FakeVault()
        let (again, later, _) = try self.runner(kept.request, [exchanges["drain-repeated"]!.answer], vault: vault,
                                               pending: pending, resuming: kept)
        XCTAssertEqual(again.state, .unknown(attempts: 3, .noAnswer))
        again.send(.confirm)
        await again.settle()
        guard case .accepted(let outcome) = again.state else { return XCTFail("\(again.state)") }
        XCTAssertTrue(outcome.replayed)
        XCTAssertEqual(try body(try XCTUnwrap(later.asked.first))["request_id"], .string(drain.id))
        XCTAssertEqual(vault.asked.count, 1, "asking again is a read of the token, so it prompts")
        XCTAssertTrue(pending.all().isEmpty)
    }

    func testAskingAgainKeepsTheAttemptsThatWentBefore() async throws {
        let exchanges = try Exchange.all()
        // A decision's route takes no request ID: only the count of attempts says a refusal may be an earlier one's doing.
        let deny = ControlRequest.decision("deny", request: "3f9c12abea602675de5e3a9f64cec5fe", reason: "too late",
                                           as: DeviceSession(session: "ios-0a1b2c3d"), title: "Deny the change")
        let lost: Recorded.Answer = .failure(URLError(.timedOut))
        let (runner, _, pending) = try runner(deny, [lost, lost, lost])
        runner.send(.confirm)
        await runner.settle()
        XCTAssertEqual(runner.state, .unknown(attempts: 3, .noAnswer))
        let kept = try XCTUnwrap(pending.all().first)

        // Asked again and the prompt cancelled: nothing goes, and it is as unknown and as kept as it was.
        let (cancelled, unsent, _) = try self.runner(kept.request, [], vault: FakeVault(denial: "The prompt was cancelled."),
                                                     pending: pending, resuming: kept)
        cancelled.send(.confirm)
        await cancelled.settle()
        XCTAssertEqual(cancelled.state, .unknown(attempts: 3, .notAskedAgain("The prompt was cancelled.")))
        XCTAssertTrue(unsent.asked.isEmpty, "the token was not read, so nothing was sent")
        XCTAssertEqual(pending.all(), [kept], "it is not forgotten")

        // Asked again and sent: attempt 4, whose refusal may be what attempts 1 to 3 did.
        let (again, sent, _) = try self.runner(kept.request, [exchanges["request-already-decided"]!.answer],
                                               pending: pending, resuming: kept)
        again.send(.confirm)
        await again.settle()
        XCTAssertEqual(again.history, [.unknown(attempts: 3, .noAnswer), .authorizing(sent: 3), .sending(attempt: 4),
                                       .refused(.settledBefore("it is already approved"))])
        XCTAssertEqual(sent.asked.count, 1)
        XCTAssertTrue(pending.all().isEmpty)
    }

    func testAYesThatIsNotTheCollectorsLeavesTheOutcomeUnknown() async throws {
        // A captive portal answers every request with its own page and 200.
        let portal: Recorded.Answer = .success((200, ["Content-Type": "text/html"], Data("<html>Sign in to this network</html>".utf8)))
        let (runner, transport, pending) = try runner(drain, [portal])
        runner.send(.confirm)
        await runner.settle()
        XCTAssertEqual(runner.state, .unknown(attempts: 1, .notTheCollector(status: 200)))
        XCTAssertEqual(pending.all().map(\.request), [drain], "it stays kept")

        // Asked again in the same sheet, with no answer: the round goes on from attempt 2 and the count is kept.
        runner.send(.confirm)
        await runner.settle()
        XCTAssertEqual(runner.state, .unknown(attempts: 3, .noAnswer))
        XCTAssertEqual(transport.asked.count, 3)
        XCTAssertEqual(pending.all().first?.attempts, 3)
    }

    func testDecisionsAsAPersonAndARetryAfterALostAnswer() async throws {
        let exchanges = try Exchange.all()
        let device = DeviceSession(session: "ios-0a1b2c3d")
        let approve = ControlRequest.decision("approve", request: "3f9c12abea602675de5e3a9f64cec5fe",
                                              reason: "the release build can move", as: device, title: "Approve the change")
        XCTAssertEqual(.object(approve.payload), exchanges["request-approved"]!.request, "what the collector was recorded accepting")
        let (runner, transport, _) = try runner(approve, [exchanges["request-approved"]!.answer])
        runner.send(.confirm)
        await runner.settle()
        guard case .accepted(let outcome) = runner.state else { return XCTFail("\(runner.state)") }
        XCTAssertEqual(outcome.record?["state"], "approved")
        XCTAssertNil(outcome.actionID)
        XCTAssertEqual(transport.asked.first?.url?.path, exchanges["request-approved"]!.path)

        let deny = ControlRequest.decision("deny", request: "3f9c12abea602675de5e3a9f64cec5fe", reason: "too late",
                                           as: device, title: "Deny the change")
        let (late, _, _) = try self.runner(deny, [.failure(URLError(.networkConnectionLost)),
                                                  exchanges["request-already-decided"]!.answer])
        late.send(.confirm)
        await late.settle()
        XCTAssertEqual(late.state, .refused(.settledBefore("it is already approved")))

        let release = ControlRequest.release("81d2e08137f33a087ec91f95e9058713", heldBy: "7f3a91c2-claude-session",
                                             reason: "the build finished", as: device, title: "Release claim c-81d2")
        XCTAssertEqual(.object(release.payload), exchanges["claim-released"]!.request)
        XCTAssertEqual(release.path, exchanges["claim-released"]!.path)
    }

    func testAGuardedStartQuotesThePlanThatWasRead() throws {
        let plan = try Fixtures.decode(RecoveryPlan.self, "recovery-plan")
        let start = try XCTUnwrap(ControlRequest.recovery(resourceID: "c4a7f1e08b2d4936a5d0e7f31b9c6a28", plan: plan,
                                                          reason: "restore the store pool", title: "Start api-store-01"))
        XCTAssertEqual(start.path, "/api/recovery/start")
        XCTAssertEqual(Set(start.payload.keys), ["resource_id", "plan_hash", "precondition", "valid_until",
                                                 "authorization_seconds", "request_id", "reason"])
        XCTAssertEqual(start.payload["plan_hash"], .string(try XCTUnwrap(plan.planHash)))
        XCTAssertNil(ControlRequest.recovery(resourceID: "x", plan: RecoveryPlan(), reason: "", title: ""),
                     "no plan was read, so there is nothing to start")
    }

    func testATokenGoesOnlyWhereTheCollectorTakesOne() async throws {
        let transport = Recorded([])
        let https = ControlClient(endpoint: try CollectorEndpoint("https://fleet.example.ts.net:8443"), transport: transport)
        _ = try? await https.post("/api/whoami", body: [:], token: "t")
        XCTAssertEqual(transport.asked.first?.url?.scheme, "https")
        // The collector's LAN is where its operator transport takes a token over plain HTTP.
        let lan = ControlClient(endpoint: try CollectorEndpoint("http://127.0.0.1:8790"), transport: transport)
        _ = try? await lan.post("/api/whoami", body: [:], token: "t")
        XCTAssertEqual(transport.asked.count, 2)
        XCTAssertEqual(transport.asked.last?.value(forHTTPHeaderField: "Authorization"), "token t")
        // It takes none over plain HTTP on a tailnet, so none leaves: nothing is asked.
        let tailnet = ControlClient(endpoint: try CollectorEndpoint("http://100.101.102.103:8790"), transport: transport)
        do {
            _ = try await tailnet.post("/api/whoami", body: [:], token: "t")
            XCTFail("a token left over plain HTTP on a tailnet")
        } catch {
            guard case .unreachable(let said) = error else { return XCTFail("\(error)") }
            XCTAssertTrue(said.hasPrefix("A token is sent only over HTTPS"), said)
        }
        XCTAssertEqual(transport.asked.count, 2, "the token never reached the transport")
        XCTAssertThrowsError(try CollectorEndpoint("http://203.0.113.7:8790"), "plain HTTP off the operator's networks is never an endpoint")
    }

    func testSignInAndSignOut() async throws {
        let exchanges = try Exchange.all()
        let transport = Recorded([exchanges["whoami"]!.answer, exchanges["signout"]!.answer,
                                  .success((401, [:], Data(#"{"error":"the forge rejected that token"}"#.utf8)))])
        let client = ControlClient(endpoint: try CollectorEndpoint("http://127.0.0.1:8791"), transport: transport)
        let who = try await client.whoami(token: "fixture")
        XCTAssertEqual(who, Operator(login: "sam", canWrite: true, org: "acme", address: "127.0.0.1", addressAllowed: true))
        try await client.signOut(token: "fixture")
        XCTAssertEqual(transport.asked.map { $0.url?.path }, ["/api/whoami", "/api/signout"])
        do {
            _ = try await client.whoami(token: "revoked")
            XCTFail("a rejected token is not an operator")
        } catch {
            XCTAssertEqual(error, .status(401))
        }
    }
}
