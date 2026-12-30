package tv.plurx.cifleet.core

import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNotSame
import kotlin.test.assertSame
import kotlin.test.assertTrue
import kotlinx.coroutines.test.runTest
import org.junit.Test
import tv.plurx.cifleet.core.net.CollectorClient
import tv.plurx.cifleet.core.net.CollectorEndpoint
import tv.plurx.cifleet.core.state.Fleet
import tv.plurx.cifleet.core.state.Freshness.Link

class FleetTest {
    private fun fleet(answers: List<Answer>): Pair<Fleet, Recorded> {
        val transport = Recorded(answers)
        return Fleet(CollectorClient(CollectorEndpoint.parse("http://127.0.0.1:8791"), transport)) to transport
    }

    @Test
    fun onlyWatchedFeedsArePolledAndTheAttentionViewAlways() = runTest {
        val attention = Fixtures.text("attention").encodeToByteArray()
        val (fleet, transport) = fleet(listOf(answer(200, emptyMap(), attention)))
        fleet.snapshot
        fleet.refreshWatched()
        assertEquals(listOf("/api/attention"), transport.asked.map { it.path() })

        assertSame(fleet.snapshot, fleet.snapshot, "one feed per route")

        val (watching, both) = fleet(emptyList())
        watching.snapshot.watchers.set(1)
        watching.refreshWatched()
        assertEquals(setOf("/api/attention", "/api/snapshot"), both.asked.map { it.path() }.toSet())
        assertFalse(watching.snapshot.hasValue)
        assertEquals(1, watching.snapshot.freshness.missed)
    }

    @Test
    fun aFeedKeepsWhatItReadWhenTheNextReadFailsAndSaysWhatItCouldNotRead() = runTest {
        val (fleet, _) = fleet(
            listOf(
                answer(200, mapOf("X-CI-Fleet-Now" to "1000"), Fixtures.text("brief").encodeToByteArray()),
                answer(404),
            ),
        )
        val brief = fleet.brief
        brief.refresh()
        assertTrue(brief.freshness.isLive, "a read with no freshness word of its own is as fresh as its answer")
        assertEquals(5, brief.value?.hosts?.size)
        brief.refresh()
        assertEquals(Link.Unavailable("This collector does not serve host room yet."), brief.freshness.link)
        assertEquals(5, brief.value?.hosts?.size, "what was read stays, to be shown as old")
    }

    @Test
    fun detailReadsAreKeyedByWhatTheyRead() = runTest {
        val (fleet, transport) = fleet(listOf(answer(200, emptyMap(), Fixtures.text("journal-action").encodeToByteArray())))
        assertNotSame(fleet.journal("a"), fleet.journal("b"))
        fleet.journal("a").refresh()
        assertEquals("http://127.0.0.1:8791/api/journal?action_id=a", transport.asked.firstOrNull()?.url)
        assertEquals(4, fleet.journal("a").value?.events?.size)
    }
}
