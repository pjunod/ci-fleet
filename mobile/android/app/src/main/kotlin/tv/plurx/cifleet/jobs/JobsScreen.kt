package tv.plurx.cifleet.jobs

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilterChip
import androidx.compose.material3.FilterChipDefaults
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import tv.plurx.cifleet.LocalApp
import tv.plurx.cifleet.control.ControlOffer
import tv.plurx.cifleet.control.ControlSpecs
import tv.plurx.cifleet.core.model.Attention
import tv.plurx.cifleet.core.model.FinishedPage
import tv.plurx.cifleet.core.model.Snapshot
import tv.plurx.cifleet.core.nav.Destination
import tv.plurx.cifleet.core.nav.Route
import tv.plurx.cifleet.core.text.Format
import tv.plurx.cifleet.core.text.Span
import tv.plurx.cifleet.more.PullRequestRows
import tv.plurx.cifleet.shell.BarAction
import tv.plurx.cifleet.shell.FleetBar
import tv.plurx.cifleet.shell.ScreenFrame
import tv.plurx.cifleet.shell.SegmentTabs
import tv.plurx.cifleet.shell.collect
import tv.plurx.cifleet.theme.ButtonKind
import tv.plurx.cifleet.theme.Clock
import tv.plurx.cifleet.theme.EmptyRow
import tv.plurx.cifleet.theme.FleetButton
import tv.plurx.cifleet.theme.FleetIcon
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.GlyphMark
import tv.plurx.cifleet.theme.Hairline
import tv.plurx.cifleet.theme.Palette
import tv.plurx.cifleet.theme.PlainRow
import tv.plurx.cifleet.theme.SectionHeading
import tv.plurx.cifleet.theme.Tone
import tv.plurx.cifleet.theme.Type
import tv.plurx.cifleet.theme.mono

private enum class Segment(val title: String) { waiting("Waiting"), running("Running"), done("Done"), prs("PRs") }

/**
 * Jobs (png/AndroidQueue.png): what waits, grouped by whether a person is needed, then what runs,
 * what finished and the pull requests they belong to.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun JobsScreen() {
    val navigator = LocalApp.current.navigator
    val segment = navigator.segment(Destination.jobs)?.let { raw -> Segment.entries.firstOrNull { it.name == raw } } ?: Segment.waiting
    // The class the waiting list is narrowed to; null is all of them.
    var filter by rememberSaveable { mutableStateOf<String?>(null) }
    ScreenFrame(
        bar = { _, _ ->
            FleetBar("Jobs") {
                BarAction(FleetIcon.search, "Search jobs, not built yet")
                BarAction(FleetIcon.overflow, "More, not built yet")
            }
        },
        needs = { listOf(it.snapshot, it.finished) },
        pinned = { fleet, _ ->
            val snapshot = fleet.snapshot.collect().value
            val waiting = fleet.attention.collect().value?.waiting
            fun count(value: Number?) = value?.let { " $it" } ?: ""
            val titles = mapOf(
                Segment.waiting to "Waiting" + count(waiting?.total), Segment.running to "Running" + count(snapshot?.jobs?.running?.size),
                Segment.done to "Done", Segment.prs to "PRs" + count(snapshot?.prs?.size),
            )
            SegmentTabs(Segment.entries, segment, { titles.getValue(it) }, "jobs.tab") { navigator.setSegment(Destination.jobs, it.name) }
            if (segment == Segment.waiting && waiting != null && waiting.total > 0) {
                ClassChips(waiting, filter) { filter = it }
            }
        },
    ) { fleet, clock ->
        val feed = fleet.snapshot.collect()
        val snapshot = feed.value
        val attention = fleet.attention.collect().value
        when (segment) {
            Segment.waiting -> attention?.waiting?.let { WaitingRows(it, attention.items, filter, snapshot, clock.now) }
            Segment.running -> RunningRows(snapshot?.jobs?.running, clock)
            Segment.done -> FinishedRows(fleet.finished.collect().value)
            Segment.prs -> snapshot?.let { PullRequestRows(it, clock, feed.freshness) }
        }
    }
}

/** The mark a class of waiting job carries, as its jobs carry it. */
private fun classGlyph(kind: String, jobs: List<Attention.Job>): Glyph =
    if (kind == "blocked") Glyph.dash else jobs.firstOrNull { it.kind == kind }?.let { Glyph(it.glyph) } ?: Glyph.ring

/** The filter chips: all of them, or one class. Each carries its mark, its word and its count. */
@Composable
private fun ClassChips(waiting: Attention.Waiting, filter: String?, choose: (String?) -> Unit) {
    @Composable
    fun chip(selected: Boolean, label: String, tag: String, glyph: Glyph?, tone: Tone, onClick: () -> Unit) {
        FilterChip(
            selected = selected,
            onClick = onClick,
            label = { Text(label, style = Type.button, color = if (selected) Palette.text else Palette.secondary) },
            modifier = Modifier.height(32.dp).testTag("jobs.chip.$tag"),
            leadingIcon = glyph?.let { { GlyphMark(it, tone, 10.dp) } },
            shape = RoundedCornerShape(8.dp),
            colors = FilterChipDefaults.filterChipColors(containerColor = Palette.canvas, selectedContainerColor = Palette.selected),
            border = if (selected) null else BorderStroke(1.dp, Palette.outline),
        )
    }
    Row(
        Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()).padding(horizontal = 16.dp, vertical = 12.dp),
        horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically,
    ) {
        chip(filter == null, "All", "all", null, Tone.neutral) { choose(null) }
        for (entry in waiting.byClass) {
            chip(
                filter == entry.kind, "${entry.label.replaceFirstChar(Char::uppercase)} ${entry.count}", entry.kind,
                classGlyph(entry.kind, waiting.jobs), Tone(entry.tone),
            ) { choose(if (filter == entry.kind) null else entry.kind) }
        }
    }
}

