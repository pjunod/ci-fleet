package tv.plurx.cifleet.core

import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertTrue
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.add
import kotlinx.serialization.json.addJsonObject
import kotlinx.serialization.json.buildJsonArray
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import kotlinx.serialization.json.putJsonArray
import kotlinx.serialization.json.putJsonObject
import org.junit.Test
import tv.plurx.cifleet.core.control.ActionPhase
import tv.plurx.cifleet.core.control.ControlAnswer
import tv.plurx.cifleet.core.control.ControlDoubt
import tv.plurx.cifleet.core.control.ControlEffect
import tv.plurx.cifleet.core.control.ControlEffect.Forget
import tv.plurx.cifleet.core.control.ControlEffect.Identify
import tv.plurx.cifleet.core.control.ControlEffect.ReadToken
import tv.plurx.cifleet.core.control.ControlEffect.ReleaseToken
import tv.plurx.cifleet.core.control.ControlEffect.Remember
import tv.plurx.cifleet.core.control.ControlEffect.Retry
import tv.plurx.cifleet.core.control.ControlEffect.Send
import tv.plurx.cifleet.core.control.ControlEvent
import tv.plurx.cifleet.core.control.ControlEvent.Answered
import tv.plurx.cifleet.core.control.ControlEvent.Cancel
import tv.plurx.cifleet.core.control.ControlEvent.Confirm
import tv.plurx.cifleet.core.control.ControlEvent.ConnectionLost
import tv.plurx.cifleet.core.control.ControlEvent.Identified
import tv.plurx.cifleet.core.control.ControlEvent.RetryDue
import tv.plurx.cifleet.core.control.ControlEvent.TokenDenied
import tv.plurx.cifleet.core.control.ControlEvent.TokenMissing
import tv.plurx.cifleet.core.control.ControlEvent.TokenReleased
import tv.plurx.cifleet.core.control.ControlMachine
import tv.plurx.cifleet.core.control.ControlOutcome
import tv.plurx.cifleet.core.control.ControlRefusal
import tv.plurx.cifleet.core.control.ControlState
import tv.plurx.cifleet.core.control.ControlState.Accepted
import tv.plurx.cifleet.core.control.ControlState.Authorizing
import tv.plurx.cifleet.core.control.ControlState.Cancelled
import tv.plurx.cifleet.core.control.ControlState.Confirming
import tv.plurx.cifleet.core.control.ControlState.Identifying
import tv.plurx.cifleet.core.control.ControlState.Refused
import tv.plurx.cifleet.core.control.ControlState.Sending
import tv.plurx.cifleet.core.control.ControlState.Unknown
import tv.plurx.cifleet.core.control.ControlState.WaitingToRetry
import tv.plurx.cifleet.core.model.Action
import tv.plurx.cifleet.core.model.ActionDetail
import tv.plurx.cifleet.core.model.FleetJson
import tv.plurx.cifleet.core.model.Snapshot

/**
 * The control state machine as a table: state, event, next state, effects. The iOS suite
 * (`ControlMachineTests.swift`) carries the same rows in the same order; a row changed here is changed
 * there in the same commit.
 */
class ControlMachineTest {
    private class Row(val name: String, val from: ControlState, val event: ControlEvent, val to: ControlState, val effects: List<ControlEffect>)

    private fun row(name: String, from: ControlState, event: ControlEvent, to: ControlState, vararg effects: ControlEffect) =
        Row(name, from, event, to, effects.toList())

