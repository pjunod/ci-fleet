import XCTest
@testable import CIFleetKit

/// The control state machine as a table: state, event, next state, effects. The Android suite
/// (`ControlMachineTest.kt`) carries the same rows in the same order; a row changed here is changed
/// there in the same commit.
final class ControlMachineTests: XCTestCase {
    private typealias Row = (name: String, from: ControlState, event: ControlEvent, to: ControlState, effects: [ControlEffect])

    private static let accepted = ControlAnswer(status: 200, body: .object([
        "ok": true, "result": "queued for host2", "action_id": "0ff98a77", "transport": "legacy_volatile"]))
    private static let replayed = ControlAnswer(status: 200, body: .object([
        "ok": true, "result": "already recorded: queued_volatile; not replayed", "action_id": "0ff98a77",
        "replayed": true, "state": "queued_volatile"]))
    private static let guardedAgain = ControlAnswer(status: 200, body: .object([
        "ok": true, "action_id": "7d41e010", "state": "issued", "created": false]))
    private static let refused = ControlAnswer(status: 409, body: .object([
        "ok": false, "error": "no reporting agent can drain store-01", "action_id": "0a0c06b2"]))
    private static let decided = ControlAnswer(status: 409, body: .object(["error": "it is already approved"]))
    private static let approved = ControlAnswer(status: 200, body: .object([
        "ok": true, "request": .object(["id": "3f9c12ab", "state": "approved"])]))
    private static let claim = JSONValue.object(["id": "9d0e", "kind": "host", "state": "active",
                                                 "resources": .array(["host:host3"])])
    private static let granted = ControlAnswer(status: 200, body: .object([
        "granted": true, "claim": claim, "host": "host3", "left_memory_mib": .number(7168)]))
    private static let grantedAgain = ControlAnswer(status: 200, body: .object([
        "granted": true, "claim": claim, "replayed": true]))
    private static let filed = JSONValue.object(["id": "77aa", "kind": "intent", "state": "pending"])
    private static let queued = ControlAnswer(status: 202, body: .object([
        "granted": false, "pending": true, "request": filed, "reason": "it overlaps active holds",
        "holders": .array(["claude/7f3a91c2 (release build)"])]))
    private static let noRoom = ControlAnswer(status: 409, body: .object([
        "granted": false, "reason": "no host can carry it", "holders": .array([]), "hosts": .array([
            .object(["host": "host2", "reason": "6.8 GiB memory and 8 CPUs left after its promises; short of memory"]),
            .object(["host": "ws1", "reason": "no fresh agent report"])])]))
    private static let role = JSONValue.object(["state": "held", "epoch": .number(2),
                                                "holder": .object(["login": "sam", "harness": "codex", "session": "41b0"])])
    private static let handed = ControlAnswer(status: 200, body: .object(["ok": true, "role": role]))
    private static let vacant = ControlAnswer(status: 409, body: .object(["error": "the controller role is already vacant"]))
    private static let lost = ControlAnswer(status: 409, body: .object([
        "ok": false, "error": "forge request outcome is uncertain; not replayed", "action_id": "100db1f6", "uncertain": true]))
    private static let lostAgain = ControlAnswer(status: 200, body: .object([
        "ok": true, "result": "already recorded: delivery_unknown; not replayed", "action_id": "100db1f6",
        "replayed": true, "state": "delivery_unknown"]))
    private static let unsigned = ControlAnswer(status: 401, body: .object(["error": "the forge rejected that token"]))
    private static let forbidden = ControlAnswer(status: 403, body: .object(["error": "controls are not accepted from this address"]))
    private static let malformed = ControlAnswer(status: 400, body: .object(["error": "invalid JSON"]))
    private static let unavailable = ControlAnswer(status: 503, body: .object(["error": "coordination storage unavailable"]))
    private static let wordless = ControlAnswer(status: 418, body: nil)
    private static let portal = ControlAnswer(status: 200, body: nil)
    private static let listed = ControlAnswer(status: 200, body: .array(["ok"]))

    private static let done: [ControlEffect] = [.forget, .releaseToken]

