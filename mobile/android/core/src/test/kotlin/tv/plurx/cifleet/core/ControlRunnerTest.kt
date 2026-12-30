package tv.plurx.cifleet.core

import java.io.IOException
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.assertTrue
import kotlin.test.fail
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.test.runTest
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import org.junit.Test
import tv.plurx.cifleet.core.control.ControlClient
import tv.plurx.cifleet.core.control.ControlDoubt
import tv.plurx.cifleet.core.control.ControlOutcome
import tv.plurx.cifleet.core.control.ControlRefusal
import tv.plurx.cifleet.core.control.ControlRequest
import tv.plurx.cifleet.core.control.ControlRunner
import tv.plurx.cifleet.core.control.ControlState
import tv.plurx.cifleet.core.control.ControlEvent
import tv.plurx.cifleet.core.control.DeviceSession
import tv.plurx.cifleet.core.control.Operator
import tv.plurx.cifleet.core.control.PendingControl
import tv.plurx.cifleet.core.control.PendingControlStore
import tv.plurx.cifleet.core.control.TokenVault
import tv.plurx.cifleet.core.control.VaultError
import tv.plurx.cifleet.core.model.FleetJson
import tv.plurx.cifleet.core.model.RecoveryPlan
import tv.plurx.cifleet.core.model.array
import tv.plurx.cifleet.core.model.get
import tv.plurx.cifleet.core.model.long
import tv.plurx.cifleet.core.model.string
import tv.plurx.cifleet.core.net.CollectorEndpoint
import tv.plurx.cifleet.core.net.CollectorError

/** A vault that holds a token in memory and answers its prompt as the test says. */
class FakeVault(private var token: String? = "fixture", private val denial: String? = null) : TokenVault {
    private val prompts = mutableListOf<String>()

    override suspend fun store(token: String, reason: String) {
        this.token = token
    }

    override suspend fun holdsToken(): Boolean = token != null

    override suspend fun remove() {
        token = null
    }

    override suspend fun read(reason: String): String {
        prompts.add(reason)
        denial?.let { throw VaultError.Denied(it) }
        return token ?: throw VaultError.Empty
    }

    val asked: List<String> get() = prompts.toList()
}

class MemoryPending : PendingControlStore {
    private var kept: List<PendingControl> = emptyList()

    override suspend fun all(): List<PendingControl> = kept
    override suspend fun put(control: PendingControl) {
        kept = kept.filter { it.id != control.id } + control
    }

    override suspend fun remove(id: String) {
        kept = kept.filter { it.id != id }
    }
}

/** The collector's recorded answers to the writes the apps make (mobile/contract/fixtures/exchanges.json). */
class Exchange(val name: String, val path: String, val token: String, val request: JsonElement?, val status: Int, val body: JsonElement) {
    val answer: Answer
        get() = answer(status, mapOf("Content-Type" to "application/json"), body.toString().encodeToByteArray())

    companion object {
        fun all(): Map<String, Exchange> =
            FleetJson.parseToJsonElement(Fixtures.text("exchanges")).array!!.associate { entry ->
                val name = entry["name"].string!!
                name to Exchange(
                    name, entry["path"].string!!, entry["token"].string!!, entry["request"],
                    entry["status"].long!!.toInt(), entry["body"]!!,
                )
            }
    }
}

class ControlRunnerTest {
    private val drain = ControlRequest.control(
        "drain", target = "runner 61", reason = "ahead of host2 kernel update", title = "Drain runner 61",
    )

    private data class Made(val runner: ControlRunner, val transport: Recorded, val pending: MemoryPending)

    private fun runner(
        scope: CoroutineScope,
        request: ControlRequest,
        answers: List<Answer>,
        vault: FakeVault = FakeVault(),
        pending: MemoryPending = MemoryPending(),
        resuming: PendingControl? = null,
    ): Made {
        val transport = Recorded(answers)
        val client = ControlClient(CollectorEndpoint.parse("http://127.0.0.1:8791"), transport)
        return Made(
            ControlRunner(request, client, vault, pending, scope, resuming = resuming, sleep = { }),
            transport, pending,
        )
    }