    private val accepted = ControlAnswer(200, buildJsonObject {
        put("ok", true); put("result", "queued for host2"); put("action_id", "0ff98a77"); put("transport", "legacy_volatile")
    })
    private val replayed = ControlAnswer(200, buildJsonObject {
        put("ok", true); put("result", "already recorded: queued_volatile; not replayed"); put("action_id", "0ff98a77")
        put("replayed", true); put("state", "queued_volatile")
    })
    private val guardedAgain = ControlAnswer(200, buildJsonObject {
        put("ok", true); put("action_id", "7d41e010"); put("state", "issued"); put("created", false)
    })
    private val refused = ControlAnswer(409, buildJsonObject {
        put("ok", false); put("error", "no reporting agent can drain store-01"); put("action_id", "0a0c06b2")
    })
    private val decided = ControlAnswer(409, buildJsonObject { put("error", "it is already approved") })
    private val record = buildJsonObject { put("id", "3f9c12ab"); put("state", "approved") }
    private val approved = ControlAnswer(200, buildJsonObject { put("ok", true); put("request", record) })
    private val claim = buildJsonObject {
        put("id", "9d0e"); put("kind", "host"); put("state", "active"); putJsonArray("resources") { add("host:host3") }
    }
    private val granted = ControlAnswer(200, buildJsonObject {
        put("granted", true); put("claim", claim); put("host", "host3"); put("left_memory_mib", 7168)
    })
    private val grantedAgain = ControlAnswer(200, buildJsonObject { put("granted", true); put("claim", claim); put("replayed", true) })
    private val filed = buildJsonObject { put("id", "77aa"); put("kind", "intent"); put("state", "pending") }
    private val queued = ControlAnswer(202, buildJsonObject {
        put("granted", false); put("pending", true); put("request", filed); put("reason", "it overlaps active holds")
        putJsonArray("holders") { add("claude/7f3a91c2 (release build)") }
    })
    private val noRoom = ControlAnswer(409, buildJsonObject {
        put("granted", false); put("reason", "no host can carry it"); putJsonArray("holders") {}
        putJsonArray("hosts") {
            addJsonObject { put("host", "host2"); put("reason", "6.8 GiB memory and 8 CPUs left after its promises; short of memory") }
            addJsonObject { put("host", "ws1"); put("reason", "no fresh agent report") }
        }
    })
    private val role = buildJsonObject {
        put("state", "held"); put("epoch", 2)
        putJsonObject("holder") { put("login", "sam"); put("harness", "codex"); put("session", "41b0") }
    }
    private val handed = ControlAnswer(200, buildJsonObject { put("ok", true); put("role", role) })
    private val vacant = ControlAnswer(409, buildJsonObject { put("error", "the controller role is already vacant") })
    private val lost = ControlAnswer(409, buildJsonObject {
        put("ok", false); put("error", "forge request outcome is uncertain; not replayed"); put("action_id", "100db1f6"); put("uncertain", true)
    })
    private val lostAgain = ControlAnswer(200, buildJsonObject {
        put("ok", true); put("result", "already recorded: delivery_unknown; not replayed"); put("action_id", "100db1f6")
        put("replayed", true); put("state", "delivery_unknown")
    })
    private val noRoomWords = "no host can carry it (host2: 6.8 GiB memory and 8 CPUs left after its promises; short of memory; " +
        "ws1: no fresh agent report)"
    private val unsigned = ControlAnswer(401, buildJsonObject { put("error", "the forge rejected that token") })
    private val forbidden = ControlAnswer(403, buildJsonObject { put("error", "controls are not accepted from this address") })
    private val malformed = ControlAnswer(400, buildJsonObject { put("error", "invalid JSON") })
    private val unavailable = ControlAnswer(503, buildJsonObject { put("error", "coordination storage unavailable") })
    private val wordless = ControlAnswer(418, null)
    private val portal = ControlAnswer(200, null)
    private val listed = ControlAnswer(200, buildJsonArray { add("ok") })

