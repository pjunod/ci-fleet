package tv.plurx.cifleet.core

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.fail
import kotlinx.serialization.SerializationException
import kotlinx.serialization.json.JsonElement
import tv.plurx.cifleet.core.model.*
import tv.plurx.cifleet.core.text.Span

class AttentionTest {
    @Test
    fun decodesTheNowRenderingsState() {
        val attention = Fixtures.decode<Attention>("attention")
        val now = Fixtures.now()

        assertEquals(2L, attention.counts?.incidents)
        assertEquals(7L, attention.counts?.jobsWaiting)
        assertEquals(1L, attention.counts?.requests)
        assertEquals(3L, attention.counts?.attention)
        assertEquals(true, attention.fresh)
        assertEquals(4L, attention.generated?.let { now - it })
        assertEquals(5L, attention.sources?.reporting)
        assertEquals(6L, attention.sources?.expected)
        assertEquals(emptyList<String>(), attention.unavailable)

        assertEquals(listOf("pool_offline", "request", "agent_silent"), attention.items.map { it.kind })
        assertEquals(listOf("diamond", "dashed_ring", "triangle"), attention.items.map { it.glyph })
        assertEquals("Offline pool `ci-nonvoter-store`", attention.items[0].title)
        assertEquals(2, attention.items[0].incidentIDs?.size)
        assertEquals("request", attention.items[1].target?.route)

        assertEquals("all", attention.inFlightScope)
        assertEquals(listOf<String?>("a-52c9b7"), attention.inFlight.map { it.shortID })
        assertEquals("Requested 2 min ago, not confirmed stopped.", attention.inFlight[0].stateText)
        assertEquals("Busy at last probe.", attention.inFlight[0].detail)

        assertEquals(7L, attention.waiting.total)
        assertEquals(listOf("offline only", "busy", "blocked"), attention.waiting.byClass.map { it.label })
        assertEquals(listOf(3L, 3L, 1L), attention.waiting.byClass.map { it.count })
        val first = assertNotNull(attention.waiting.jobs.firstOrNull())
        assertEquals("store-integration", first.name)
        assertEquals("#1340", first.pr)
        assertEquals("14 min", first.since?.let { Span.text(now - it) })
        assertEquals("Only runner store-01 (rack1) is offline: VM stopped.", first.why)
    }

    @Test
    fun theActorReadNarrowsTheScope() {
        assertEquals("actor", Fixtures.decode<Attention>("attention-actor").inFlightScope)
    }

    @Test
    fun unknownKeysAndMissingOptionalFieldsDoNotBreakDecoding() {
        val later = """{"items": [{"id": "1", "kind": "new_kind", "title": "t", "added": {"x": 1}}], "in_flight": [],""" +
            """ "waiting": {"total": 0, "by_class": [], "jobs": []}, "counts": {"incidents": null}, "future": [1]}"""
        val attention = FleetJson.decodeFromString<Attention>(later)
        assertEquals("new_kind", attention.items[0].kind)
        assertNull(attention.counts?.incidents, "a count the collector could not read is null, not zero")
        assertNull(attention.fresh)
    }

    @Test
    fun aRemovedRequiredFieldFails() {
        val broken = """{"items": [], "waiting": {"total": 0, "by_class": [], "jobs": []}}"""
        assertFailsWith<SerializationException> { FleetJson.decodeFromString<Attention>(broken) }
    }

    @Test
    fun everyFixtureIsJSONTheAppCanHold() {
        for (name in Fixtures.names()) {
            try {
                FleetJson.decodeFromString<JsonElement>(Fixtures.text(name))
            } catch (error: Exception) {
                fail("$name: $error")
            }
        }
    }
}
