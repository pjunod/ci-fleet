package tv.plurx.cifleet.core

import java.io.IOException
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertFalse
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.assertTrue
import kotlin.test.fail
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.test.runTest
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import org.junit.Test
import tv.plurx.cifleet.core.control.ControlClient
import tv.plurx.cifleet.core.control.ControlEvent
import tv.plurx.cifleet.core.control.ControlRefusal
import tv.plurx.cifleet.core.control.ControlRequest
import tv.plurx.cifleet.core.control.ControlRunner
import tv.plurx.cifleet.core.control.ControlState
import tv.plurx.cifleet.core.control.DeviceSession
import tv.plurx.cifleet.core.control.InputRefusal
import tv.plurx.cifleet.core.control.claim
import tv.plurx.cifleet.core.control.cordon
import tv.plurx.cifleet.core.control.handover
import tv.plurx.cifleet.core.control.isCordon
import tv.plurx.cifleet.core.control.revokeRole
import tv.plurx.cifleet.core.control.withdraw
import tv.plurx.cifleet.core.model.Claim
import tv.plurx.cifleet.core.model.FleetJson
import tv.plurx.cifleet.core.model.FleetRequest
import tv.plurx.cifleet.core.model.Holder
import tv.plurx.cifleet.core.model.get
import tv.plurx.cifleet.core.model.long
import tv.plurx.cifleet.core.model.string
import tv.plurx.cifleet.core.net.CollectorEndpoint

/**
 * The coordination writes a person makes beside the decisions (cordon, host claim, controller role),
 * each as the collector was recorded accepting it, and through the machine to what it answered.
 */
class CoordinationRequestTest {
    private val device = DeviceSession("ios-0a1b2c3d")

    private data class Made(val runner: ControlRunner, val transport: Recorded)

    private suspend fun run(scope: CoroutineScope, request: ControlRequest, answers: List<Answer>): Made {
        val transport = Recorded(answers)
        val client = ControlClient(CollectorEndpoint.parse("http://127.0.0.1:8791"), transport)
        val runner = ControlRunner(request, client, FakeVault(), MemoryPending(), scope, sleep = { })
        runner.send(ControlEvent.Confirm)
        runner.settle()
        return Made(runner, transport)
    }

    /** The request as sent, with the recorded request's ID in place of the one made here. */
    private fun sent(request: ControlRequest, like: Exchange): JsonElement {
        val payload = request.payload.toMutableMap()
        like.request["request_id"]?.let { payload["request_id"] = it }
        return JsonObject(payload)
    }

    private fun refusal(block: () -> Unit): String? =
        try {
            block()
            null
        } catch (error: InputRefusal) {
            error.message
        }

    private inline fun <reified T> roundTrip(record: JsonElement?): T =
        FleetJson.decodeFromString<T>(assertNotNull(record).toString())

    @Test
    fun aCordonIsADisruptiveIntentOnTheHostAndIsAdmittedOrWaits() = runTest {
        val exchanges = Exchange.all()
        val free = ControlRequest.cordon("host3", ttl = 14400, reason = "disk swap", device = device)
        assertEquals("/api/intents", free.path)
        assertEquals(exchanges["cordon-admitted"]!!.request, sent(free, exchanges["cordon-admitted"]!!))
        assertNotNull(free.payload["request_id"], "an intent is idempotent on its request ID")
        val (admitted, _) = run(backgroundScope, free, listOf(exchanges["cordon-admitted"]!!.answer))
        val held = (admitted.state.value as? ControlState.Accepted ?: fail("${admitted.state.value}")).outcome
        assertEquals(JsonPrimitive("active"), held.record["state"])
        val claim = roundTrip<Claim>(held.record)
        assertTrue(claim.isCordon("host3"))
        assertFalse(claim.isCordon("host2"))

        val behind = ControlRequest.cordon("host2", ttl = 14400, reason = "kernel update", device = device)
        assertEquals(exchanges["cordon-queued"]!!.request, sent(behind, exchanges["cordon-queued"]!!))
        val (queued, _) = run(backgroundScope, behind, listOf(exchanges["cordon-queued"]!!.answer))
        val filed = (queued.state.value as? ControlState.Accepted ?: fail("${queued.state.value}")).outcome
        assertEquals(JsonPrimitive("pending"), filed.record["state"], "202: filed in the inbox, not admitted")
        assertEquals("it overlaps active holds", filed.result)
        val request = roundTrip<FleetRequest>(filed.record)
        assertTrue(request.isCordon("host2"))

        val withdraw = ControlRequest.withdraw(request = request.id, device = device, title = "Withdraw the cordon of host2")
        assertEquals(exchanges["cordon-withdrawn"]!!.path, withdraw.path)
        assertEquals(exchanges["cordon-withdrawn"]!!.request, withdraw.payload)
        val (withdrawn, _) = run(backgroundScope, withdraw, listOf(exchanges["cordon-withdrawn"]!!.answer))
        val gone = (withdrawn.state.value as? ControlState.Accepted ?: fail("${withdrawn.state.value}")).outcome
        assertEquals(JsonPrimitive("withdrawn"), gone.record["state"])
    }

