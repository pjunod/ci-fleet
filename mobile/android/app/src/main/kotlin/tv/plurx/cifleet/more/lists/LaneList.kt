package tv.plurx.cifleet.more.lists

import androidx.compose.runtime.Composable
import tv.plurx.cifleet.core.model.LaneView
import tv.plurx.cifleet.core.model.Snapshot
import tv.plurx.cifleet.core.state.FeedState
import tv.plurx.cifleet.more.EffortControls
import tv.plurx.cifleet.core.nav.MoreList
import tv.plurx.cifleet.core.text.Format
import tv.plurx.cifleet.shell.collect
import tv.plurx.cifleet.theme.Clock
import tv.plurx.cifleet.theme.EmptyRow
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.Notice
import tv.plurx.cifleet.theme.SectionHeading
import tv.plurx.cifleet.theme.Tone

@Composable
internal fun LaneList() {
    ListFrame(MoreList.lane, needs = { listOf(it.lane, it.snapshot) }) { fleet, clock ->
        val lane = fleet.lane.collect().value
        if (lane != null) {
            ReadLine("Read ${clock.since(lane.now)} ago.")
            lane.error?.let { Notice(Glyph.triangle, "The lane reports an error", it) }
            SectionHeading("Controller")
            val mode = lane.mode
            Fact("Batching", (mode?.mode ?: "–") + (if (mode?.paused == true) " · paused" else ""), mono = false)
            mode?.by?.let { Fact("Set by", it, mono = false) }
            mode?.at?.let { Fact("Set", "${clock.since(it)} ago") }
            Fact("State", lane.controller?.state ?: "–", mono = false)
            lane.controller?.explanation?.let { SideNote(it) }
            if (lane.built?.batchExecution == false) {
                Notice(Glyph.ring, "Requests run solo", lane.built?.why ?: "Batch execution is not built.", Tone.neutral)
            }
            Kpis(lane.kpis)
            Active(lane, clock, fleet.snapshot.collect())
            Last24h(lane.last24h ?: emptyList())
        }
    }
}

@Composable
private fun Kpis(kpis: LaneView.KPIs?) {
    SectionHeading("Last seven days")
    if (kpis != null) {
        Fact("Heavy runs", count(kpis.heavyRuns))
        Fact("Not requested", count(kpis.unrequestedRuns))
        Fact("Passed / landed PRs", "${count(kpis.passedPRs)} / ${count(kpis.landedPRs)}")
        Fact("Runs per merged PR", kpis.runsPerMergedPR?.toString() ?: "–")
        Fact("Shadow runs / solo", "${count(kpis.shadowRuns)} / ${count(kpis.shadowSolo)}")
        Fact("Needs you", count(kpis.needsYou))
    } else {
        EmptyRow("The collector sent no figures.", Glyph.ring, Tone.neutral)
    }
}

@Composable
private fun Active(lane: LaneView, clock: Clock, feed: FeedState<Snapshot>) {
    val active = lane.active ?: emptyList()
    SectionHeading("Active requests", trailing = "${active.size}")
    if (active.isEmpty()) EmptyRow("No lane request is active.")
    for (request in active) {
        ItemRow(
            "#${request.pr ?: 0} ${request.title ?: ""}", Glyph.dot, Tone.blue,
            details = listOf(
                Format.shortRepo(request.repo) + " · " + (request.state ?: "–") + (request.reason?.let { " · $it" } ?: ""),
            ),
            trailing = request.stateAt?.let { clock.since(it) },
        )
        EffortControls(feed.value?.attribution(request.repo, request.pr), feed.freshness)
    }
    val counts = lane.batchCounts
    if (counts != null && counts.isNotEmpty()) {
        for (key in counts.keys.sorted()) Fact("Batches, " + key.replace("_", " "), count(counts[key]))
    }
}

@Composable
private fun Last24h(hours: List<LaneView.Hour>) {
    SectionHeading("Last 24 hours")
    if (hours.isEmpty()) {
        EmptyRow("The collector sent no hourly totals.", Glyph.ring, Tone.neutral)
    } else {
        Fact("Requests", "${hours.sumOf { it.requests ?: 0 }}")
        Fact("Engaged", "${hours.sumOf { it.engaged ?: 0 }}")
        Fact("Saved", "${hours.sumOf { it.saved ?: 0 }}")
    }
}
