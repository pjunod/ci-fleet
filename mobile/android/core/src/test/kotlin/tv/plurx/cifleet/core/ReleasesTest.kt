package tv.plurx.cifleet.core

import java.util.TimeZone
import kotlin.test.assertEquals
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.assertTrue
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.test.runTest
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonPrimitive
import org.junit.Test
import tv.plurx.cifleet.core.control.ControlClient
import tv.plurx.cifleet.core.control.ControlEvent
import tv.plurx.cifleet.core.control.ControlRefusal
import tv.plurx.cifleet.core.control.ControlRequest
import tv.plurx.cifleet.core.control.ControlRunner
import tv.plurx.cifleet.core.control.ControlState
import tv.plurx.cifleet.core.control.DeviceSession
import tv.plurx.cifleet.core.control.cancelRelease
import tv.plurx.cifleet.core.control.pauseRelease
import tv.plurx.cifleet.core.control.release
import tv.plurx.cifleet.core.model.*
import tv.plurx.cifleet.core.nav.Deeplink
import tv.plurx.cifleet.core.nav.Destination
import tv.plurx.cifleet.core.nav.MoreList
import tv.plurx.cifleet.core.nav.Place
import tv.plurx.cifleet.core.nav.Route
import tv.plurx.cifleet.core.nav.text
import tv.plurx.cifleet.core.net.CollectorEndpoint

class ReleasesTest {
    private val view = Fixtures.decode<ReleasesView>("releases")
    private fun app(id: String) = view.apps.first { it.id == id }
    private val exchanges = Exchange.all()
    private val device = DeviceSession("ios-0a1b2c3d")

    @Test
    fun theViewDecodes() {
        assertEquals(listOf("cinema", "fleet", "curator", "link"), view.apps.map { it.id })
        assertEquals("Signing Mac online, free", view.signingMac.words)
        val cinema = app("cinema")
        assertEquals(listOf("2 waiting", "2 waiting", "2 waiting"), cinema.platforms.map { ReleaseWords.state(it) })
        assertEquals("0.12.0 (2841, 2848)", cinema.latest)
        assertEquals(listOf(2134L, 3107L, 3104L), cinema.waiting?.map { it.pr })
        assertEquals(mapOf("automatic" to "on", "external" to "on"), cinema.pauses?.mapValues { it.value.state })
        assertEquals("All platforms", ReleaseWords.reach(cinema, cinema.waiting!![0].platforms!!))
        assertEquals("Up to date", ReleaseWords.state(app("fleet").platforms[0]))
        assertEquals("Build failed", ReleaseWords.state(app("fleet").platforms[1]))
        assertEquals("Google Play refused the upload: sign-in expired (error 401)", app("fleet").failure?.line)
        assertEquals(listOf("android"), app("fleet").failure?.platforms)
        assertEquals("Unknown", ReleaseWords.state(app("link").platforms[0]))
        assertEquals(listOf("link"), view.apps.filter { it.silent }.map { it.id })
        assertNull(app("link").latest)
    }

    @Test
    fun aPlatformNeverUploadedCanBeBuiltWhenTheOthersAreCurrent() {
        val curator = app("curator")
        assertEquals(false to true, curator.hasSomethingToBuild to curator.current)
        val android = curator.platforms[1].copy(build = null, state = "unknown")
        val partial = curator.copy(platforms = listOf(curator.platforms[0], android))
        assertEquals(true to false, partial.hasSomethingToBuild to partial.current)
        assertEquals(BuildPlan(listOf(android), false), partial.plan())
    }

    @Test
    fun unknownKeysAndMissingFieldsAreLenient() {
        val bare = FleetJson.decodeFromString<ReleasesView>("""{"apps":[{"id":"x","name":"X","new":1}],"later":true}""")
        assertEquals("Signing Mac not connected", bare.signingMac.words)
        assertTrue(bare.apps[0].silent)
        assertEquals(BuildPlan(emptyList(), false), bare.apps[0].plan())
    }

    @Test
    fun whatEachBuildRecorded() {
        val cinema = app("cinema")
        val said = cinema.builds!!.map { cinema.said(it) }
        assertEquals(BuildSaid("1 change since 2845"), said[0])
        assertEquals(BuildSaid("No app change since the build before it", unchanged = true), said[2])
        assertEquals(BuildSaid("First build on record here"), said[3])
        val fleet = app("fleet")
        assertEquals("1 change since 57", fleet.said(fleet.builds!![0]).words)
    }

    @Test
    fun countsAndDatesComeFromTheirOwnFields() {
        val cinema = app("cinema")
        val now = view.generated!!
        // A cut list: the platform says more wait than are listed, and since earlier.
        val cut = cinema.copy(
            waiting = cinema.waiting!!.take(1), waitingCount = 250,
            platforms = cinema.platforms.map { it.copy(waiting = 250, oldestAt = now - 7200) },
        )
        assertEquals("250 changes are merged but not in any build. The oldest has waited 2 h.", cut.summary(now))
        assertEquals("250 waiting", ReleaseWords.state(cut.platforms[0]))
        assertEquals("250 changes since 2841", cut.platforms[0].since)
        val build = cinema.builds!![0].copy(changeCount = 140)
        assertEquals("140 changes since 2845", cinema.said(build).words)
    }