    private fun body(request: tv.plurx.cifleet.core.net.HttpRequest): JsonElement =
        FleetJson.parseToJsonElement((request.body ?: ByteArray(0)).decodeToString())

    @Test
    fun aDrainIsPromptedSentOnceAndAccepted() = runTest {
        val exchanges = Exchange.all()
        val vault = FakeVault()
        val (runner, transport, pending) = runner(backgroundScope, drain, listOf(exchanges["drain-accepted"]!!.answer), vault = vault)
        assertEquals(ControlState.Confirming, runner.state.value)
        assertTrue(transport.asked.isEmpty(), "nothing is sent before the person confirms")
        runner.send(ControlEvent.Confirm)
        runner.settle()
        assertEquals(
            ControlState.Accepted(ControlOutcome(actionID = "0ff98a772f76e2fa7861240d6e3be66f", result = "queued for host2")),
            runner.state.value,
        )
        assertEquals(listOf("Drain runner 61"), vault.asked, "one prompt, saying what it is for")
        val sent = assertNotNull(transport.asked.firstOrNull())
        assertEquals(1, transport.asked.size)
        assertEquals("/api/control", sent.path())
        assertEquals("token fixture", sent.headers["Authorization"])
        assertEquals(
            buildJsonObject {
                put("action", "drain")
                put("target", "runner 61")
                put("reason", "ahead of host2 kernel update")
                put("request_id", drain.id)
            },
            body(sent),
        )
        assertTrue(pending.all().isEmpty(), "a definite answer leaves nothing kept")
    }

    @Test
    fun aRefusalIsShownWithItsJournalEntry() = runTest {
        val exchanges = Exchange.all()
        val request = ControlRequest.control("drain", target = "store-01", reason = "", title = "Drain store-01")
        val (runner, _, _) = runner(backgroundScope, request, listOf(exchanges["drain-refused"]!!.answer))
        runner.send(ControlEvent.Confirm)
        runner.settle()
        assertEquals(
            ControlState.Refused(
                ControlRefusal.Conflict("no reporting agent can drain store-01", actionID = "0a0c06b2af33d15ec69dc791de96e2b5"),
            ),
            runner.state.value,
        )
    }

    @Test
    fun aReadOnlyTokenAndARefusedAddressAreToldApart() = runTest {
        val exchanges = Exchange.all()
        val (readOnly, asked, _) = runner(
            backgroundScope, drain, listOf(exchanges["control-read-only"]!!.answer, exchanges["whoami-read-only"]!!.answer),
        )
        readOnly.send(ControlEvent.Confirm)
        readOnly.settle()
        assertEquals(
            ControlState.Refused(
                ControlRefusal.ReadOnly(
                    "sam cannot operate the acme fleet: it needs to own or administer acme or push to acme/api",
                ),
            ),
            readOnly.state.value,
        )
        assertEquals(listOf("/api/control", "/api/whoami"), asked.asked.map { it.path() })

        val (address, _, _) = runner(
            backgroundScope, drain,
            listOf(exchanges["control-address-refused"]!!.answer, exchanges["whoami-address-refused"]!!.answer),
        )
        address.send(ControlEvent.Confirm)
        address.settle()
        assertEquals(
            ControlState.Refused(ControlRefusal.Address("controls are not accepted from this address")),
            address.state.value,
        )
    }

    @Test
    fun noTokenAndARejectedTokenAreNotSignedIn() = runTest {
        val exchanges = Exchange.all()
        val (empty, transport, _) = runner(backgroundScope, drain, emptyList(), vault = FakeVault(token = null))
        empty.send(ControlEvent.Confirm)
        empty.settle()
        assertEquals(ControlState.Refused(ControlRefusal.NotSignedIn(null)), empty.state.value)
        assertTrue(transport.asked.isEmpty())

        val (rejected, _, _) = runner(backgroundScope, drain, listOf(exchanges["control-no-token"]!!.answer))
        rejected.send(ControlEvent.Confirm)
        rejected.settle()
        assertEquals(
            ControlState.Refused(ControlRefusal.NotSignedIn("sign in with your Forgejo token")),
            rejected.state.value,
        )
    }