@Composable
private fun WaitingRows(waiting: Attention.Waiting, items: List<Attention.Item>, filter: String?, snapshot: Snapshot?, now: Long?) {
    val navigator = LocalApp.current.navigator
    if (waiting.total == 0L) {
        EmptyRow("No job is waiting.")
        return
    }
    val shown = waiting.jobs.filter { filter == null || it.kind == filter }
    val stuck = shown.filter { it.needsPerson == true }
    val rest = shown.filter { it.needsPerson != true }
    // An attention item that holds any of these jobs is their cause.
    val causes = items.filter { item -> stuck.any { (item.jobIDs ?: emptyList()).contains(it.jobID) } }
    fun jobs(count: Int) = "$count ${if (count == 1) "job" else "jobs"}"
    if (stuck.isNotEmpty()) {
        SectionHeading(
            "Needs a person",
            jobs(stuck.size) + if (causes.isEmpty()) "" else " · ${causes.size} ${if (causes.size == 1) "cause" else "causes"}",
            top = 8.dp,
        )
        stuck.forEach { JobRow(it, now) }
        for (cause in causes) {
            Row(
                Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()).padding(start = 16.dp, end = 16.dp, top = 10.dp, bottom = 12.dp),
                horizontalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                FleetButton("Open incident", { navigator.push(Route.Incident(cause.id)) }, kind = ButtonKind.tonal, height = 40.dp)
                cause.control?.let { control ->
                    ControlOffer(control.title ?: control.action, icon = FleetIcon.play, kind = ButtonKind.outline, height = 40.dp) {
                        ControlSpecs.offered(control, snapshot, it)
                    }
                }
            }
            Hairline()
        }
    }
    if (rest.isNotEmpty()) {
        SectionHeading("Will clear on its own", jobs(rest.size), top = if (stuck.isEmpty()) 8.dp else 18.dp)
        rest.forEach { JobRow(it, now) }
    }
    if (shown.isEmpty()) EmptyRow("No waiting job is of this class.", Glyph.ring, Tone.neutral)
    if (waiting.truncated == true) {
        EmptyRow("The first ${waiting.jobs.size} of ${waiting.total} are shown.", Glyph.ring, Tone.neutral)
    }
}

@Composable
private fun RunningRows(jobs: List<Snapshot.Job>?, clock: Clock) {
    SectionHeading("Running", jobs?.let { "${it.size}" }, top = 8.dp)
    if (jobs != null && jobs.isEmpty()) EmptyRow("No job is running.", Glyph.ring, Tone.neutral)
    for (job in jobs ?: emptyList()) {
        PlainRow(
            Glyph.dot, Tone.blue, Modifier.semantics(mergeDescendants = true) {}, minHeight = 64.dp,
            trailing = { Text(clock.since(job.started), Modifier.padding(top = 2.dp), style = Type.detail.mono) },
        ) {
            Text(job.name, style = Type.rowTitle.mono.copy(fontWeight = FontWeight.Normal), maxLines = 1, overflow = TextOverflow.Ellipsis)
            Text(
                listOf(listOfNotNull(job.repo, job.pr).joinToString(" "), job.runner ?: "", job.p50?.let { "p50 ${Span.text(it)}" } ?: "")
                    .filter(String::isNotEmpty).joinToString(" · "),
                style = Type.detail,
            )
        }
    }
}

@Composable
private fun FinishedRows(page: FinishedPage?) {
    if (page == null) return
    SectionHeading("Finished", page.since?.let { "since ${Format.clock(it)}" }, top = 8.dp)
    if (page.items.isEmpty()) EmptyRow("No job finished in this window.", Glyph.ring, Tone.neutral)
    for (item in page.items) {
        val passed = item.status == "success"
        val started = item.started
        val stopped = item.stopped
        PlainRow(
            if (passed) Glyph.check else Glyph.diamond, if (passed) Tone.blue else Tone.orange,
            Modifier.semantics(mergeDescendants = true) {}, minHeight = 64.dp,
            trailing = {
                if (started != null && stopped != null) Text(Span.text(stopped - started), Modifier.padding(top = 2.dp), style = Type.detail.mono)
            },
        ) {
            Text(item.name ?: "job ${item.taskID}", style = Type.rowTitle.mono.copy(fontWeight = FontWeight.Normal), maxLines = 1, overflow = TextOverflow.Ellipsis)
            Text(listOf(item.repo ?: "", item.runner ?: "", item.status ?: "").filter(String::isNotEmpty).joinToString(" · "), style = Type.detail)
        }
    }
}