    private val table = listOf(
        // The sheet
        row("confirm asks for the token", Confirming, Confirm, Authorizing(), ReadToken),
        row("cancel sends nothing", Confirming, Cancel, Cancelled),
        row("an answer before anything was sent is ignored", Confirming, Answered(accepted), Confirming),
        // The prompt
        row("the token is released: remember, then send", Authorizing(), TokenReleased, Sending(1), Remember, Send(1)),
        row("no token is kept", Authorizing(), TokenMissing, Refused(ControlRefusal.NotSignedIn(null))),
        row("the prompt is not passed", Authorizing(), TokenDenied("The prompt was cancelled."),
            Refused(ControlRefusal.NotAuthenticated("The prompt was cancelled."))),
        row("cancel cannot recall the prompt", Authorizing(), Cancel, Authorizing()),
        // Answers
        row("accepted with an action ID", Sending(1), Answered(accepted),
            Accepted(ControlOutcome(actionID = "0ff98a77", result = "queued for host2")), Forget, ReleaseToken),
        row("a decision returns its record", Sending(1), Answered(approved),
            Accepted(ControlOutcome(record = record)), Forget, ReleaseToken),
        row("a claim granted returns the hold", Sending(1), Answered(granted), Accepted(ControlOutcome(record = claim)), Forget, ReleaseToken),
        row("a change over holds is filed and waits: its record is the request", Sending(1), Answered(queued),
            Accepted(ControlOutcome(result = "it overlaps active holds", record = filed)), Forget, ReleaseToken),
        row("a role write returns the role as it now stands", Sending(1), Answered(handed),
            Accepted(ControlOutcome(record = role)), Forget, ReleaseToken),
        row("admission refused: the reason and each host's", Sending(1), Answered(noRoom),
            Refused(ControlRefusal.Conflict(noRoomWords, null)), Forget, ReleaseToken),
        row("refused and journaled", Sending(1), Answered(refused),
            Refused(ControlRefusal.Conflict("no reporting agent can drain store-01", "0a0c06b2")), Forget, ReleaseToken),
        row("recorded, and the collector cannot say whether it took effect", Sending(1), Answered(lost),
            Refused(ControlRefusal.Uncertain("forge request outcome is uncertain; not replayed", "100db1f6")), Forget, ReleaseToken),
        row("refused with no journal entry", Sending(1), Answered(decided),
            Refused(ControlRefusal.Conflict("it is already approved", null)), Forget, ReleaseToken),
        row("the token is not accepted", Sending(1), Answered(unsigned),
            Refused(ControlRefusal.NotSignedIn("the forge rejected that token")), Forget, ReleaseToken),
        row("a 403 is looked into", Sending(1), Answered(forbidden),
            Identifying("controls are not accepted from this address"), Identify),
        row("any other refusal keeps its status and words", Sending(1), Answered(malformed),
            Refused(ControlRefusal.Rejected(400, "invalid JSON")), Forget, ReleaseToken),
        row("a refusal without words", Sending(1), Answered(wordless),
            Refused(ControlRefusal.Rejected(418, "The collector answered 418.")), Forget, ReleaseToken),
        row("the collector cannot say what it recorded", Sending(1), Answered(unavailable),
            Unknown(1, ControlDoubt.Said("coordination storage unavailable")), ReleaseToken),
        row("a yes without the collector's JSON is not its answer: unknown, kept", Sending(1), Answered(portal),
            Unknown(1, ControlDoubt.NotTheCollector(200)), ReleaseToken),
        row("a yes whose JSON is no object is not its answer either", Sending(1), Answered(listed),
            Unknown(1, ControlDoubt.NotTheCollector(200)), ReleaseToken),
        // Which 403
        row("403: the address is refused", Identifying("m"), Identified(canWrite = true, addressAllowed = false),
            Refused(ControlRefusal.Address("m")), Forget, ReleaseToken),
        row("403: the account is read-only", Identifying("m"), Identified(canWrite = false, addressAllowed = true),
            Refused(ControlRefusal.ReadOnly("m")), Forget, ReleaseToken),
        row("403: both; the address is said first", Identifying("m"), Identified(canWrite = false, addressAllowed = false),
            Refused(ControlRefusal.Address("m")), Forget, ReleaseToken),
        row("403: whoami finds nothing wrong", Identifying("m"), Identified(canWrite = true, addressAllowed = true),
            Refused(ControlRefusal.Rejected(403, "m")), Forget, ReleaseToken),
        row("403: whoami could not be asked", Identifying("m"), Identified(canWrite = null, addressAllowed = null),
            Refused(ControlRefusal.Rejected(403, "m")), Forget, ReleaseToken),
        // A dropped connection
        row("first drop: retry in 1 s", Sending(1), ConnectionLost, WaitingToRetry(1), Retry(1)),
        row("the retry sends the same request", WaitingToRetry(1), RetryDue, Sending(2), Send(2)),
        row("second drop: retry in 3 s", Sending(2), ConnectionLost, WaitingToRetry(2), Retry(3)),
        row("the last retry", WaitingToRetry(2), RetryDue, Sending(3), Send(3)),
        row("third drop: the outcome is unknown and stays kept", Sending(3), ConnectionLost, Unknown(3), ReleaseToken),
        row("stopping the retries does not undo an attempt", WaitingToRetry(1), Cancel, Unknown(1), ReleaseToken),
        row("a retry finds the first attempt recorded", Sending(2), Answered(replayed),
            Accepted(ControlOutcome(actionID = "0ff98a77", result = "already recorded: queued_volatile; not replayed", replayed = true)),
            Forget, ReleaseToken),
        row("a guarded retry finds its action", Sending(2), Answered(guardedAgain),
            Accepted(ControlOutcome(actionID = "7d41e010", replayed = true)), Forget, ReleaseToken),
        row("a retried decision refused: the first may have done it", Sending(2), Answered(decided),
            Refused(ControlRefusal.SettledBefore("it is already approved")), Forget, ReleaseToken),
        row("a retried claim finds its hold", Sending(2), Answered(grantedAgain),
            Accepted(ControlOutcome(replayed = true, record = claim)), Forget, ReleaseToken),
        row("a retried claim refused by admission was never recorded", Sending(3), Answered(noRoom),
            Refused(ControlRefusal.Conflict(noRoomWords, null)), Forget, ReleaseToken),
        row("a retried role write refused: the first may have done it", Sending(2), Answered(vacant),
            Refused(ControlRefusal.SettledBefore("the controller role is already vacant")), Forget, ReleaseToken),
        row("a retry finds the uncertain control recorded; its journal says what is known", Sending(2), Answered(lostAgain),
            Accepted(ControlOutcome(actionID = "100db1f6", result = "already recorded: delivery_unknown; not replayed", replayed = true)),
            Forget, ReleaseToken),
        row("a retried control refused in the journal is that refusal", Sending(2), Answered(refused),
            Refused(ControlRefusal.Conflict("no reporting agent can drain store-01", "0a0c06b2")), Forget, ReleaseToken),
        // Unknown
        row("asking again prompts again, and the attempts made still count", Unknown(3), Confirm, Authorizing(3), ReadToken),
        row("asking again after the collector's 5xx keeps its attempt too", Unknown(1, ControlDoubt.Said("m")), Confirm,
            Authorizing(1), ReadToken),
        row("asked again: the next attempt goes; the request is already kept", Authorizing(3), TokenReleased, Sending(4), Send(4)),
        row("asked again after stopping the retries: the round goes on", Authorizing(1), TokenReleased, Sending(2), Send(2)),
        row("asked again and the prompt is not passed: still unknown, still kept", Authorizing(3), TokenDenied("The prompt was cancelled."),
            Unknown(3, ControlDoubt.NotAskedAgain("The prompt was cancelled."))),
        row("asked again with no token kept any more: still unknown", Authorizing(3), TokenMissing,
            Unknown(3, ControlDoubt.NotAskedAgain(ControlMachine.noToken))),
        row("asked again: a decision refused may be an earlier attempt's doing", Sending(4), Answered(decided),
            Refused(ControlRefusal.SettledBefore("it is already approved")), Forget, ReleaseToken),
        row("asked again: a role write refused likewise", Sending(4), Answered(vacant),
            Refused(ControlRefusal.SettledBefore("the controller role is already vacant")), Forget, ReleaseToken),
        row("asked again and found recorded", Sending(4), Answered(replayed),
            Accepted(ControlOutcome(actionID = "0ff98a77", result = "already recorded: queued_volatile; not replayed", replayed = true)),
            Forget, ReleaseToken),
        row("asked again: a yes that is not the collector's keeps the count", Sending(4), Answered(portal),
            Unknown(4, ControlDoubt.NotTheCollector(200)), ReleaseToken),
        row("asked again and dropped: a new round, retry in 1 s", Sending(4), ConnectionLost, WaitingToRetry(4), Retry(1)),
        row("the new round's second drop: retry in 3 s", Sending(5), ConnectionLost, WaitingToRetry(5), Retry(3)),
        row("the new round ends unknown with every attempt counted", Sending(6), ConnectionLost, Unknown(6), ReleaseToken),
        row("giving up forgets the request", Unknown(3), Cancel, Cancelled, Forget),
        // Ends
        row("accepted is final", Accepted(ControlOutcome(actionID = "0ff98a77")), Confirm, Accepted(ControlOutcome(actionID = "0ff98a77"))),
        row("refused is final", Refused(ControlRefusal.ReadOnly("m")), Confirm, Refused(ControlRefusal.ReadOnly("m"))),
        row("cancelled is final", Cancelled, Confirm, Cancelled),
        row("a late answer after the retries stopped is ignored", Unknown(1), Answered(accepted), Unknown(1)),
    )