    @Test
    fun theWordsForAFailureAndAFinishedRun() {
        assertEquals("Android did not go out", ReleaseWords.failed(app("fleet").failure!!.platforms!!))
        val confirming = app("cinema").copy(request = ReleasesView.BuildRequest(1, state = "confirming"))
        assertEquals("Run finished, waiting for the upload record", confirming.progress(view.generated!!))
    }

    @Test
    fun aNewRefusalKeepsItsMessage() = runTest {
        for ((code, words) in listOf("already_running" to "a Cinema build is running", "unread" to "what waits for Cinema could not be read")) {
            val transport = Recorded(listOf(answer(409, mapOf("Content-Type" to "application/json"), """{"code":"$code","error":"$words"}""".encodeToByteArray())))
            val client = ControlClient(CollectorEndpoint.parse("http://127.0.0.1:8791"), transport)
            val runner = ControlRunner(request(), client, FakeVault(), MemoryPending(), backgroundScope, sleep = { })
            runner.send(ControlEvent.Confirm)
            runner.settle()
            assertEquals(ControlState.Refused(ControlRefusal.Conflict(words, null)), runner.state.value, code)
        }
    }

    @Test
    fun aPlanTakesWhatWaitsOrWhatWasAskedFor() {
        val cinema = app("cinema")
        assertEquals(listOf("ios", "tvos", "android"), cinema.plan().platforms.map { it.id })
        assertEquals(false, cinema.plan().rebuild)
        assertEquals(listOf("android"), app("fleet").plan().platforms.map { it.id })
        assertEquals(BuildPlan(emptyList(), false), app("curator").plan())
        assertEquals(true, app("curator").plan(listOf("ios", "android")).rebuild)
        // A platform never uploaded is built, and is not a rebuild.
        assertEquals(listOf("ios", "android"), app("link").plan().platforms.map { it.id })
        assertEquals(false, app("link").plan().rebuild)
    }

    @Test
    fun theReviewSheetSaysWhatGoesWhere() {
        val cinema = app("cinema")
        val review = view.review(cinema, listOf("ios", "tvos", "android"))
        assertEquals("Build 3 platforms", review.confirm)
        assertEquals("TestFlight and Play internal testers, then external TestFlight testers automatically", review.goesTo)
        assertEquals("The signing Mac is free. Starts within a minute.", review.waiting)
        assertEquals("main at 0000000000", review.from)
        assertNull(review.blocked)
        assertEquals("", review.explanation)
        assertEquals("2 changes since 2841", cinema.platforms[0].since)
        assertEquals("Play internal testers", view.review(cinema, listOf("android")).goesTo)
        assertEquals("Build 1 platform", view.review(cinema, listOf("android")).confirm)
        assertEquals("Choose a platform.", view.review(cinema, emptyList()).blocked)

        val paused = cinema.copy(pauses = mapOf("external" to ReleasesView.Pause("pausing")))
        assertEquals("TestFlight; sending to external testers is paused", view.review(paused, listOf("ios")).goesTo)
        val failing = cinema.copy(main = ReleasesView.Main("abc", "failure", listOf("unit / test")))
        assertEquals("Tests on main are failing: unit / test.", view.review(failing, listOf("ios")).blocked)
    }

    @Test
    fun anUnchangedBuildNeedsAReasonAndAnAppThatCanRebuild() {
        val cinema = app("cinema")
        val same = cinema.copy(platforms = cinema.platforms.map { it.copy(waiting = 0, state = "current") }, waiting = emptyList())
        val review = view.review(same, listOf("ios", "tvos", "android"))
        assertEquals(true, review.rebuild)
        assertEquals("Build anyway", review.confirm)
        assertTrue(review.explanation.endsWith("give a reason."))
        assertNull(review.blocked)
        assertEquals("Fleet cannot be rebuilt unchanged.", view.review(app("fleet"), listOf("ios")).blocked)
    }

    @Test
    fun anUnreadAppIsNotCalledUnchanged() {
        val cinema = app("cinema")
        val unread = cinema.copy(platforms = cinema.platforms.map { it.copy(waiting = 0, state = "unknown") }, waiting = emptyList())
        val review = view.review(unread, listOf("ios"))
        assertTrue(review.explanation.startsWith("It is not known whether anything has changed"))
        assertEquals(true, review.rebuild)
        assertEquals("Not known since 2841", unread.platforms[0].since)
        assertEquals(false, view.review(unread.copy(canRebuild = false), listOf("ios")).explanation.contains("give a reason"))
        val failed = cinema.copy(platforms = cinema.platforms.map { it.copy(waiting = 0, state = "failed", known = true) }, waiting = emptyList())
        assertEquals(true, failed.current)
        assertTrue(view.review(failed, listOf("ios")).explanation.startsWith("A new build would be identical"))
        val both = failed.copy(platforms = failed.platforms.map { it.copy(known = false) })
        assertEquals(false, both.current)
        assertTrue(view.review(both, listOf("ios")).explanation.startsWith("It is not known"))
    }

