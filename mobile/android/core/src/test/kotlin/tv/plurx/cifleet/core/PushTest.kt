package tv.plurx.cifleet.core

import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertFalse
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.assertTrue
import kotlin.test.fail
import kotlinx.coroutines.test.runTest
import kotlinx.serialization.ExperimentalSerializationApi
import kotlinx.serialization.Serializable
import kotlinx.serialization.descriptors.elementNames
import kotlinx.serialization.json.JsonElement
import org.junit.Test
import tv.plurx.cifleet.core.control.ControlClient
import tv.plurx.cifleet.core.control.SignedOut
import tv.plurx.cifleet.core.control.signOut
import tv.plurx.cifleet.core.model.Attention
import tv.plurx.cifleet.core.model.DeviceList
import tv.plurx.cifleet.core.model.FleetJson
import tv.plurx.cifleet.core.model.PushHealth
import tv.plurx.cifleet.core.model.array
import tv.plurx.cifleet.core.model.get
import tv.plurx.cifleet.core.model.long
import tv.plurx.cifleet.core.model.obj
import tv.plurx.cifleet.core.model.string
import tv.plurx.cifleet.core.nav.Deeplink
import tv.plurx.cifleet.core.nav.Destination
import tv.plurx.cifleet.core.nav.MoreList
import tv.plurx.cifleet.core.nav.Route
import tv.plurx.cifleet.core.nav.text
import tv.plurx.cifleet.core.nav.url
import tv.plurx.cifleet.core.net.CollectorEndpoint
import tv.plurx.cifleet.core.net.CollectorError
import tv.plurx.cifleet.core.push.ActionActivity
import tv.plurx.cifleet.core.push.DeviceError
import tv.plurx.cifleet.core.push.DeviceIdentity
import tv.plurx.cifleet.core.push.DeviceRegistrar
import tv.plurx.cifleet.core.push.DeviceTokenStore
import tv.plurx.cifleet.core.push.Interruption
import tv.plurx.cifleet.core.push.PushAction
import tv.plurx.cifleet.core.push.PushCategory
import tv.plurx.cifleet.core.push.PushContent
import tv.plurx.cifleet.core.push.WatchedAction

class MemoryDeviceToken(private var kept: String? = null) : DeviceTokenStore {
    override suspend fun token(): String? = kept
    override suspend fun store(token: String) {
        kept = token
    }

    override suspend fun remove() {
        kept = null
    }
}

/** One recorded FCM message: the data the app receives, and how the notifier addressed it. */
private class Message(val name: String, val channel: String, val data: Map<String, String>, val android: JsonElement?)

/** The collector's recorded answers to the device writes (mobile/contract/fixtures/device-exchanges.json). */
private class DeviceExchange(
    val name: String,
    val path: String,
    val authorization: String,
    val request: JsonElement?,
    val status: Int,
    val body: JsonElement,
)

/**
 * Push, against what the collector and the notifier recorded (mobile/contract/fixtures: `push.json`,
 * `device-exchanges.json`, `devices*.json`, `action-watched.json`). The FCM messages are the ones the
 * Android app receives; what is APNs's alone (categories as `aps.category`, the Live Activity's push
 * token) is the iOS tests'.
 */
@OptIn(ExperimentalSerializationApi::class)
class PushTest {
    private fun messages(): Map<String, Message> =
        FleetJson.parseToJsonElement(Fixtures.text("push"))["messages"].array!!.associate { entry ->
            val fcm = entry["fcm"]["message"]
            val data = fcm["data"].obj!!.mapValues { it.value.string!! }
            entry["name"].string!! to Message(entry["name"].string!!, entry["channel"].string!!, data, fcm["android"])
        }

    private fun exchange(name: String): DeviceExchange = FleetJson.parseToJsonElement(Fixtures.text("device-exchanges")).array!!
        .map {
            DeviceExchange(
                it["name"].string!!, it["path"].string!!, it["authorization"].string!!, it["request"],
                it["status"].long!!.toInt(), it["body"]!!,
            )
        }
        .first { it.name == name }

    private fun alert(name: String): PushContent.Alert = assertNotNull(PushContent.parse(messages().getValue(name).data) as? PushContent.Alert, name)

    // Notifications