    @Test
    fun everyRowOfTheTable() {
        assertEquals(60, table.size, "the table has the iOS suite's rows")
        for (row in table) {
            val step = ControlMachine.reduce(row.from, row.event)
            assertEquals(row.to, step.state, row.name)
            assertEquals(row.effects, step.effects, row.name)
        }
    }

    @Test
    fun theRetryScheduleCoversEveryAttempt() {
        assertEquals(ControlMachine.maxAttempts - 1, ControlMachine.retryDelays.size)
        assertEquals(listOf(3, 3, 3, 6, 6, 6, 9), (1..7).map(ControlMachine::lastAttempt), "attempts are counted across rounds")
    }
}

/** The journal's states as the phases the screens word. */
class ActionPhaseTest {
    private fun action(name: String, state: String, protection: String = "potentially_active", level: String? = null) = Action(
        actionID = "a", actor = "sam", origin = "operator", action = name, transport = "legacy_volatile", state = state,
        version = 1, protection = protection, createdAt = 0, updatedAt = 0,
        verification = level?.let { JsonObject(mapOf("level" to JsonPrimitive(it))) },
    )

    private fun runner(paused: Boolean, draining: Boolean): Snapshot.Runner = FleetJson.decodeFromString(
        Snapshot.Runner.serializer(),
        """{"id":61,"name":"runner 61","online":true,"paused":$paused,"draining":$draining}""",
    )