    @Test
    fun aSilentSigningMacIsWaitedFor() {
        val silent = view.copy(signing = ReleasesView.Signing("silent", seenAt = view.generated!! - 720))
        assertEquals("Signing Mac silent for 12 min", silent.signingMac.words)
        val review = silent.review(app("cinema"), listOf("ios"))
        assertEquals("Wait for it", review.confirm)
        assertEquals(true, review.wait)
        assertTrue(review.explanation.startsWith("Your request can wait"))
    }

    @Test
    fun momentsAreWordedByTheDevicesDay() {
        val utc = TimeZone.getTimeZone("UTC")
        val now = 1_795_875_480L
        val midnight = now - now % 86_400
        assertTrue(ReleaseWords.moment(midnight, now, utc).startsWith("today 00:00"))
        assertTrue(ReleaseWords.moment(midnight - 1, now, utc).startsWith("yesterday 23:59"))
        assertTrue(ReleaseWords.moment(midnight + 86_400, now, utc).startsWith("tomorrow "))
        assertEquals("–", ReleaseWords.moment(null, now, utc))
    }

    @Test
    fun releasesIsAListUnderMoreWithAScreenPerApp() {
        val link = Deeplink(Destination.more, listOf(Route.List(MoreList.releases), Route.Release("cinema")))
        assertEquals(link, Deeplink.parse("more/releases/release/cinema"))
        assertEquals("more/releases/release/cinema", link.text)
        assertEquals(Place.releases, Place.of(link.destination, link.path))
    }

    // The writes, as the recorded exchanges have them

    private fun request() =
        ControlRequest.release("cinema", "Cinema", view.review(app("cinema"), listOf("ios", "tvos", "android")), "", device)

    private fun runner(scope: CoroutineScope, request: ControlRequest, vararg names: String): Pair<ControlRunner, Recorded> {
        val transport = Recorded(names.map { assertNotNull(exchanges[it], it).answer })
        val client = ControlClient(CollectorEndpoint.parse("http://127.0.0.1:8791"), transport)
        return ControlRunner(request, client, FakeVault(), MemoryPending(), scope, sleep = { }) to transport
    }

    private fun sent(request: ControlRequest): JsonElement = request.payload

    @Test
    fun theBodiesAreTheRecordedOnes() {
        assertEquals(exchanges["release-requested"]!!.request, sent(request()))
        assertEquals(exchanges["release-requested"]!!.path, request().path)
        val cancel = ControlRequest.cancelRelease(1, "Cinema")
        assertEquals(exchanges["release-cancelled"]!!.request, sent(cancel))
        assertEquals(exchanges["release-cancelled"]!!.path, cancel.path)
        val pause = ControlRequest.pauseRelease("cinema", "external", true, "bad build", "Pause")
        assertEquals(exchanges["release-paused"]!!.request, sent(pause))
        assertEquals(exchanges["release-paused"]!!.path, pause.path)
    }

    @Test
    fun eachYesIsAccepted() = runTest {
        for (name in listOf("release-requested", "release-cancelled", "release-paused")) {
            val (runner, _) = runner(backgroundScope, request(), name)
            runner.send(ControlEvent.Confirm)
            runner.settle()
            assertTrue(runner.state.value is ControlState.Accepted, name)
        }
    }

    @Test
    fun eachConflictKeepsTheCollectorsReason() = runTest {
        val refusals = mapOf(
            "release-unchanged" to "ios has not changed since its last build",
            "release-already-requested" to "a Cinema build is already requested",
            "release-signing-silent" to "the signing Mac is not reporting",
        )
        for ((name, words) in refusals) {
            assertEquals(409, exchanges[name]!!.status)
            val (runner, transport) = runner(backgroundScope, request(), name)
            runner.send(ControlEvent.Confirm)
            runner.settle()
            assertEquals(ControlState.Refused(ControlRefusal.Conflict(words, null)), runner.state.value, name)
            assertEquals(1, transport.asked.size)
        }
    }

    @Test
    fun anAccountThatMayNotReleaseIsToldSo() = runTest {
        val (readOnly, _) = runner(backgroundScope, request(), "release-read-only", "whoami-read-only")
        readOnly.send(ControlEvent.Confirm)
        readOnly.settle()
        assertEquals(ControlState.Refused(ControlRefusal.ReadOnly("sam may not release Cinema")), readOnly.state.value)
        // An operator of the fleet who may not push to this app's repository.
        val (operator, _) = runner(backgroundScope, request(), "release-read-only", "whoami")
        operator.send(ControlEvent.Confirm)
        operator.settle()
        assertEquals(ControlState.Refused(ControlRefusal.Rejected(403, "sam may not release Cinema")), operator.state.value)
    }

    @Test
    fun theSessionSentIsTheDevices() {
        assertEquals(JsonPrimitive(device.session), request().body["session"])
    }
}