    @Test
    fun aFailedPromptSendsNothing() = runTest {
        val (runner, transport, pending) = runner(backgroundScope, drain, emptyList(), vault = FakeVault(denial = "The prompt was cancelled."))
        runner.send(ControlEvent.Confirm)
        runner.settle()
        assertEquals(ControlState.Refused(ControlRefusal.NotAuthenticated("The prompt was cancelled.")), runner.state.value)
        assertTrue(transport.asked.isEmpty())
        assertTrue(pending.all().isEmpty())
    }

    @Test
    fun aDroppedConnectionRetriesWithTheSameRequestID() = runTest {
        val exchanges = Exchange.all()
        val vault = FakeVault()
        val (runner, transport, pending) = runner(
            backgroundScope, drain,
            listOf(lost(IOException("The network connection was lost.")), exchanges["drain-repeated"]!!.answer), vault = vault,
        )
        runner.send(ControlEvent.Confirm)
        runner.settle()
        assertEquals(
            listOf(
                ControlState.Confirming, ControlState.Authorizing(), ControlState.Sending(attempt = 1),
                ControlState.WaitingToRetry(attempt = 1), ControlState.Sending(attempt = 2), runner.state.value,
            ),
            runner.history,
        )
        val accepted = runner.state.value as? ControlState.Accepted ?: fail("${runner.state.value}")
        val outcome = accepted.outcome
        assertEquals("0ff98a772f76e2fa7861240d6e3be66f", outcome.actionID)
        assertTrue(outcome.replayed, "the first attempt had arrived; the collector did not carry it out twice")
        assertEquals(
            listOf<JsonElement?>(JsonPrimitive(drain.id), JsonPrimitive(drain.id)),
            transport.asked.map { body(it)["request_id"] },
        )
        assertEquals(1, vault.asked.size, "one prompt covers the retries of one control")
        assertTrue(pending.all().isEmpty())
    }

    @Test
    fun threeDropsLeaveTheOutcomeUnknownAndKept() = runTest {
        val lost = lost(IOException("timed out"))
        val exchanges = Exchange.all()
        val (runner, transport, pending) = runner(backgroundScope, drain, listOf(lost, lost, lost))
        runner.send(ControlEvent.Confirm)
        runner.settle()
        assertEquals(ControlState.Unknown(attempts = 3), runner.state.value)
        assertEquals(3, transport.asked.size)
        assertEquals(listOf(drain), pending.all().map { it.request })
        assertEquals(3, pending.all().firstOrNull()?.attempts)

        // The app is opened again later: the kept control is asked about with its own request ID.
        val kept = assertNotNull(pending.all().firstOrNull())
        val vault = FakeVault()
        val (again, later, _) = runner(
            backgroundScope, kept.request, listOf(exchanges["drain-repeated"]!!.answer), vault = vault,
            pending = pending, resuming = kept,
        )
        assertEquals(ControlState.Unknown(attempts = 3), again.state.value)
        again.send(ControlEvent.Confirm)
        again.settle()
        val accepted = again.state.value as? ControlState.Accepted ?: fail("${again.state.value}")
        assertTrue(accepted.outcome.replayed)
        assertEquals(JsonPrimitive(drain.id), body(assertNotNull(later.asked.firstOrNull()))["request_id"])
        assertEquals(1, vault.asked.size, "asking again is a read of the token, so it prompts")
        assertTrue(pending.all().isEmpty())
    }

