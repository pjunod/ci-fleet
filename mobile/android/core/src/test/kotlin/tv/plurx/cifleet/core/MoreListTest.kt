package tv.plurx.cifleet.core

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import tv.plurx.cifleet.core.model.*

class MoreListTest {
    @Test
    fun capacity() {
        val view = Fixtures.decode<CapacityView>("capacity")
        assertEquals(10, view.items.size)
        assertEquals(9L, view.totals?.registered)
        assertEquals(6L, view.totals?.onlineRegistrations)
        assertEquals("insufficient_samples", view.burden?.quality)
        val store = assertNotNull(view.items.firstOrNull { it.repo == "acme/api" && it.labels == listOf("ci-nonvoter-store") })
        assertEquals(2L, store.readyJobsUncertain)
        assertEquals("qualify_alternative", store.recommendation?.category)
        assertEquals(false, store.recommendation?.executable)
    }

    @Test
    fun overflow() {
        val status = Fixtures.decode<OverflowStatus>("overflow")
        assertEquals("ok", status.state)
        assertEquals(true, status.live)
        assertEquals(4L, status.age)
        val silent = FleetJson.decodeFromString<OverflowStatus>("""{"state": "missing", "live": false, "age": null}""")
        assertNull(silent.pools, "a scaler that has sent nothing has no pools, not empty ones")
    }

    @Test
    fun theScalersStatusForTheCapacityPanel() {
        val overflow = Fixtures.decode<OverflowStatus>("overflow")
        assertEquals(listOf("ci-nonvoter-heavy-amd64", "ci-nonvoter-compile-amd64"), overflow.pools?.first()?.labels)
        assertEquals(listOf<String?>("busy", "ready"), overflow.vms?.map { it.state })
        assertEquals(360L, overflow.vms?.last()?.idleSince?.let { Fixtures.now() - it.toLong() }, "idle 6 min")
        assertEquals(1200L, overflow.config?.idleLimit)
        assertEquals(400.0, overflow.spend?.ceiling)
        assertEquals("observe", Fixtures.decode<SupervisorView>("supervisor").policy?.mode)
    }

    @Test
    fun pullRequestsTypedFromSnapshot() {
        val snapshot = Fixtures.decode<Snapshot>("snapshot")
        assertEquals(7, snapshot.prs?.size)
        val held = assertNotNull(snapshot.prs?.firstOrNull { it.number == 1340L })
        assertEquals(listOf(0L, 3L), listOf(held.checks?.passed, held.checks?.total))
        assertEquals("attention", held.group)
        assertEquals(listOf<Boolean?>(true, true), snapshot.forge?.repos?.map { it.pullsLoaded })
        val json = """{"hosts": [], "runners": [], "jobs": {"running": [], "waiting": [], "blocked": []}, "pools": [], """ +
            """"prs": [{"repo": "acme/api", "number": 7, "title": "t", "state": "running", "group": "ci", """ +
            """"conflict": null, "checks": {"passed": 1, "total": 3, "failed": 0, "green": false}, """ +
            """"approvals": {"required": 1, "given": null}, "eta": 120, "extra": 1}]}"""
        val typed = FleetJson.decodeFromString<Snapshot>(json)
        val pr = assertNotNull(typed.prs?.firstOrNull())
        assertEquals("acme/api#7", pr.id)
        assertEquals(3L, pr.checks?.total)
        assertNull(pr.conflict)
        assertNull(pr.approvals?.given)
    }

    @Test
    fun lane() {
        val lane = Fixtures.decode<LaneView>("lane")
        assertEquals("off", lane.mode?.mode)
        assertEquals(false, lane.mode?.paused)
        assertEquals("idle", lane.controller?.state)
        assertEquals("no evaluation yet", lane.controller?.explanation)
        assertEquals(0L, lane.kpis?.heavyRuns)
        assertNull(lane.kpis?.runsPerMergedPR)
        assertEquals(24, lane.last24h?.size)
        assertEquals(0, lane.active?.size)
        assertEquals(false, lane.built?.batchExecution)
    }

    @Test
    fun schedulerUnconfigured() {
        val view = Fixtures.decode<SchedulerView>("scheduler")
        assertFalse(view.configured)
        assertNull(view.controller)
    }

    @Test
    fun schedulerConfigured() {
        val json = """{"configured": true, "now": 100, "received": 90, "controller": {"mode": "enabled", """ +
            """"generation": 3, "hosts": [{"name": "h1", "enabled": true, "drain": "none", "health": "reachable", """ +
            """"available": {"vcpus": 8, "memory_mib": 16384, "disk_bytes": 1}, "reserved": null, "valid_until": 120}], """ +
            """"queue_status": {"observed_at": 95, "attempts": [{"state": "waiting", "repo": "r"}]}}}"""
        val view = FleetJson.decodeFromString<SchedulerView>(json)
        val host = assertNotNull(view.controller?.hosts?.firstOrNull())
        assertEquals(16384L, host.available?.memoryMiB)
        assertNull(host.reserved)
        assertEquals("waiting", view.controller?.queueStatus?.attempts?.firstOrNull()?.state)
    }

    @Test
    fun failures() {
        val view = Fixtures.decode<FailuresView>("failures")
        assertEquals(7L, view.days)
        assertEquals(0L, view.total)
        assertEquals(0L, view.bySide?.get("runner"))
        assertEquals(0, view.causes?.size)
        assertEquals(0L, view.pending)
        assertNull(view.oldest)
    }

    @Test
    fun catalog() {
        val view = Fixtures.decode<CatalogView>("catalog")
        assertEquals(0L, view.revision)
        assertEquals("acme/api", view.repo)
        assertEquals("main", view.branch)
        assertEquals(0, view.jobs?.size)
        assertEquals(false, view.editable)
    }

    @Test
    fun operationsFields() {
        val view = Fixtures.decode<OperationsView>("operations")
        assertEquals(false, view.observationStale)
        assertEquals(1795875476L, view.committedAt)
        assertEquals("unknown", view.sources?.get("agent:rack1")?.quality)
    }
}