    @Test
    fun everyRecordedCategoryIsOneTheAppKnows() {
        for (message in messages().values.filter { it.channel == "alert" }) {
            val category = message.data.getValue("category")
            assertNotNull(PushCategory.of(category), "${message.name} names $category")
            assertEquals(category, alert(message.name).alert.category.raw)
            assertEquals(Interruption.of(message.data["interruption"]).raw, message.data["interruption"], message.name)
        }
        assertEquals(listOf("Open incident", "Why waiting"), PushCategory.incidentWaiting.actions.map { it.title })
        assertEquals(listOf(PushAction.Open("Open request")), PushCategory.request.actions)
        assertTrue(PushCategory.notice.actions.isEmpty())
    }

    @Test
    fun aNotificationAndItsButtonsOpenTheRightScreens() {
        val pool = alert("pool_offline").alert
        val incident = assertNotNull(pool.target).id
        assertEquals("pool_offline", pool.kind)
        assertEquals(PushCategory.incidentWaiting, pool.category)
        assertEquals(Interruption.timeSensitive, pool.interruption)
        assertEquals(Deeplink(Destination.now, listOf(Route.Incident(incident))), pool.link())
        assertEquals(Deeplink(Destination.jobs, listOf(Route.Job(81))), pool.link(why = true))
        assertEquals("now/incident/$incident", pool.link().text)

        val request = alert("request").alert
        val id = assertNotNull(request.target).id
        assertEquals(Deeplink(Destination.coordination, listOf(Route.Request(id))), request.link(), "a request is decided in Coordination, on its own screen")
        assertEquals(request.link(), request.link(why = true), "no job: the button's own target")

        val done = alert("action-confirmed").alert
        assertEquals(Deeplink(Destination.now, listOf(Route.Action(assertNotNull(done.target).id))), done.link())
        assertEquals("watch-${done.target!!.id}", done.id, "one notification per watched action")

        // A cleared item leads nowhere in particular, and a message this app cannot read opens Now.
        val cleared = alert("item-cleared").alert
        assertEquals(Deeplink(Destination.now), cleared.link())
        assertTrue(cleared.isSilent)
        assertFalse(pool.isSilent)
        assertNull(PushContent.parse(mapOf("type" to "alert")), "an alert with nothing to say is not shown")
        assertNull(PushContent.parse(emptyMap()))
        assertNull(PushContent.parse(mapOf("type" to "tracking", "id" to "x", "title" to "hello")))
        val odd = PushContent.parse(
            mapOf("type" to "alert", "id" to "x", "title" to "Odd", "route" to "teleport", "route_id" to "x", "category" to "mystery"),
        ) as PushContent.Alert
        assertEquals(Deeplink(Destination.now), odd.alert.link())
        assertEquals(PushCategory.notice, odd.alert.category, "a category this app does not know has no buttons")
        assertEquals(Interruption.normal, odd.alert.interruption)
    }

    @Test
    fun noMessageCarriesACredential() {
        for (message in messages().values) {
            val text = message.data.toString() + message.android.toString()
            for (word in listOf("token", "Authorization", "request_id")) {
                assertFalse(text.contains(word), "${message.name} carries $word")
            }
        }
    }

    @Test
    fun aMessageIsOneNotificationPerAttentionId() {
        for (message in messages().values) {
            val key = message.data["id"] ?: ("activity-" + message.data.getValue("action_id"))
            assertEquals(key, message.android["collapse_key"].string, "${message.name}: an update replaces what it is about")
        }
    }

    @Test
    fun linksRoundTripThroughTheAppsScheme() {
        val links = listOf(
            Deeplink(Destination.now, listOf(Route.Action("52c9b76ae2e12a945b3a5a89cad3eb60"))),
            Deeplink(Destination.jobs, listOf(Route.Job(81))),
            Deeplink(Destination.fleet, listOf(Route.Host("host2")), "runners"),
            Deeplink(Destination.more, listOf(Route.Notifications)),
            Deeplink(Destination.more, listOf(Route.Devices)),
            Deeplink(Destination.more, listOf(Route.List(MoreList.capacity))),
            Deeplink(Destination.coordination, listOf(Route.Request("3f9c12ab52c92b285eb3f8610c337224"))),
            Deeplink(Destination.coordination),
        )
        for (link in links) {
            assertEquals(link, Deeplink.parse(link.text), link.text)
            assertEquals(link, Deeplink.parseUrl(link.url), link.url)
        }
        assertEquals("cifleet://now/action/52c9b76ae2e12a945b3a5a89cad3eb60", links[0].url)
        assertNull(Deeplink.parseUrl("https://now/action/x"), "only the app's own scheme")
        assertNull(Deeplink.parseUrl("cifleet://nowhere"))
        assertEquals(
            Deeplink(Destination.more, listOf(Route.Notifications)),
            Deeplink.of(Attention.Target("notifications", "push"), Destination.now),
            "the push item on Now opens Notifications",
        )
    }

