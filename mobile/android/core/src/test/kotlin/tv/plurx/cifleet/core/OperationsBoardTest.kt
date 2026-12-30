package tv.plurx.cifleet.core

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNull
import tv.plurx.cifleet.core.model.ActionsPage
import tv.plurx.cifleet.core.model.Attention
import tv.plurx.cifleet.core.model.OperationsBoard
import tv.plurx.cifleet.core.model.OperationsView
import tv.plurx.cifleet.core.model.RecoveryResources
import tv.plurx.cifleet.core.model.Snapshot
import tv.plurx.cifleet.core.model.title

/** The tablet's Operations list (png/AndroidTabletOps.png), from the recovery morning's fixtures. */
class OperationsBoardTest {
    private val now = Fixtures.now()
    private val operations = Fixtures.decode<OperationsView>("recovery-operations")
    private val attention = Fixtures.decode<Attention>("recovery-attention")
    private val snapshot = Fixtures.decode<Snapshot>("snapshot")

    @Test
    fun theIncidentsThatNeedAPersonThenTheOnesWorthALook() {
        val board = OperationsBoard(operations, attention, snapshot)
        assertEquals(
            listOf("Offline pool · ci-nonvoter-store · 3 jobs · 14 min · rack1", "Agent silence · ws1 · server receive age 2 min 12 s"),
            board.needsPerson.map { "${it.name} · ${it.subject} · ${it.detail(now)}" },
        )
        assertEquals(listOf("diamond orange", "triangle orange"), board.needsPerson.map { "${it.glyph} ${it.tone}" })
        // One row for the pool across its two repositories; the lane's single host is the other open incident.
        assertEquals(
            listOf("Single physical host · ci-nonvoter-store · only rack1 is eligible · 2 jobs now"),
            board.worthALook.map { "${it.name} · ${it.subject} · ${it.detail(now)}" },
        )
        assertEquals(attention.counts?.incidentsOther, board.worthALook.size.toLong())
        assertEquals(
            "An empty, stale or incomplete page is not a healthy-fleet verdict. ws1 is not reporting, so its rows may be missing.",
            board.caveat,
        )
    }

    @Test
    fun byAgeWhenNotByJobsAndNothingIsInventedWithoutTheAttentionView() {
        val board = OperationsBoard(operations, attention, snapshot, byJobs = false)
        assertEquals(listOf("Offline pool", "Agent silence"), board.needsPerson.map { it.name }, "the pool went offline first")
        val alone = OperationsBoard(operations, null, null)
        assertEquals(0, alone.needsPerson.size)
        assertEquals(operations.incidents.size, alone.worthALook.size, "every open incident is still listed")
        assertNull(alone.caveat, "coverage is complete and no source is known silent")
        assertEquals("2 jobs · –", alone.worthALook.first { it.name == "Offline pool" }.detail(null), "no clock, no age; no snapshot, no host")
    }

    @Test
    fun recentActionsAreTheControlsOfTheLastDay() {
        val actions = Fixtures.decode<ActionsPage>("recovery-actions").actions
        val recent = OperationsBoard.recent(actions, now)
        assertEquals(listOf("Start VM api-store-01", "Drain runner 60", "Drain g-03"), recent.map { it.title })
        assertEquals(listOf("owner_reported", "agent_reported", "agent_reported"), recent.map { it.state })
        assertEquals(listOf("Start VM api-store-01"), OperationsBoard.recent(actions, now, window = 120).map { it.title })
        assertEquals(6, Fixtures.decode<ActionsPage>("actions").actions.size)
        assertEquals(0, Fixtures.decode<RecoveryResources>("recovery-resources").resources.size)
    }
}
