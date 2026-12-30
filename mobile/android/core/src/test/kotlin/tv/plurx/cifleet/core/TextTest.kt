package tv.plurx.cifleet.core

import java.util.TimeZone
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNull
import tv.plurx.cifleet.core.model.Holder
import tv.plurx.cifleet.core.text.Format
import tv.plurx.cifleet.core.text.InlineCode
import tv.plurx.cifleet.core.text.Span

class TextTest {
    @Test
    fun spansMatchTheCollectors() {
        assertEquals(
            listOf("4 s", "2 min", "14 min", "1 h 12 min", "2 h"),
            listOf(4L, 132L, 840L, 4320L, 7200L).map { Span.text(it) },
        )
        assertEquals("2 min 12 s", Span.text(132, precise = true))
        assertEquals("0 s", Span.text(-3))
    }

    @Test
    fun backticksMarkIdentifiers() {
        val line = InlineCode("3 jobs. `store-01` on rack1")
        assertEquals(
            listOf(
                InlineCode.Segment("3 jobs. "),
                InlineCode.Segment("store-01", isCode = true),
                InlineCode.Segment(" on rack1"),
            ),
            line.segments,
        )
        assertEquals("3 jobs. store-01 on rack1", line.plain)
        assertEquals(listOf(InlineCode.Segment("an odd ` stays text")), InlineCode("an odd ` stays text").segments)
        assertEquals(
            listOf(InlineCode.Segment("a", isCode = true), InlineCode.Segment("b", isCode = true)),
            InlineCode("`a``b`").segments,
        )
    }

    // FormatTests.testQuantitiesReadAsTheRenderingsWriteThem (ReadScreenTests.swift).
    @Test
    fun quantitiesReadAsTheRenderingsWriteThem() {
        assertEquals(
            listOf("64 GiB", "6.8 GiB", "12"),
            listOf(Format.gib(64L shl 30), Format.gib(7_301_444_404), Format.gib(12L shl 30, unit = false)),
        )
        assertEquals("mem=32G cpu=8", Format.need(memoryMiB = 32768, cpus = 8))
        assertEquals("mem=2G", Format.need(memoryMiB = 2048, cpus = 0))
        // As on iOS (StateTests): MiB are worded by dividing, so a number no byte count holds is still said.
        assertEquals("32 GiB", Format.gibMiB(32768))
        assertEquals(Format.gib(6963L * 1_048_576), Format.gibMiB(6963))
        assertEquals("9007199254740992 GiB", Format.gibMiB(Long.MAX_VALUE))
        assertEquals("9223372036854775807%", Format.percent(Long.MAX_VALUE, of = 1))
        assertNull(Format.percent(1, of = null))
        assertNull(Format.percent(1, of = 0))
        val utc = TimeZone.getTimeZone("UTC")
        assertEquals(
            listOf("14:15", "14:15:20"),
            listOf(Format.clock(1_795_875_320, zone = utc), Format.clock(1_795_875_320, seconds = true, zone = utc)),
        )
        assertEquals("c-81d2", Format.shortClaim("81d2e08137f33a08"))
        assertEquals("a-52c9b7", Format.shortAction("52c9b76ae2e1"))
        assertEquals(
            "claude · 7f3a91c2",
            Format.holder(Holder(login = "p", harness = "claude", session = "7f3a91c2-claude-session", effort = null)),
        )
        assertEquals("unknown holder", Format.holder(null))
        // A device's session names what it is first; its eight characters follow that word.
        assertEquals("human · android-301a18d9", Format.holder(Holder(login = "p", harness = "human", session = "android-301a18d9", effort = null)))
        assertEquals("ios-0a1b2c3d", Format.shortSession("ios-0a1b2c3d"))
        assertEquals("41b0e7d2", Format.shortSession("41b0e7d2-codex-thread"))
        assertEquals("deadbeef", Format.shortSession("deadbeef-cafe"), "an ID that happens to be all letters is still an ID")
        assertEquals("a-", Format.shortSession("a-"))
        assertEquals("general · incus", Format.pool(labels = listOf("general", "incus", "self-hosted")))
        assertEquals("api", Format.shortRepo("acme/api"))
    }
}