    // The ongoing notification

    @Test
    fun theActivityStateIsTheCollectorsKeyForKey() {
        val attention = Fixtures.decode<Attention>("attention")
        val row = assertNotNull(attention.inFlight.firstOrNull()?.activity)
        assertEquals("Drain runner 60 · host2", row.title)
        assertEquals("Requested · not confirmed stopped", row.state)
        assertEquals(listOf(false, false), listOf(row.isFinal, row.isConfirmed))
        val job = assertNotNull(row.job)
        assertEquals("heavy-test", job.name)
        assertEquals(1020, assertNotNull(job.usualEnd) - job.started)
        assertEquals(1_795_875_320L, row.requestedAt)
        assertEquals(Attention.BusyJob(74, "heavy-test", 1_795_874_820, 1020), attention.inFlight.first().busyJob)

        // What the notifier pushes decodes as the same type, with nothing left over.
        val recorded = messages()
        val pushed = recorded.getValue("activity-update").data
        val update = assertNotNull(PushContent.parse(pushed) as? PushContent.Activity)
        assertFalse(update.ends)
        assertEquals("52c9b77861240d6e3be66fc8ce4055b0", update.actionID)
        assertEquals(row, ActionActivity.of(pushed), "the notifier's update says what the collector's own read says")
        assertEquals(
            ActionActivity.serializer().descriptor.elementNames.toSet(), pushed.keys - setOf("type", "event", "action_id"),
            "every key the collector sends is one the activity holds",
        )
        val end = assertNotNull(PushContent.parse(recorded.getValue("activity-end-drain-61").data) as? PushContent.Activity)
        assertTrue(end.ends)
        assertEquals(listOf(true, true), listOf(end.activity.isFinal, end.activity.isConfirmed))
        assertEquals("Confirmed stopped", end.activity.state)
        assertNull(end.activity.job)

        val watched = Fixtures.decode<WatchedAction>("action-watched")
        assertEquals(row, watched.activity, "the app's own read of a watched action says the same")
        assertEquals("in_flight", watched.phase)
    }

    @Test
    fun theNotificationWordsItsJobAgainstTheUsualTime() {
        val row = Fixtures.decode<Attention>("attention").inFlight.first().activity!!
        val started = row.jobStarted!!
        assertEquals("heavy-test · 8 min in · usual 17 min", row.jobLine(started + 480))
        assertEquals(480f / 1020f, assertNotNull(row.progress(started + 480)))
        assertEquals(1f, row.progress(started + 5000), "past its usual time the bar is full, not beyond")
        assertEquals(0f, row.progress(started - 10))
        val bare = row.copy(jobP50 = null)
        assertEquals("heavy-test · 8 min in", bare.jobLine(started + 480))
        assertNull(bare.progress(started + 480), "no usual time, no progress to show")
        val none = row.copy(jobName = null, jobStarted = null, jobP50 = null)
        assertNull(none.jobLine(started))
        assertNull(none.progress(started))
    }

    @Test
    fun instantsMoveToTheDevicesClock() {
        val state = ActionActivity("Drain runner 60 · host2", "Requested", "in_flight", 1000, "heavy-test", 400, 600)
        val moved = state.shifted(50)
        assertEquals(listOf<Long?>(1050, 450, 600), listOf(moved.requestedAt, moved.jobStarted, moved.jobP50), "a duration is not an instant")
        assertEquals(state, state.shifted(0))
        assertEquals(
            Deeplink(Destination.now, listOf(Route.Action("52c9b76ae2e12a945b3a5a89cad3eb60"))),
            tv.plurx.cifleet.core.push.actionLink("52c9b76ae2e12a945b3a5a89cad3eb60"),
        )
    }

