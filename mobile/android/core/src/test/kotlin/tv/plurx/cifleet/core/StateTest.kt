package tv.plurx.cifleet.core

import java.io.IOException
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.assertTrue
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.TestScope
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import org.junit.Test
import tv.plurx.cifleet.core.net.CollectorClient
import tv.plurx.cifleet.core.net.CollectorEndpoint
import tv.plurx.cifleet.core.net.CollectorError
import tv.plurx.cifleet.core.state.Feed
import tv.plurx.cifleet.core.state.Freshness
import tv.plurx.cifleet.core.state.Freshness.Link
import tv.plurx.cifleet.core.state.Poller

class FreshnessTest {
    @Test
    fun oneMissIsToleratedAndTheSecondIsStale() {
        var freshness = Freshness()
        assertEquals(Link.Connecting, freshness.link)
        freshness = freshness.answered(fresh = true)
        assertTrue(freshness.isLive)
        freshness = freshness.failed(CollectorError.TimedOut)
        assertEquals(Link.Live, freshness.link)
        freshness = freshness.failed(CollectorError.Status(503))
        assertEquals(Link.Stale(missed = 2), freshness.link)
        freshness = freshness.failed(CollectorError.Undecodable("x"))
        assertEquals(Link.Stale(missed = 3), freshness.link)
        freshness = freshness.answered(fresh = true)
        assertEquals(listOf(true, true), listOf(freshness.isLive, freshness.missed == 0))
    }

    @Test
    fun aConnectionThatCannotBeMadeIsUnavailableAtOnce() {
        var freshness = Freshness()
        freshness = freshness.answered(fresh = true)
        freshness = freshness.failed(CollectorError.Unreachable("Could not connect to the server."))
        assertEquals(Link.Unavailable("Could not connect to the server."), freshness.link)
        freshness = freshness.failed(CollectorError.TimedOut)
        assertEquals(Link.Stale(missed = 2), freshness.link, "a hang after a refusal is still not current")
    }

    @Test
    fun anAnsweringCollectorWithAnOldSnapshotIsNotLive() {
        var freshness = Freshness()
        freshness = freshness.answered(fresh = false)
        assertEquals(Link.CollectorStale, freshness.link)
        assertFalse(freshness.isLive)
    }

    @Test
    fun neverLiveBeforeAnAnswer() {
        var freshness = Freshness()
        freshness = freshness.failed(CollectorError.TimedOut)
        assertEquals(Link.Connecting, freshness.link)
        freshness = freshness.failed(CollectorError.NotServed)
        assertEquals(Link.Unavailable("This collector does not serve what needs you yet."), freshness.link)
    }
}

class ModelTest {
    @Test
    fun agesComeFromTheCollectorsClockPlusTimeSinceItsAnswer() = runTest {
        val body = Fixtures.text("attention").encodeToByteArray()
        val transport = Recorded(
            listOf(
                answer(200, mapOf("ETag" to "\"a\"", "X-CI-Fleet-Now" to "1000", "X-CI-Fleet-Generated" to "996"), body),
                lost(IOException("Could not connect to the server.")),
            ),
        )
        val start = 50_000L
        val client = CollectorClient(CollectorEndpoint.parse("http://localhost"), transport)
        val feed = Feed("what needs you", clock = { start }, isFresh = { it.fresh ?: false }) { client.attention() }
        assertNull(feed.state.value.age(start))

        feed.refresh()
        assertTrue(feed.state.value.freshness.isLive)
        assertEquals(4L, feed.state.value.age(start))
        assertEquals(7L, feed.state.value.age(start + 3_000))
        assertEquals(1003L, feed.state.value.collectorNow(start + 3_000))

        feed.refresh()
        assertEquals(Link.Unavailable("Could not connect to the server."), feed.state.value.freshness.link)
        assertNotNull(feed.state.value.value, "what was read stays, to be shown as old")
        assertEquals(9L, feed.state.value.sinceAnswer(start + 9_000))
    }
}

class PollerTest {
    @Test
    fun pollsAtOnceWhenVisibleAndNotAtAllWhenHidden() = runTest {
        val wake = Channel<Unit>(Channel.UNLIMITED)
        var ticks = 0
        val poller = Poller(backgroundScope, sleep = { wake.receive() }, tick = { ticks += 1 })
        assertFalse(poller.isRunning)

        poller.setVisible(true)
        poller.setVisible(true)
        wake.trySend(Unit)
        runCurrent()
        assertEquals(2, ticks, "one on becoming visible, one after the interval")

        poller.setVisible(false)
        assertFalse(poller.isRunning)
        wake.trySend(Unit)
        runCurrent()
        assertEquals(2, ticks, "hidden: no further polls")
        wake.close()
    }
}
