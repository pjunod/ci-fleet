package tv.plurx.cifleet.core

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import tv.plurx.cifleet.core.model.*
import tv.plurx.cifleet.core.nav.*

/**
 * What the iPad screens derive on the device: the sidebar's places, the capacity matrix and the
 * per-host utilisation bars, from the contract fixtures.
 */
class PadTest {
    @Test
    fun everyPlaceIsADestinationOrOneOfMoresLists() {
        assertEquals(Place.primary + Place.more, Place.entries.toList())
        for (place in Place.entries) {
            assertEquals(place, Place.of(place.link.destination, place.link.path), place.raw)
        }
        assertEquals(Place.entries.mapNotNull { it.list }.toSet(), MoreList.entries.toSet(), "every list has a place")
        assertNull(Place.of(Destination.more, emptyList()), "More's root is the account, not a place")
        // A link pushed further still belongs to its place.
        assertEquals(Place.fleet, Place.of(Destination.fleet, listOf(Route.Host("host2"), Route.Action("a"))))
        assertEquals(Place.capacity, Deeplink.parse("more/capacity")?.let { Place.of(it.destination, it.path) })
        val counts = Fixtures.decode<Attention>("attention").counts
        assertEquals(
            listOf(3L, null, null, 7L, null, null, 2L, 1L, null, null, null, null),
            Place.entries.map { it.count(counts) },
            "Now 3, Jobs 7, Operations 2, Coordination 1",
        )
    }

    private fun matrix(capacity: String = "capacity"): CapacityMatrix =
        CapacityMatrix(
            snapshot = Fixtures.decode<Snapshot>("snapshot"),
            overflow = Fixtures.decode<OverflowStatus>("overflow"),
            capacity = Fixtures.decode<CapacityView>(capacity),
        )

    @Test
    fun theMatrixReadsEachLaneOnEachHost() {
        val matrix = matrix()
        assertEquals(listOf("host1", "host2", "host3", "rack1", "ws1", "AWS"), matrix.columns.map { it.title }, "by name, the scaler's last")
        assertEquals(
            listOf("ci-nonvoter-heavy-amd64", "general · incus", "ci-nonvoter-compile-amd64", "ci-nonvoter-store", "high-cpu"),
            matrix.rows.map { it.id },
            "most runners first, then by name",
        )
        fun cell(lane: String, host: String): String? =
            matrix.rows.firstOrNull { it.id == lane }?.cells?.get(host)?.let { "${it.text} ${it.state.raw}" }
        assertEquals("2/2 busy", cell("general · incus", "host1"))
        assertEquals("0/1 drained", cell("general · incus", "host2"))
        assertNull(cell("general · incus", "host3"), "a host that offers the lane nothing has no cell")
        assertEquals("1/1 drainRequested", cell("ci-nonvoter-heavy-amd64", "host2"), "draining, and still busy")
        assertEquals("1/1 busy", cell("ci-nonvoter-heavy-amd64", "host3"))
        assertEquals("0/1 idle", cell("ci-nonvoter-compile-amd64", "host2"))
        assertEquals("0/1 offline", cell("ci-nonvoter-store", "rack1"))
        assertEquals("? notObserved", cell("high-cpu", "ws1"), "a silent host's forge-derived 0 is not shown as idle")
        // The scaler's pool carries the heavy and compile labels: one of its two VMs is busy, of four it may run.
        assertEquals("1/4 busy", cell("ci-nonvoter-heavy-amd64", "aws"))
        assertEquals("1/4 busy", cell("ci-nonvoter-compile-amd64", "aws"))
        assertNull(cell("general · incus", "aws"))
        assertEquals(
            CapacityMatrix.Independence.Unknown,
            matrix.rows.firstOrNull { it.id == "ci-nonvoter-store" }?.independence,
            "the morning's collector cannot name the host behind store-01",
        )
    }

    @Test
    fun independentHostsComeFromCapacityWhereItKnowsThem() {
        val store = assertNotNull(matrix("recovery-capacity").rows.firstOrNull { it.id == "ci-nonvoter-store" })
        assertEquals(CapacityMatrix.Independence.Partly(online = 0, known = 1), store.independence, "hangs on one host, and it is offline")
    }

    @Test
    fun aStaleStatusFromTheScalerLeavesItsColumnEmpty() {
        val overflow = Fixtures.decode<OverflowStatus>("overflow").copy(live = false)
        val matrix = CapacityMatrix(Fixtures.decode<Snapshot>("snapshot"), overflow, null)
        assertNull(matrix.rows.firstOrNull { it.id == "ci-nonvoter-heavy-amd64" }?.cells?.get("aws"))
        assertNull(matrix.rows.firstOrNull()?.independence)
    }

    @Test
    fun utilisationIsTwentyFourHoursEndingNow() {
        val capacity = Fixtures.decode<CapacityView>("capacity")
        val now = Fixtures.now()
        val host1 = assertNotNull(capacity.utilisation("host1", now))
        assertEquals(24, host1.hours.size)
        assertEquals(now - now % 3600 - 23 * 3600, host1.from)
        assertEquals(listOf<Double?>(0.0, 0.25, 1.0), host1.hours.takeLast(3))
        assertEquals(listOf(false, false, true), host1.full.takeLast(3))
        assertEquals(1, host1.hoursAtCapacity)
        assertNull(host1.hours[0], "nothing was sampled a day ago")
        val rack1 = assertNotNull(capacity.utilisation("rack1", now))
        assertNull(rack1.hours[23], "its only runner offered no slot this hour")
        assertEquals(0, rack1.hoursAtCapacity, "an hour with no slot is not an hour at capacity")
        assertNull(capacity.utilisation("nowhere", now))
    }

    @Test
    fun theScalersStatusForTheCapacityPanel() {
        val overflow = Fixtures.decode<OverflowStatus>("overflow")
        assertEquals(listOf("ci-nonvoter-heavy-amd64", "ci-nonvoter-compile-amd64"), overflow.pools?.firstOrNull()?.labels)
        assertEquals(listOf<String?>("busy", "ready"), overflow.vms?.map { it.state })
        assertEquals(360L, overflow.vms?.lastOrNull()?.idleSince?.let { Fixtures.now() - it.toLong() }, "idle 6 min")
        assertEquals(1200L, overflow.config?.idleLimit)
        assertEquals(400.0, overflow.spend?.ceiling)
        assertEquals("observe", Fixtures.decode<SupervisorView>("supervisor").policy?.mode)
    }
}