    @Test
    fun aCordonNeedsAReasonAndATermTheLedgerTakes() {
        assertFailsWith<InputRefusal> { ControlRequest.cordon("host2", ttl = 14400, reason = "", device = device) }
        assertFailsWith<InputRefusal> { ControlRequest.cordon("host2", ttl = 30, reason = "x", device = device) }
        assertFailsWith<InputRefusal> { ControlRequest.cordon("nuc 2", ttl = 3600, reason = "x", device = device) }
        val long = ControlRequest.cordon("host2", ttl = 3600, reason = "a".repeat(400), device = device)
        assertEquals(200, long.body["summary"].string?.length, "the summary is cut to what the ledger takes")
    }

    @Test
    fun aHostClaimIsGrantedReplayedAndRefusedWithTheReason() = runTest {
        val exchanges = Exchange.all()
        val claim = ControlRequest.claim(
            "host1", memoryGiB = "4", cpus = "2", ttl = 3600, purpose = "bisect a flaky test", device = device,
        )
        assertEquals("/api/claims", claim.path)
        assertEquals(exchanges["claim-granted"]!!.request, sent(claim, exchanges["claim-granted"]!!))
        // The first answer is lost; the retry carries the same ID and finds the hold already made.
        val (runner, transport) = run(
            backgroundScope, claim, listOf(lost(IOException("The network connection was lost.")), exchanges["claim-repeated"]!!.answer),
        )
        val outcome = (runner.state.value as? ControlState.Accepted ?: fail("${runner.state.value}")).outcome
        assertTrue(outcome.replayed)
        assertEquals(JsonArray(listOf(JsonPrimitive("host:host1"))), outcome.record["resources"])
        assertEquals(
            listOf<JsonElement?>(JsonPrimitive(claim.id), JsonPrimitive(claim.id)),
            transport.asked.map { FleetJson.parseToJsonElement((it.body ?: ByteArray(0)).decodeToString())["request_id"] },
        )

        val (refused, _) = run(backgroundScope, claim, listOf(exchanges["claim-refused"]!!.answer))
        assertEquals(
            ControlState.Refused(ControlRefusal.Conflict("a disruptive change intent holds it", null)),
            refused.state.value,
        )
        val anywhere = ControlRequest.claim(
            null, memoryGiB = "512", cpus = "2", ttl = 3600, purpose = "a full link", device = device,
        )
        assertEquals(exchanges["claim-refused-anywhere"]!!.request, sent(anywhere, exchanges["claim-refused-anywhere"]!!))
        val (nowhere, _) = run(
            backgroundScope, anywhere, listOf(lost(IOException("timed out")), exchanges["claim-refused-anywhere"]!!.answer),
        )
        val state = nowhere.state.value
        val said = ((state as? ControlState.Refused)?.refusal as? ControlRefusal.Conflict)?.takeIf { it.actionID == null }?.message
            ?: fail("$state")
        assertTrue(said.startsWith("no host can carry it (host1: "), said)
    }

    @Test
    fun aClaimsFiguresAreCheckedBeforeThePrompt() {
        fun refusal(memory: String, cpus: String, purpose: String = "p"): String? = refusal {
            ControlRequest.claim(null, memoryGiB = memory, cpus = cpus, ttl = 3600, purpose = purpose, device = device)
        }
        assertNull(refusal("0.5", "0"))
        assertEquals(
            1536L,
            ControlRequest.claim(null, memoryGiB = "1,5", cpus = "1", ttl = 3600, purpose = "p", device = device)
                .body["need"]["memory_mib"].long,
            "a decimal comma is a decimal point",
        )
        assertNotNull(refusal("", "2"))
        assertNotNull(refusal("0", "2"))
        assertNotNull(refusal("2000", "2"))
        for (odd in listOf("8f", "8d", "0x1p3", "Infinity", "NaN", "1e3", "-1", "1.2.3")) assertNotNull(refusal(odd, "2"), odd)
        assertNotNull(refusal("8", "many"))
        assertNotNull(refusal("8", "2", ""))
    }