    // Devices

    @Serializable
    private class PushAttention(val push: PushHealth, val item: Attention.Item)

    @Test
    fun theDeviceListAndPushHealthDecode() {
        val list = Fixtures.decode<DeviceList>("devices-reported")
        assertEquals(listOf("iPhone 17e", "Pixel 9"), list.devices.map { it.name })
        val phone = list.devices.first()
        assertEquals(listOf("ios", "development", "sam"), listOf(phone.platform, phone.environment, phone.login))
        assertEquals(true, phone.hasToken)
        assertEquals("delivered", phone.lastDelivery?.outcome)
        assertEquals(2L, phone.watching)
        val health = assertNotNull(list.push)
        assertFalse(health.isDelivering)
        assertEquals("ok", health.notifier?.apns?.state)
        assertEquals("unavailable", health.notifier?.fcm?.state)
        assertEquals(true, Fixtures.decode<DeviceList>("devices").push?.detail?.contains("never reported"))
        assertEquals("idle", Fixtures.decode<Attention>("attention").push?.state)

        val said = Fixtures.decode<PushAttention>("push-attention")
        assertEquals(listOf("push", "Push is not delivering"), listOf(said.item.kind, said.item.title))
        assertEquals(false, said.item.notify)
        assertEquals(Deeplink(Destination.more, listOf(Route.Notifications)), said.item.target?.let { Deeplink.of(it, Destination.now) })
    }

    @Test
    fun anOngoingNotificationIsShownOnlyForAnActionThisDeviceFollows() {
        val update = assertNotNull(PushContent.parse(messages().getValue("activity-update").data) as? PushContent.Activity)
        val end = assertNotNull(PushContent.parse(messages().getValue("activity-end-drain-61").data) as? PushContent.Activity)
        assertEquals(PushContent.Activity.Step.show, update.step(setOf(update.actionID)))
        assertEquals(PushContent.Activity.Step.ignore, update.step(emptySet()), "a message about an action nobody here follows shows nothing")
        assertEquals(PushContent.Activity.Step.ignore, update.step(setOf("another")))
        assertEquals(PushContent.Activity.Step.end, end.step(emptySet()), "an end only takes a notification away")
        assertEquals(PushContent.Activity.Step.end, end.step(setOf(end.actionID)))
        // The id names the notification and its link: one no link may carry is no message.
        assertNull(PushContent.parse(messages().getValue("activity-update").data + ("action_id" to "../signout")))
    }

    // Signing out

    private fun signingOut(answers: List<Answer>, vault: FakeVault, store: MemoryDeviceToken): Triple<ControlClient, DeviceRegistrar, Recorded> {
        val transport = Recorded(answers)
        val client = ControlClient(CollectorEndpoint.parse("http://127.0.0.1:8793"), transport)
        return Triple(client, DeviceRegistrar(client, store, pixel), transport)
    }

    private fun recorded(exchange: DeviceExchange): Answer =
        answer(exchange.status, mapOf("Content-Type" to "application/json"), exchange.body.toString().encodeToByteArray())

    @Test
    fun signingOutRemovesTheDeviceWithItsOwnTokenBeforeTheOperatorsIsAskedFor() = runTest {
        val vault = FakeVault()
        val store = MemoryDeviceToken("device-secret")
        val (client, registrar, transport) = signingOut(listOf(recorded(exchange("device-revoked")), Exchange.all()["signout"]!!.answer), vault, store)
        val out = signOut(client, vault, registrar)
        assertEquals(SignedOut(tokenForgotten = true, deviceRemoved = true), out)
        assertEquals(SignedOut.FORGOTTEN, out.words)
        assertEquals(listOf("/api/devices/${pixel.deviceID}/revoke", "/api/signout"), transport.asked.map { it.path() })
        assertEquals(listOf("Device device-secret", "token fixture"), transport.asked.map { it.headers["Authorization"] })
        assertNull(store.token())
        assertFalse(vault.holdsToken())
    }

