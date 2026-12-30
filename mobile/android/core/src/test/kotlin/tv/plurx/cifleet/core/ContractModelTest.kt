package tv.plurx.cifleet.core

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import tv.plurx.cifleet.core.model.*

class ContractModelTest {
    @Test
    fun snapshot() {
        val snapshot = Fixtures.decode<Snapshot>("snapshot")
        assertEquals(9L, snapshot.counts?.registered)
        assertEquals(6L, snapshot.counts?.waiting)
        assertEquals(true, snapshot.fresh)
        assertEquals(846L, snapshot.oldestWait)
        assertEquals(3L, snapshot.classes?.get("offline_only"))
        val runner = assertNotNull(snapshot.runners.firstOrNull { it.name == "runner 60" })
        assertEquals(true, runner.draining)
        assertEquals(true, runner.paused)
        val waiting = assertNotNull(snapshot.jobs.waiting.firstOrNull { it.name == "store-integration" })
        assertEquals("offline_only", waiting.kind)
        assertEquals("#1340", waiting.pr)
        assertEquals(5, snapshot.jobs.running.size)
        assertEquals(listOf("merge-gate"), snapshot.jobs.blocked.map { it.name })
        assertEquals(6, snapshot.hosts.size)
        assertEquals(5, snapshot.pools.size)
        assertEquals(5, snapshot.drift?.size)
        assertEquals("guest", snapshot.agents?.get("api-heavy-60")?.role)
        assertEquals("ok", snapshot.overflow?.state)
    }

    @Test
    fun snapshotIgnoresUnknownKeysAndMissingOptionalFields() {
        val json = """{"hosts": [], "runners": [{"id": 1, "name": "r", "future": {"a": 1}}], """ +
            """"jobs": {"running": [], "waiting": [], "blocked": []}, "pools": [], "brand_new": [1, 2]}"""
        val snapshot = FleetJson.decodeFromString<Snapshot>(json)
        assertEquals(listOf("r"), snapshot.runners.map { it.name })
        assertNull(snapshot.runners[0].draining)
        assertNull(snapshot.counts)
        assertNull(snapshot.overflow)
    }

    @Test
    fun operations() {
        val view = Fixtures.decode<OperationsView>("operations")
        assertEquals(3, view.incidents.size)
        assertEquals(2, view.incidents.count { it.kind == "pool_offline" })
        assertEquals(1, view.incidents.count { it.kind == "agent_silent" })
        assertEquals(3L, view.counts?.openIncidents)
        assertEquals(19L, view.sourcesTotal)
        assertEquals("ok", view.sources?.get("forge:poll")?.status)
        assertEquals(2L, view.aggregates?.actions?.firstOrNull { it.state == "agent_reported" }?.count)
    }

    @Test
    fun incidents() {
        val page = Fixtures.decode<IncidentsPage>("incidents")
        assertEquals(listOf("pool_offline", "agent_silent", "pool_offline"), page.incidents.map { it.kind })
        assertEquals(false, page.truncated)
        assertNull(page.nextAfter)
        assertEquals("open", page.incidents[0].lifecycle)
    }

    @Test
    fun incidentDetail() {
        val detail = Fixtures.decode<IncidentDetail>("incident")
        assertEquals("121f7305e164f98215c0e0b73abb1e85", detail.incident.incidentID)
        assertEquals("pool_offline", detail.incident.kind)
        assertEquals(0, detail.actions?.size)
        assertEquals("/api/journal?incident_id=121f7305e164f98215c0e0b73abb1e85", detail.journalURL)
        assertEquals(2L, detail.incident.impact["ready_jobs"].long)
    }

    @Test
    fun action() {
        val detail = Fixtures.decode<ActionDetail>("action")
        assertEquals("agent_reported", detail.action.state)
        assertEquals("drain", detail.action.action)
        assertEquals("sam", detail.action.actor)
        assertEquals("runner 60", detail.action.target["target"].string)
        assertEquals("unverified", detail.action.verification["level"].string)
    }

    @Test
    fun journal() {
        val page = Fixtures.decode<JournalPage>("journal-action")
        assertEquals(listOf(20L, 19L, 18L, 17L), page.events.map { it.seq })
        assertEquals("agent_result_observed", page.events.firstOrNull()?.kind)
        assertEquals("control_request_observed", page.events.lastOrNull()?.kind)
        assertEquals(false, page.truncated)
    }

    @Test
    fun claims() {
        val view = Fixtures.decode<ClaimsView>("claims")
        val claim = assertNotNull(view.active.firstOrNull())
        assertEquals("host", claim.kind)
        assertEquals(listOf("host:host2"), claim.resources)
        assertEquals("claude", claim.holder?.harness)
        assertEquals("release build", claim.purpose)
        assertEquals(32768L, claim.need?.memoryMiB)
    }

    @Test
    fun intents() {
        val view = Fixtures.decode<ClaimsView>("intents")
        assertEquals(0, view.active.size)
        assertEquals(0, view.ended?.size)
    }

    @Test
    fun brief() {
        val brief = Fixtures.decode<Brief>("brief")
        assertEquals(listOf("host1", "host2", "host3", "rack1", "ws1"), brief.hosts.map { it.host })
        assertEquals(6L, brief.waitingTotal)
        assertEquals("claude", brief.claims?.firstOrNull()?.holder?.harness)
        assertEquals("held", brief.controller?.role?.state)
        assertEquals(1L, brief.controller?.inbox?.pending)
        assertEquals(32L, brief.hosts.firstOrNull { it.host == "rack1" }?.cpus)
    }

    @Test
    fun controller() {
        val view = Fixtures.decode<ControllerView>("controller")
        assertEquals("held", view.role.state)
        assertEquals("7f3a91c2-claude-session", view.role.holder?.session)
        assertEquals(1L, view.role.epoch)
        assertEquals(900L, view.role.timeout)
        assertEquals(2L, view.inbox?.latestSeq)
    }

    @Test
    fun controllerInbox() {
        val inbox = Fixtures.decode<ControllerInbox>("controller-inbox")
        val pending = inbox.open.filter { it.state == "pending" }
        assertEquals(1, pending.size)
        assertEquals("intent", pending[0].kind)
        assertEquals(1, pending[0].conflicts?.size)
        assertEquals("codex", pending[0].requester?.harness)
        assertEquals("controller", inbox.open.firstOrNull { it.state == "queued" }?.decidedBy?.role)
    }

    @Test
    fun request() {
        val detail = Fixtures.decode<RequestDetail>("request")
        assertEquals("3f9c12abea602675de5e3a9f64cec5fe", detail.request.id)
        assertEquals("kernel update and reboot", detail.request.summary)
        assertEquals("pending", detail.request.state)
        assertEquals(listOf("host:host2"), detail.request.resources)
        assertNull(detail.request.decidedBy)
        assertEquals("sam", detail.request.conflicts?.firstOrNull()?.holder?.login)
    }
}