    private static let table: [Row] = [
        // The sheet
        ("confirm asks for the token", .confirming, .confirm, .authorizing(sent: 0), [.readToken]),
        ("cancel sends nothing", .confirming, .cancel, .cancelled, []),
        ("an answer before anything was sent is ignored", .confirming, .answered(accepted), .confirming, []),
        // The prompt
        ("the token is released: remember, then send", .authorizing(sent: 0), .tokenReleased, .sending(attempt: 1),
         [.remember, .send(attempt: 1)]),
        ("no token is kept", .authorizing(sent: 0), .tokenMissing, .refused(.notSignedIn(nil)), []),
        ("the prompt is not passed", .authorizing(sent: 0), .tokenDenied("The prompt was cancelled."),
         .refused(.notAuthenticated("The prompt was cancelled.")), []),
        ("cancel cannot recall the prompt", .authorizing(sent: 0), .cancel, .authorizing(sent: 0), []),
        // Answers
        ("accepted with an action ID", .sending(attempt: 1), .answered(accepted),
         .accepted(ControlOutcome(actionID: "0ff98a77", result: "queued for host2")), done),
        ("a decision returns its record", .sending(attempt: 1), .answered(approved),
         .accepted(ControlOutcome(record: .object(["id": "3f9c12ab", "state": "approved"]))), done),
        ("a claim granted returns the hold", .sending(attempt: 1), .answered(granted),
         .accepted(ControlOutcome(record: claim)), done),
        ("a change over holds is filed and waits: its record is the request", .sending(attempt: 1), .answered(queued),
         .accepted(ControlOutcome(result: "it overlaps active holds", record: filed)), done),
        ("a role write returns the role as it now stands", .sending(attempt: 1), .answered(handed),
         .accepted(ControlOutcome(record: role)), done),
        ("admission refused: the reason and each host's", .sending(attempt: 1), .answered(noRoom),
         .refused(.conflict("no host can carry it (host2: 6.8 GiB memory and 8 CPUs left after its promises; short of memory; "
                            + "ws1: no fresh agent report)", actionID: nil)), done),
        ("refused and journaled", .sending(attempt: 1), .answered(refused),
         .refused(.conflict("no reporting agent can drain store-01", actionID: "0a0c06b2")), done),
        ("recorded, and the collector cannot say whether it took effect", .sending(attempt: 1), .answered(lost),
         .refused(.uncertain("forge request outcome is uncertain; not replayed", actionID: "100db1f6")), done),
        ("refused with no journal entry", .sending(attempt: 1), .answered(decided),
         .refused(.conflict("it is already approved", actionID: nil)), done),
        ("the token is not accepted", .sending(attempt: 1), .answered(unsigned),
         .refused(.notSignedIn("the forge rejected that token")), done),
        ("a 403 is looked into", .sending(attempt: 1), .answered(forbidden),
         .identifying(message: "controls are not accepted from this address"), [.identify]),
        ("any other refusal keeps its status and words", .sending(attempt: 1), .answered(malformed),
         .refused(.rejected(status: 400, "invalid JSON")), done),
        ("a refusal without words", .sending(attempt: 1), .answered(wordless),
         .refused(.rejected(status: 418, "The collector answered 418.")), done),
        ("the collector cannot say what it recorded", .sending(attempt: 1), .answered(unavailable),
         .unknown(attempts: 1, .said("coordination storage unavailable")), [.releaseToken]),
        ("a yes without the collector's JSON is not its answer: unknown, kept", .sending(attempt: 1), .answered(portal),
         .unknown(attempts: 1, .notTheCollector(status: 200)), [.releaseToken]),
        ("a yes whose JSON is no object is not its answer either", .sending(attempt: 1), .answered(listed),
         .unknown(attempts: 1, .notTheCollector(status: 200)), [.releaseToken]),
        // Which 403
        ("403: the address is refused", .identifying(message: "m"), .identified(canWrite: true, addressAllowed: false),
         .refused(.address("m")), done),
        ("403: the account is read-only", .identifying(message: "m"), .identified(canWrite: false, addressAllowed: true),
         .refused(.readOnly("m")), done),
        ("403: both; the address is said first", .identifying(message: "m"), .identified(canWrite: false, addressAllowed: false),
         .refused(.address("m")), done),
        ("403: whoami finds nothing wrong", .identifying(message: "m"), .identified(canWrite: true, addressAllowed: true),
         .refused(.rejected(status: 403, "m")), done),
        ("403: whoami could not be asked", .identifying(message: "m"), .identified(canWrite: nil, addressAllowed: nil),
         .refused(.rejected(status: 403, "m")), done),
        // A dropped connection
        ("first drop: retry in 1 s", .sending(attempt: 1), .connectionLost, .waitingToRetry(attempt: 1), [.retry(afterSeconds: 1)]),
        ("the retry sends the same request", .waitingToRetry(attempt: 1), .retryDue, .sending(attempt: 2), [.send(attempt: 2)]),
        ("second drop: retry in 3 s", .sending(attempt: 2), .connectionLost, .waitingToRetry(attempt: 2), [.retry(afterSeconds: 3)]),
        ("the last retry", .waitingToRetry(attempt: 2), .retryDue, .sending(attempt: 3), [.send(attempt: 3)]),
        ("third drop: the outcome is unknown and stays kept", .sending(attempt: 3), .connectionLost,
         .unknown(attempts: 3, .noAnswer), [.releaseToken]),
        ("stopping the retries does not undo an attempt", .waitingToRetry(attempt: 1), .cancel,
         .unknown(attempts: 1, .noAnswer), [.releaseToken]),
        ("a retry finds the first attempt recorded", .sending(attempt: 2), .answered(replayed),
         .accepted(ControlOutcome(actionID: "0ff98a77", result: "already recorded: queued_volatile; not replayed", replayed: true)),
         done),
        ("a guarded retry finds its action", .sending(attempt: 2), .answered(guardedAgain),
         .accepted(ControlOutcome(actionID: "7d41e010", replayed: true)), done),
        ("a retried decision refused: the first may have done it", .sending(attempt: 2), .answered(decided),
         .refused(.settledBefore("it is already approved")), done),
        ("a retried claim finds its hold", .sending(attempt: 2), .answered(grantedAgain),
         .accepted(ControlOutcome(replayed: true, record: claim)), done),
        ("a retried claim refused by admission was never recorded", .sending(attempt: 3), .answered(noRoom),
         .refused(.conflict("no host can carry it (host2: 6.8 GiB memory and 8 CPUs left after its promises; short of memory; "
                            + "ws1: no fresh agent report)", actionID: nil)), done),
        ("a retried role write refused: the first may have done it", .sending(attempt: 2), .answered(vacant),
         .refused(.settledBefore("the controller role is already vacant")), done),
        ("a retry finds the uncertain control recorded; its journal says what is known", .sending(attempt: 2), .answered(lostAgain),
         .accepted(ControlOutcome(actionID: "100db1f6", result: "already recorded: delivery_unknown; not replayed", replayed: true)),
         done),
        ("a retried control refused in the journal is that refusal", .sending(attempt: 2), .answered(refused),
         .refused(.conflict("no reporting agent can drain store-01", actionID: "0a0c06b2")), done),
        // Unknown
        ("asking again prompts again, and the attempts made still count", .unknown(attempts: 3, .noAnswer), .confirm,
         .authorizing(sent: 3), [.readToken]),
        ("asking again after the collector's 5xx keeps its attempt too", .unknown(attempts: 1, .said("m")), .confirm,
         .authorizing(sent: 1), [.readToken]),
        ("asked again: the next attempt goes; the request is already kept", .authorizing(sent: 3), .tokenReleased,
         .sending(attempt: 4), [.send(attempt: 4)]),
        ("asked again after stopping the retries: the round goes on", .authorizing(sent: 1), .tokenReleased,
         .sending(attempt: 2), [.send(attempt: 2)]),
        ("asked again and the prompt is not passed: still unknown, still kept", .authorizing(sent: 3),
         .tokenDenied("The prompt was cancelled."), .unknown(attempts: 3, .notAskedAgain("The prompt was cancelled.")), []),
        ("asked again with no token kept any more: still unknown", .authorizing(sent: 3), .tokenMissing,
         .unknown(attempts: 3, .notAskedAgain(ControlMachine.noToken)), []),
        ("asked again: a decision refused may be an earlier attempt's doing", .sending(attempt: 4), .answered(decided),
         .refused(.settledBefore("it is already approved")), done),
        ("asked again: a role write refused likewise", .sending(attempt: 4), .answered(vacant),
         .refused(.settledBefore("the controller role is already vacant")), done),
        ("asked again and found recorded", .sending(attempt: 4), .answered(replayed),
         .accepted(ControlOutcome(actionID: "0ff98a77", result: "already recorded: queued_volatile; not replayed", replayed: true)),
         done),
        ("asked again: a yes that is not the collector's keeps the count", .sending(attempt: 4), .answered(portal),
         .unknown(attempts: 4, .notTheCollector(status: 200)), [.releaseToken]),
        ("asked again and dropped: a new round, retry in 1 s", .sending(attempt: 4), .connectionLost,
         .waitingToRetry(attempt: 4), [.retry(afterSeconds: 1)]),
        ("the new round's second drop: retry in 3 s", .sending(attempt: 5), .connectionLost,
         .waitingToRetry(attempt: 5), [.retry(afterSeconds: 3)]),
        ("the new round ends unknown with every attempt counted", .sending(attempt: 6), .connectionLost,
         .unknown(attempts: 6, .noAnswer), [.releaseToken]),
        ("giving up forgets the request", .unknown(attempts: 3, .noAnswer), .cancel, .cancelled, [.forget]),
        // Ends
        ("accepted is final", .accepted(ControlOutcome(actionID: "0ff98a77")), .confirm, .accepted(ControlOutcome(actionID: "0ff98a77")), []),
        ("refused is final", .refused(.readOnly("m")), .confirm, .refused(.readOnly("m")), []),
        ("cancelled is final", .cancelled, .confirm, .cancelled, []),
        ("a late answer after the retries stopped is ignored", .unknown(attempts: 1, .noAnswer), .answered(accepted),
         .unknown(attempts: 1, .noAnswer), []),
    ]