    @Test
    fun aCancelledPromptStillRemovesTheDevice() = runTest {
        val vault = FakeVault(denial = "The prompt was cancelled.")
        val store = MemoryDeviceToken("device-secret")
        val (client, registrar, transport) = signingOut(listOf(recorded(exchange("device-revoked"))), vault, store)
        val out = signOut(client, vault, registrar)
        assertEquals(SignedOut(tokenForgotten = false, deviceRemoved = true), out)
        assertEquals(SignedOut.NOT_TOLD, out.words)
        assertEquals(listOf("/api/devices/${pixel.deviceID}/revoke"), transport.asked.map { it.path() }, "the device's own token needs no prompt")
        assertEquals("Device device-secret", transport.asked.single().headers["Authorization"])
        assertNull(store.token())
        assertFalse(vault.holdsToken(), "the token is dropped from this device whatever the collector was told")
    }

    @Test
    fun signingOutOfACollectorThatDoesNotAnswerSaysWhatItStillLists() = runTest {
        val vault = FakeVault()
        val store = MemoryDeviceToken("device-secret")
        val (client, registrar, _) = signingOut(emptyList(), vault, store)
        val out = signOut(client, vault, registrar)
        assertEquals(SignedOut(tokenForgotten = false, deviceRemoved = false), out)
        assertEquals("${SignedOut.NOT_TOLD} ${SignedOut.STILL_LISTED}", out.words)
        assertNull(store.token())
        assertFalse(vault.holdsToken())
        // A device that was never registered has nothing to remove, and nothing is asked with a device token.
        val (bare, unregistered, asked) = signingOut(listOf(Exchange.all()["signout"]!!.answer), FakeVault(), MemoryDeviceToken())
        assertEquals(SignedOut(tokenForgotten = true, deviceRemoved = true), signOut(bare, FakeVault(), unregistered))
        assertEquals(listOf("/api/signout"), asked.asked.map { it.path() })
    }

    private data class Made(val registrar: DeviceRegistrar, val transport: Recorded)

    private fun registrar(
        answers: List<DeviceExchange>,
        store: MemoryDeviceToken,
        identity: DeviceIdentity,
        base: String = "http://127.0.0.1:8793",
    ): Made {
        val transport = Recorded(answers.map { answer(it.status, mapOf("Content-Type" to "application/json"), it.body.toString().encodeToByteArray()) })
        return Made(DeviceRegistrar(ControlClient(CollectorEndpoint.parse(base), transport), store, identity), transport)
    }

    private val pixel = DeviceIdentity("android-5f6a7b8c9d0e", "Pixel 9", "0.1 (1)", "android-5f6a7b8c")
    private val phone = DeviceIdentity("0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d", "iPhone 17e", "0.1 (2)", "ios-0a1b2c3d")

    private fun body(request: tv.plurx.cifleet.core.net.HttpRequest): JsonElement = FleetJson.parseToJsonElement((request.body ?: ByteArray(0)).decodeToString())

    @Test
    fun registeringSendsWhatWasRecordedAndKeepsOnlyTheDeviceToken() = runTest {
        val recorded = exchange("device-registered-android")
        val store = MemoryDeviceToken()
        val (registrar, transport) = registrar(listOf(recorded), store, pixel)
        assertFalse(registrar.isRegistered())
        val device = registrar.register(recorded.request["push_token"].string!!, "fixture")
        assertEquals("sam", device.login)
        assertEquals("android", device.platform)
        val request = assertNotNull(transport.asked.firstOrNull())
        assertEquals(recorded.path, request.path())
        assertEquals("token fixture", request.headers["Authorization"])
        assertEquals(recorded.request, body(request), "the registration is the recorded one, field for field")
        assertEquals(recorded.body["device_token"].string, store.token())
        assertTrue(registrar.isRegistered())
    }

    @Test
    fun theDevicesOwnWritesCarryItsTokenNotTheOperators() = runTest {
        val store = MemoryDeviceToken("device-secret")
        val action = "52c9b77861240d6e3be66fc8ce4055b0"
        val (registrar, transport) = registrar(
            listOf(exchange("device-push-refreshed"), exchange("watch-started"), exchange("watch-stopped"), exchange("device-revoked")),
            store, phone,
        )
        registrar.refresh(exchange("device-push-refreshed").request["push_token"].string!!)
        registrar.watch(action)
        registrar.watch(action, watching = false)
        registrar.unregister()
        val asked = transport.asked
        assertEquals(listOf("push", "watch", "watch", "revoke"), asked.map { it.path().substringAfterLast('/') })
        assertTrue(asked.all { it.headers["Authorization"] == "Device device-secret" })
        assertEquals(exchange("device-push-refreshed").request, body(asked[0]))
        assertEquals(exchange("watch-started").request, body(asked[1]))
        assertEquals(exchange("watch-stopped").request, body(asked[2]))
        assertNull(store.token(), "a device that removed itself keeps no token")
    }