    @Test
    fun askingAgainKeepsTheAttemptsThatWentBefore() = runTest {
        val exchanges = Exchange.all()
        // A decision's route takes no request ID: only the count of attempts says a refusal may be an earlier one's doing.
        val deny = ControlRequest.decision(
            "deny", request = "3f9c12abea602675de5e3a9f64cec5fe", reason = "too late",
            device = DeviceSession(session = "android-0a1b2c3d"), title = "Deny the change",
        )
        val lost = lost(IOException("timed out"))
        val (runner, _, pending) = runner(backgroundScope, deny, listOf(lost, lost, lost))
        runner.send(ControlEvent.Confirm)
        runner.settle()
        assertEquals(ControlState.Unknown(attempts = 3), runner.state.value)
        val kept = assertNotNull(pending.all().firstOrNull())

        // Asked again and the prompt cancelled: nothing goes, and it is as unknown and as kept as it was.
        val (cancelled, unsent, _) = runner(
            backgroundScope, kept.request, emptyList(), vault = FakeVault(denial = "The prompt was cancelled."),
            pending = pending, resuming = kept,
        )
        cancelled.send(ControlEvent.Confirm)
        cancelled.settle()
        assertEquals(ControlState.Unknown(3, ControlDoubt.NotAskedAgain("The prompt was cancelled.")), cancelled.state.value)
        assertTrue(unsent.asked.isEmpty(), "the token was not read, so nothing was sent")
        assertEquals(listOf(kept), pending.all(), "it is not forgotten")

        // Asked again and sent: attempt 4, whose refusal may be what attempts 1 to 3 did.
        val (again, sent, _) = runner(
            backgroundScope, kept.request, listOf(exchanges["request-already-decided"]!!.answer), pending = pending, resuming = kept,
        )
        again.send(ControlEvent.Confirm)
        again.settle()
        assertEquals(
            listOf(
                ControlState.Unknown(3), ControlState.Authorizing(sent = 3), ControlState.Sending(attempt = 4),
                ControlState.Refused(ControlRefusal.SettledBefore("it is already approved")),
            ),
            again.history,
        )
        assertEquals(1, sent.asked.size)
        assertTrue(pending.all().isEmpty())
    }

    @Test
    fun aYesThatIsNotTheCollectorsLeavesTheOutcomeUnknown() = runTest {
        // A captive portal answers every request with its own page and 200.
        val portal = answer(200, mapOf("Content-Type" to "text/html"), "<html>Sign in to this network</html>".encodeToByteArray())
        val (runner, transport, pending) = runner(backgroundScope, drain, listOf(portal))
        runner.send(ControlEvent.Confirm)
        runner.settle()
        assertEquals(ControlState.Unknown(1, ControlDoubt.NotTheCollector(200)), runner.state.value)
        assertEquals(listOf(drain), pending.all().map { it.request }, "it stays kept")

        // Asked again in the same sheet, with no answer: the round goes on from attempt 2 and the count is kept.
        runner.send(ControlEvent.Confirm)
        runner.settle()
        assertEquals(ControlState.Unknown(attempts = 3), runner.state.value)
        assertEquals(3, transport.asked.size)
        assertEquals(3, pending.all().firstOrNull()?.attempts)
    }

    @Test
    fun decisionsAsAPersonAndARetryAfterALostAnswer() = runTest {
        val exchanges = Exchange.all()
        val device = DeviceSession(session = "ios-0a1b2c3d")
        val approve = ControlRequest.decision(
            "approve", request = "3f9c12abea602675de5e3a9f64cec5fe", reason = "the release build can move",
            device = device, title = "Approve the change",
        )
        assertEquals(exchanges["request-approved"]!!.request, approve.payload, "what the collector was recorded accepting")
        val (runner, transport, _) = runner(backgroundScope, approve, listOf(exchanges["request-approved"]!!.answer))
        runner.send(ControlEvent.Confirm)
        runner.settle()
        val accepted = runner.state.value as? ControlState.Accepted ?: fail("${runner.state.value}")
        val outcome = accepted.outcome
        assertEquals(JsonPrimitive("approved"), outcome.record?.get("state"))
        assertNull(outcome.actionID)
        assertEquals(exchanges["request-approved"]!!.path, transport.asked.firstOrNull()?.path())

        val deny = ControlRequest.decision(
            "deny", request = "3f9c12abea602675de5e3a9f64cec5fe", reason = "too late", device = device, title = "Deny the change",
        )
        val (late, _, _) = runner(
            backgroundScope, deny,
            listOf(lost(IOException("The network connection was lost.")), exchanges["request-already-decided"]!!.answer),
        )
        late.send(ControlEvent.Confirm)
        late.settle()
        assertEquals(ControlState.Refused(ControlRefusal.SettledBefore("it is already approved")), late.state.value)

        val release = ControlRequest.release(
            "81d2e08137f33a087ec91f95e9058713", heldBy = "7f3a91c2-claude-session", reason = "the build finished",
            device = device, title = "Release claim c-81d2",
        )
        assertEquals(exchanges["claim-released"]!!.request, release.payload)
        assertEquals(exchanges["claim-released"]!!.path, release.path)
    }