    @Test
    fun aCancelledRunAndOneTheForgeNeverAnswered() = runTest {
        val exchanges = Exchange.all()
        val cancel = ControlRequest.control(
            "cancel_run", target = "8855", reason = "superseded", repo = "acme/api", title = "Cancel run 8855",
        )
        assertEquals(exchanges["cancel-run-accepted"]!!.request, sent(cancel, exchanges["cancel-run-accepted"]!!))
        val (done, _) = run(backgroundScope, cancel, listOf(exchanges["cancel-run-accepted"]!!.answer))
        assertEquals(
            ControlState.Accepted(
                tv.plurx.cifleet.core.control.ControlOutcome(actionID = "139c93207f7dcaefeda54f6e28b0f89f", result = "cancelled"),
            ),
            done.state.value,
        )

        // The forge never answered the collector: recorded, not known to have happened, never said to be refused.
        val (lostRun, _) = run(backgroundScope, cancel, listOf(exchanges["cancel-run-uncertain"]!!.answer))
        assertEquals(
            ControlState.Refused(
                ControlRefusal.Uncertain("forge request outcome is uncertain; not replayed", "100db1f687e9d220cfd5f872fb95c97f"),
            ),
            lostRun.state.value,
        )
        val (again, _) = run(
            backgroundScope, cancel,
            listOf(lost(IOException("timed out")), exchanges["cancel-run-uncertain-repeated"]!!.answer),
        )
        val outcome = (again.state.value as? ControlState.Accepted ?: fail("${again.state.value}")).outcome
        assertTrue(outcome.replayed, "the collector does not send it to the forge a second time")
    }

    @Test
    fun theRoleIsHandedOverAndRevokedAsAPerson() = runTest {
        val exchanges = Exchange.all()
        val holder = Holder(login = "sam", harness = "claude", session = "7f3a91c2-claude-session", effort = null)
        val handover = ControlRequest.handover(
            "41b0e7d2-codex-thread", harness = "codex", login = "", current = holder, signedIn = "sam",
            reason = "claude is winding down", device = device,
        )
        assertEquals("/api/controller/handover", handover.path)
        assertEquals(exchanges["role-handed-over"]!!.request, handover.payload)
        assertNull(handover.payload["request_id"], "the role routes take no request ID; the role's state refuses a second one")
        val (handed, _) = run(backgroundScope, handover, listOf(exchanges["role-handed-over"]!!.answer))
        val outcome = (handed.state.value as? ControlState.Accepted ?: fail("${handed.state.value}")).outcome
        assertEquals(JsonPrimitive("41b0e7d2-codex-thread"), outcome.record["holder"]["session"])
        assertEquals(2L, outcome.record["epoch"].long)
        val (twice, _) = run(
            backgroundScope, handover,
            listOf(lost(IOException("The network connection was lost.")), exchanges["role-handover-repeated"]!!.answer),
        )
        assertEquals(
            ControlState.Refused(ControlRefusal.SettledBefore("that session already holds the role")),
            twice.state.value,
        )

        val revoke = ControlRequest.revokeRole(reason = "nobody is at that session", device = device)
        assertEquals(exchanges["role-revoked"]!!.request, revoke.payload)
        val (revoked, _) = run(backgroundScope, revoke, listOf(exchanges["role-revoked"]!!.answer))
        val vacant = (revoked.state.value as? ControlState.Accepted ?: fail("${revoked.state.value}")).outcome
        assertEquals(JsonPrimitive("vacant"), vacant.record["state"])
        val (late, _) = run(backgroundScope, revoke, listOf(exchanges["role-already-vacant"]!!.answer))
        assertEquals(
            ControlState.Refused(ControlRefusal.Conflict("the controller role is already vacant", null)),
            late.state.value,
        )
    }

    @Test
    fun aHandoverNamesAnotherSession() {
        val holder = Holder(login = "sam", harness = "claude", session = "7f3a91c2-claude-session", effort = null)
        fun refusal(session: String, harness: String = "claude", login: String = ""): String? = refusal {
            ControlRequest.handover(
                session, harness = harness, login = login, current = holder, signedIn = "sam", reason = "", device = device,
            )
        }
        assertEquals("That session already holds the role.", refusal("7f3a91c2-claude-session"))
        assertNull(refusal("7f3a91c2-claude-session", "claude", "someone-else"), "the same session name under another login")
        assertNotNull(refusal(""))
        assertNotNull(refusal("has space"))
        assertNotNull(refusal("ok", "gpt"))
        assertNotNull(refusal("ok", "codex", "not a login"))
        val plain = ControlRequest.handover(
            "s1", harness = "codex", login = "", current = holder, signedIn = "sam", reason = "", device = device,
        )
        assertNull(plain.body["reason"], "an empty reason is not sent: the ledger takes one or none")
    }
}