    @Test
    fun theJournalStatesInOrder() {
        assertEquals(ActionPhase.requested, ActionPhase(action("drain", "requested")))
        assertEquals(ActionPhase.requested, ActionPhase(action("drain", "queued_volatile")))
        assertEquals(ActionPhase.offered, ActionPhase(action("drain", "offered_unacknowledged")))
        assertEquals(ActionPhase.reported, ActionPhase(action("drain", "agent_reported")), "a receipt is not the outcome")
        assertEquals(ActionPhase.refused, ActionPhase(action("drain", "refused", protection = "history_only")))
        assertEquals(ActionPhase.expired, ActionPhase(action("drain", "expired_undelivered", protection = "history_only")))
        assertEquals(ActionPhase.uncertain, ActionPhase(action("cancel_run", "delivery_unknown")))
        assertEquals(ActionPhase.confirmed, ActionPhase(action("cancel_run", "forge_request_returned", protection = "history_only")))
    }

    @Test
    fun aDrainIsConfirmedOnlyByItsOwner() {
        val reported = action("drain", "agent_reported")
        assertEquals(ActionPhase.reported, ActionPhase(reported, runner(paused = true, draining = true)))
        assertEquals(ActionPhase.confirmed, ActionPhase(reported, runner(paused = true, draining = false)))
        assertEquals(ActionPhase.reported, ActionPhase(reported, null), "an unread snapshot confirms nothing")
        val resumed = action("resume", "agent_reported")
        assertEquals(ActionPhase.reported, ActionPhase(resumed, runner(paused = true, draining = false)))
        assertEquals(ActionPhase.confirmed, ActionPhase(resumed, runner(paused = false, draining = false)))
    }

    @Test
    fun aStartIsConfirmedByEvidenceNotByItsReceipt() {
        val recovery = Fixtures.decode<ActionDetail>("recovery-action").action
        assertEquals("owner_reported", recovery.state)
        assertEquals(ActionPhase.reported, ActionPhase(recovery))
        assertEquals(
            ActionPhase.confirmed,
            ActionPhase(action("start_vm", "owner_reported", protection = "history_only", level = "service_restored")),
        )
        assertTrue(ActionPhase.reported.isOpen)
        assertFalse(ActionPhase.confirmed.isOpen)
    }
}