    @Test
    fun aRegistrationRemovedAtTheCollectorIsForgottenHere() = runTest {
        val store = MemoryDeviceToken("stale-secret")
        val (registrar, transport) = registrar(listOf(exchange("device-push-wrong-token")), store, phone)
        assertFailsWith<DeviceError.NotRegistered>("the collector refused it") { registrar.refresh("ef".repeat(32)) }
        assertNull(store.token())
        assertFailsWith<DeviceError.NotRegistered>("nothing is sent without a device token") { registrar.watch("52c9b77861240d6e3be66fc8ce4055b0") }
        assertEquals(1, transport.asked.size)
    }

    /** What the collector lists once a registration lapsed (`devices-lapsed` in `device-exchanges.json`). */
    private fun lapsedList(): DeviceList = FleetJson.decodeFromJsonElement(DeviceList.serializer(), exchange("devices-lapsed").body)

    private fun listed(deviceID: String, reason: String?): DeviceList = FleetJson.decodeFromString(
        DeviceList.serializer(),
        """{"schema":1,"devices":[{"device_id":"$deviceID","name":"Pixel 9","platform":"android","login":"sam",
           "has_token":${reason == null},"dead_at":${if (reason == null) "null" else "1795000000"},
           "dead_reason":${reason?.let { "\"$it\"" } ?: "null"}}]}""",
    )

    /** The same cases as `PushTests.testALapsedRegistrationIsForgottenAndSaysHowToRegisterAgain` on iOS. */
    @Test
    fun aLapsedRegistrationIsForgottenAndSaysHowToRegisterAgain() = runTest {
        // The device token of a lapsed registration is refused like one the collector never issued.
        val refusal = exchange("device-push-lapsed")
        assertEquals(401, refusal.status)
        assertEquals("that is not this device's token, or its registration has lapsed; register the device again", refusal.body["error"].string)
        val store = MemoryDeviceToken("device-secret")
        val (registrar, _) = registrar(listOf(refusal), store, pixel)
        assertFailsWith<DeviceError.NotRegistered> { registrar.watch("52c9b77861240d6e3be66fc8ce4055b0") }
        assertNull(store.token())

        // The device list says so before any write is tried: the device's own row, lapsed (the recorded
        // listing is of the phone the collector registered).
        val kept = MemoryDeviceToken("device-secret")
        val own = registrar(emptyList(), kept, phone).registrar
        assertFalse(own.lapsed(listed(phone.deviceID, null)), "a device that can be pushed to")
        assertFalse(own.lapsed(listed(phone.deviceID, "Unregistered")), "a dead push token is not a lapsed registration")
        val lapsed = lapsedList()
        val row = lapsed.devices.single { it.deviceID == phone.deviceID }
        val reason = assertNotNull(row.deadReason)
        assertTrue(reason.startsWith("Registration lapsed: "), reason)
        assertFalse(own.lapsed(listed("android-000000000000", reason)), "another device's registration")
        assertEquals("device-secret", kept.token())
        assertTrue(row.lapsed)
        assertEquals("$reason.", row.unreachable)
        assertTrue(own.lapsed(lapsed))
        assertNull(kept.token(), "the token the collector refuses is forgotten")
        assertFalse(own.isRegistered())
        assertEquals(
            "The push service no longer knows it (Unregistered). Open the app on it to register again.",
            listed(pixel.deviceID, "Unregistered").devices.single().unreachable,
        )
        assertNull(listed(pixel.deviceID, null).devices.single().unreachable)
    }