    @Test
    fun aGuardedStartQuotesThePlanThatWasRead() {
        val plan = Fixtures.decode<RecoveryPlan>("recovery-plan")
        val start = assertNotNull(
            ControlRequest.recovery(
                resourceID = "c4a7f1e08b2d4936a5d0e7f31b9c6a28", plan = plan, reason = "restore the store pool",
                title = "Start api-store-01",
            ),
        )
        assertEquals("/api/recovery/start", start.path)
        assertEquals(
            setOf("resource_id", "plan_hash", "precondition", "valid_until", "authorization_seconds", "request_id", "reason"),
            start.payload.keys,
        )
        assertEquals(JsonPrimitive(assertNotNull(plan.planHash)), start.payload["plan_hash"])
        assertNull(
            ControlRequest.recovery(resourceID = "x", plan = RecoveryPlan(), reason = "", title = ""),
            "no plan was read, so there is nothing to start",
        )
    }

    @Test
    fun aTokenGoesOnlyWhereTheCollectorTakesOne() = runTest {
        val transport = Recorded(emptyList())
        val https = ControlClient(CollectorEndpoint.parse("https://fleet.example.ts.net:8443"), transport)
        try {
            https.post("/api/whoami", JsonObject(emptyMap()), "t")
        } catch (_: CollectorError) {
        }
        assertTrue(transport.asked.firstOrNull()?.url?.startsWith("https://") == true)
        // The collector's LAN is where its operator transport takes a token over plain HTTP.
        val lan = ControlClient(CollectorEndpoint.parse("http://127.0.0.1:8790"), transport)
        try {
            lan.post("/api/whoami", JsonObject(emptyMap()), "t")
        } catch (_: CollectorError) {
        }
        assertEquals(2, transport.asked.size)
        // It takes none over plain HTTP on a tailnet, so none leaves: nothing is asked.
        val tailnet = ControlClient(CollectorEndpoint.parse("http://100.101.102.103:8790"), transport)
        assertFailsWith<CollectorError> { tailnet.post("/api/whoami", JsonObject(emptyMap()), "t") }
        assertEquals(2, transport.asked.size, "the token never reached the transport")
        assertFailsWith<CollectorEndpoint.InvalidEndpoint>("plain HTTP off the operator's networks is never an endpoint") {
            CollectorEndpoint.parse("http://203.0.113.7:8790")
        }
    }

    @Test
    fun signInAndSignOut() = runTest {
        val exchanges = Exchange.all()
        val transport = Recorded(
            listOf(
                exchanges["whoami"]!!.answer, exchanges["signout"]!!.answer,
                answer(401, emptyMap(), """{"error":"the forge rejected that token"}""".encodeToByteArray()),
            ),
        )
        val client = ControlClient(CollectorEndpoint.parse("http://127.0.0.1:8791"), transport)
        val who = client.whoami("fixture")
        assertEquals(Operator("sam", canWrite = true, org = "acme", address = "127.0.0.1", addressAllowed = true), who)
        client.signOut("fixture")
        assertEquals(listOf("/api/whoami", "/api/signout"), transport.asked.map { it.path() })
        try {
            client.whoami("revoked")
            fail("a rejected token is not an operator")
        } catch (error: CollectorError) {
            assertEquals(CollectorError.Status(401), error)
        }
    }
}