    func testEveryRowOfTheTable() {
        XCTAssertEqual(Self.table.count, 60, "the table has the Android suite's rows")
        for row in Self.table {
            let step = ControlMachine.reduce(row.from, row.event)
            XCTAssertEqual(step.state, row.to, row.name)
            XCTAssertEqual(step.effects, row.effects, row.name)
        }
    }

    func testTheRetryScheduleCoversEveryAttempt() {
        XCTAssertEqual(ControlMachine.retryDelays.count, ControlMachine.maxAttempts - 1)
        XCTAssertEqual((1...7).map(ControlMachine.lastAttempt), [3, 3, 3, 6, 6, 6, 9], "attempts are counted across rounds")
    }
}

/// The journal's states as the phases the screens word.
final class ActionPhaseTests: XCTestCase {
    private func action(_ name: String, _ state: String, protection: String = "potentially_active", level: String? = nil) -> Action {
        Action(actionID: "a", incidentID: nil, commandID: nil, actor: "sam", origin: "operator", action: name,
               transport: "legacy_volatile", state: state, version: 1, protection: protection, createdAt: 0, updatedAt: 0,
               target: nil, evidence: nil, verification: level.map { .object(["level": .string($0)]) }, resolution: nil)
    }

    private func runner(paused: Bool, draining: Bool) throws -> Snapshot.Runner {
        try JSONDecoder().decode(Snapshot.Runner.self, from: Data(
            #"{"id":61,"name":"runner 61","online":true,"paused":\#(paused),"draining":\#(draining)}"#.utf8))
    }

    func testTheJournalStatesInOrder() throws {
        XCTAssertEqual(ActionPhase(action: action("drain", "requested")), .requested)
        XCTAssertEqual(ActionPhase(action: action("drain", "queued_volatile")), .requested)
        XCTAssertEqual(ActionPhase(action: action("drain", "offered_unacknowledged")), .offered)
        XCTAssertEqual(ActionPhase(action: action("drain", "agent_reported")), .reported, "a receipt is not the outcome")
        XCTAssertEqual(ActionPhase(action: action("drain", "refused", protection: "history_only")), .refused)
        XCTAssertEqual(ActionPhase(action: action("drain", "expired_undelivered", protection: "history_only")), .expired)
        XCTAssertEqual(ActionPhase(action: action("cancel_run", "delivery_unknown")), .uncertain)
        XCTAssertEqual(ActionPhase(action: action("cancel_run", "forge_request_returned", protection: "history_only")), .confirmed)
    }

    func testADrainIsConfirmedOnlyByItsOwner() throws {
        let reported = action("drain", "agent_reported")
        XCTAssertEqual(ActionPhase(action: reported, runner: try runner(paused: true, draining: true)), .reported)
        XCTAssertEqual(ActionPhase(action: reported, runner: try runner(paused: true, draining: false)), .confirmed)
        XCTAssertEqual(ActionPhase(action: reported, runner: nil), .reported, "an unread snapshot confirms nothing")
        let resumed = action("resume", "agent_reported")
        XCTAssertEqual(ActionPhase(action: resumed, runner: try runner(paused: true, draining: false)), .reported)
        XCTAssertEqual(ActionPhase(action: resumed, runner: try runner(paused: false, draining: false)), .confirmed)
    }

    func testAStartIsConfirmedByEvidenceNotByItsReceipt() throws {
        let recovery = try Fixtures.decode(ActionDetail.self, "recovery-action").action
        XCTAssertEqual(recovery.state, "owner_reported")
        XCTAssertEqual(ActionPhase(action: recovery), .reported)
        XCTAssertEqual(ActionPhase(action: action("start_vm", "owner_reported", protection: "history_only", level: "service_restored")),
                       .confirmed)
        XCTAssertTrue(ActionPhase.reported.isOpen)
        XCTAssertFalse(ActionPhase.confirmed.isOpen)
    }
}