    /** The same cases as `PushTests.testADeviceAnotherLoginRegisteredAndATokenTheForgeRejects` on iOS. */
    @Test
    fun aDeviceAnotherLoginRegisteredAndATokenTheForgeRejects() = runTest {
        fun refused(status: Int, error: String) = DeviceExchange("refused", "/api/devices", "token", null, status, FleetJson.parseToJsonElement("""{"error":"$error"}"""))
        val refusal = exchange("device-owned-by-another")
        assertEquals(403, refusal.status)
        val owned = assertNotNull(refusal.body["error"].string)
        assertEquals("this device is registered to sam; they register it again, or revoke it first", owned)
        val store = MemoryDeviceToken()
        val (registrar, _) = registrar(listOf(refusal), store, phone)
        val error = assertFailsWith<DeviceError.OwnedByAnother> { registrar.register("ab".repeat(32), "fixture") }
        assertEquals("The collector says: $owned. To be told under your own login, register this install as a new device.", error.words)
        assertFalse(registrar.isRegistered())

        // The forge rejects the token kept on the device: it is no sign-in any more.
        val (stale, _) = registrar(listOf(refused(401, "the forge rejected that token")), MemoryDeviceToken(), pixel)
        val rejected = assertFailsWith<DeviceError.NotSignedIn> { stale.register("ab".repeat(32), "fixture") }
        assertEquals(
            "The collector did not accept the token kept on this device (the forge rejected that token). " +
                "Sign out and sign in again under More, then turn notifications on.",
            rejected.words,
        )
        // Any other 403 is the collector's own sentence, as before.
        val (readOnly, _) = registrar(listOf(exchange("device-read-only")), MemoryDeviceToken(), pixel)
        assertFailsWith<DeviceError.Refused> { readOnly.register("ab".repeat(32), "fixture-ro") }
    }

    @Test
    fun refusalsAreTheCollectorsWords() = runTest {
        val readOnly = registrar(listOf(exchange("device-read-only")), MemoryDeviceToken(), phone).registrar
        try {
            readOnly.register("ab".repeat(32), "fixture-ro")
            fail("a read-only account registers nothing")
        } catch (error: DeviceError) {
            assertEquals("sam cannot operate the acme fleet", error.words)
        }
        assertFalse(readOnly.isRegistered())
        val invalid = registrar(listOf(exchange("device-invalid")), MemoryDeviceToken(), phone).registrar
        assertEquals(
            "push_token must be the token the push service gave this device (lower-case hex)",
            assertFailsWith<DeviceError> { invalid.register("not a token", "fixture") }.words,
        )
        // A collector that predates push answers 404 "not found".
        val old = DeviceExchange("old", "/api/devices", "token", null, 404, FleetJson.parseToJsonElement("""{"error":"not found"}"""))
        val legacy = registrar(listOf(old), MemoryDeviceToken(), phone).registrar
        try {
            legacy.register("ab".repeat(32), "fixture")
            fail("not served")
        } catch (error: DeviceError) {
            assertEquals(DeviceError.Collector(CollectorError.NotServed), error)
            assertEquals("This collector does not serve push registrations yet.", error.words)
        }
        // No answer at all is the collector's own sentence, not a silent success.
        val silent = registrar(emptyList(), MemoryDeviceToken(), phone).registrar
        assertEquals(
            "The collector cannot be reached. Could not connect to the server.",
            assertFailsWith<DeviceError> { silent.register("ab".repeat(32), "fixture") }.words,
        )
    }

    @Test
    fun aTokenOfEitherKindLeavesOnlyWhereTheCollectorTakesOne() = runTest {
        // Over plain HTTP on a tailnet the collector takes no token, so neither kind leaves: nothing is asked.
        val tailnet = registrar(listOf(exchange("device-registered-android")), MemoryDeviceToken("device-secret"), pixel, "http://100.101.102.103:8790")
        assertFailsWith<DeviceError> { tailnet.registrar.register("ab".repeat(32), "fixture") }
        assertFailsWith<DeviceError> { tailnet.registrar.watch("52c9b77861240d6e3be66fc8ce4055b0") }
        assertTrue(tailnet.transport.asked.isEmpty(), "no token reached the transport")
        // On the operator's own LAN it does, as for a control.
        val lan = registrar(listOf(exchange("watch-started")), MemoryDeviceToken("device-secret"), pixel, "http://127.0.0.1:8790")
        lan.registrar.watch("52c9b77861240d6e3be66fc8ce4055b0")
        assertEquals(1, lan.transport.asked.size)
        assertFailsWith<CollectorEndpoint.InvalidEndpoint>("plain HTTP off the operator's networks is never an endpoint") {
            CollectorEndpoint.parse("http://203.0.113.7:8790")
        }
    }
}
