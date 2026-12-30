package tv.plurx.cifleet.operations

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilterChip
import androidx.compose.material3.FilterChipDefaults
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.selected
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.withStyle
import androidx.compose.ui.unit.dp
import tv.plurx.cifleet.core.control.ActionPhase
import tv.plurx.cifleet.core.model.Action
import tv.plurx.cifleet.core.model.Attention
import tv.plurx.cifleet.core.model.JournalEvent
import tv.plurx.cifleet.core.model.OperationsBoard
import tv.plurx.cifleet.core.model.RecoveryResources
import tv.plurx.cifleet.core.model.Snapshot
import tv.plurx.cifleet.core.model.get
import tv.plurx.cifleet.core.model.string
import tv.plurx.cifleet.core.model.title
import tv.plurx.cifleet.core.nav.Route
import tv.plurx.cifleet.core.state.Fleet
import tv.plurx.cifleet.core.text.Format
import tv.plurx.cifleet.shell.BarAction
import tv.plurx.cifleet.shell.FleetBar
import tv.plurx.cifleet.shell.LocalPane
import tv.plurx.cifleet.shell.ScreenFrame
import tv.plurx.cifleet.shell.SegmentTabs
import tv.plurx.cifleet.shell.Watch
import tv.plurx.cifleet.shell.collect
import tv.plurx.cifleet.theme.Clock
import tv.plurx.cifleet.theme.EmptyRow
import tv.plurx.cifleet.theme.FleetIcon
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.GlyphMark
import tv.plurx.cifleet.theme.Hairline
import tv.plurx.cifleet.theme.Palette
import tv.plurx.cifleet.theme.RowMark
import tv.plurx.cifleet.theme.SectionHeading
import tv.plurx.cifleet.theme.Tone
import tv.plurx.cifleet.theme.Type
import tv.plurx.cifleet.theme.mono

private enum class Segment { incidents, journal, guarded }

/**
 * Operations as the tablet's list (png/AndroidTabletOps.png): the incidents that need a person,
 * the ones worth a look, and the controls lately sent, each opening beside the list. Its tabs are
 * the incidents, the journal of everything recorded and the guarded recoveries registered here.
 *
 * It is the list side of a list-detail pane, so it reads [LocalPane] for what is open and for how
 * to open a row. A phone lists Operations under More (more/lists/OperationsList.kt).
 */
@Composable
fun OperationsPane() {
    val pane = LocalPane.current
    var segment by rememberSaveable { mutableStateOf(Segment.incidents) }
    var byJobs by rememberSaveable { mutableStateOf(true) }
    ScreenFrame(
        bar = { fleet, clock ->
            val attention = fleet?.attention?.collect()?.value
            val sources = attention?.sources
            val line = listOfNotNull(
                fleet?.operations?.collect()?.value?.let { "Committed ${clock.since(it.committedAt)} ago" },
                sources?.reporting?.let { reporting -> sources.expected?.let { "sources $reporting of $it" } },
            ).joinToString(" · ")
            FleetBar("Operations", line.ifEmpty { null }) {
                // Filtering beyond the chips arrives with the lists it acts on.
                BarAction(FleetIcon.filter, "Filter, not built yet")
            }
        },
        needs = { listOf(it.operations, it.snapshot, it.actions) },
        pinned = { fleet, _ ->
            val open = fleet.attention.collect().value?.counts?.incidents
            SegmentTabs(
                Segment.entries, segment,
                { if (it == Segment.incidents) "Incidents" + (open?.let { count -> " $count" } ?: "") else it.name.replaceFirstChar(Char::uppercase) },
                "operations.tab",
            ) { segment = it }
            if (segment == Segment.incidents) OrderChips(byJobs, { byJobs = !byJobs }) { segment = Segment.journal }
        },
    ) { fleet, clock ->
        when (segment) {
            Segment.incidents -> Incidents(fleet, clock, byJobs)
            Segment.journal -> JournalRows(fleet, clock)
            Segment.guarded -> GuardedRows(fleet)
        }
    }
    // With nothing chosen the first incident is shown: the detail is never an empty pane.
    val first = pane?.takeIf { it.chosen == null }?.let { board(byJobs)?.let { board -> (board.needsPerson + board.worthALook).firstOrNull() } }
    LaunchedEffect(first?.incidentID) { first?.let { pane?.open?.invoke(Route.Incident(it.incidentID)) } }
}

@Composable
private fun board(byJobs: Boolean): OperationsBoard? {
    val fleet = tv.plurx.cifleet.LocalApp.current.session?.fleet ?: return null
    val operations = fleet.operations.collect().value ?: return null
    return OperationsBoard(operations, fleet.attention.collect().value, fleet.snapshot.collect().value, byJobs)
}

/**
 * How the incidents are ordered, and the way to everything recorded: by the jobs each holds, or
 * oldest first; "All history" is the journal, where closed incidents' events are kept too.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun OrderChips(byJobs: Boolean, toggle: () -> Unit, history: () -> Unit) {
    @Composable
    fun chip(selected: Boolean, label: String, tag: String, onClick: () -> Unit) {
        FilterChip(
            selected = selected, onClick = onClick,
            label = { Text(label, style = Type.button, color = if (selected) Palette.text else Palette.secondary) },
            modifier = Modifier.height(32.dp).testTag("operations.chip.$tag"),
            shape = RoundedCornerShape(8.dp),
            colors = FilterChipDefaults.filterChipColors(containerColor = Palette.canvas, selectedContainerColor = Palette.selected),
            border = if (selected) null else BorderStroke(1.dp, Palette.outline),
        )
    }
    Row(
        Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()).padding(horizontal = 16.dp, vertical = 12.dp),
        horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically,
    ) {
        chip(byJobs, "Ordered by jobs affected", "jobs", toggle)
        chip(false, "All history", "history", history)
    }
}

@Composable
private fun Incidents(fleet: Fleet, clock: Clock, byJobs: Boolean) {
    val pane = LocalPane.current
    val board = board(byJobs)
    if (board == null) {
        if (fleet.operations.collect().freshness.missed > 0) EmptyRow("Operations could not be read.", Glyph.triangle, Tone.orange)
        return
    }
    val chosen = (pane?.chosen as? Route.Incident)?.id
    Hairline()
    if (board.needsPerson.isEmpty() && board.worthALook.isEmpty()) EmptyRow("No incident is open.")
    for (row in board.needsPerson) BoardRow(row, clock, row.incidentID == chosen) { pane?.open?.invoke(Route.Incident(row.incidentID)) }
    if (board.worthALook.isNotEmpty()) {
        SectionHeading("Also worth a look", "${board.worthALook.size}", top = 16.dp)
        for (row in board.worthALook) BoardRow(row, clock, row.incidentID == chosen) { pane?.open?.invoke(Route.Incident(row.incidentID)) }
    }
    board.caveat?.let { caveat ->
        Row(
            Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 12.dp).testTag("operations.caveat"),
            horizontalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            GlyphMark(Glyph.triangle, Tone.orange, 12.dp, Modifier.padding(top = 3.dp))
            Text(caveat, style = Type.detail)
        }
        Hairline()
    }
    RecentActions(fleet, clock)
}

/** "◆ Offline pool · ci-nonvoter-store" over what it holds; the open one is picked out. */
@Composable
private fun BoardRow(row: OperationsBoard.Row, clock: Clock, chosen: Boolean, onClick: () -> Unit) {
    Column(
        Modifier.fillMaxWidth().background(if (chosen) Palette.tonal.copy(alpha = 0.6f) else Color.Transparent)
            .clickable(role = Role.Tab, onClick = onClick).testTag("operations.incident.${row.incidentID}")
            .semantics(mergeDescendants = true) { selected = chosen },
    ) {
        Row(Modifier.fillMaxWidth().heightIn(min = 67.dp).padding(horizontal = 16.dp, vertical = 12.dp), horizontalArrangement = Arrangement.spacedBy(12.dp)) {
            RowMark(Glyph(row.glyph), Tone(row.tone))
            Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                Text(
                    buildAnnotatedString {
                        append(row.name)
                        if (row.subject.isNotEmpty()) {
                            append(" · ")
                            withStyle(SpanStyle(fontFamily = FontFamily.Monospace, fontWeight = FontWeight.Normal)) { append(row.subject) }
                        }
                    },
                    style = Type.rowTitle,
                )
                Text(row.detail(clock.now), style = Type.detail)
            }
        }
        Hairline()
    }
}

/** The controls sent in the last day, newest first; each opens its own screen beside the list. */
@Composable
private fun RecentActions(fleet: Fleet, clock: Clock) {
    val pane = LocalPane.current
    val feed = fleet.actions.collect()
    SectionHeading("Recent actions", "24 h")
    val page = feed.value
    if (page == null) {
        // An older collector lists no actions: said, not shown as "none".
        EmptyRow(
            if (feed.freshness.missed > 0) "This collector does not list its actions." else "Reading the actions.",
            Glyph.ring, Tone.neutral,
        )
        return
    }
    val recent = OperationsBoard.recent(page.actions, clock.now)
    if (recent.isEmpty()) EmptyRow("No control was sent in the last 24 h.", Glyph.ring, Tone.neutral)
    val snapshot = fleet.snapshot.collect().value
    val flights = fleet.attention.collect().value?.inFlight ?: emptyList()
    val chosen = (pane?.chosen as? Route.Action)?.id
    for (action in recent) {
        ActionRow(action, snapshot, flights.firstOrNull { it.actionID == action.actionID }, action.actionID == chosen) {
            pane?.open?.invoke(Route.Action(action.actionID))
        }
    }
    if (page.truncated == true) EmptyRow("Only the newest actions are listed.", Glyph.ring, Tone.neutral)
}

@Composable
private fun ActionRow(action: Action, snapshot: Snapshot?, flight: Attention.InFlight?, chosen: Boolean, onClick: () -> Unit) {
    // A tick only for an outcome something confirmed; a receipt is still a dashed ring.
    val phase = ActionPhase(action, snapshot?.runners?.firstOrNull { it.name == action.target["target"].string })
    val glyph = if (phase == ActionPhase.confirmed) Glyph.check else if (phase.isOpen) Glyph.dashedRing else Glyph.dash
    val tone = if (phase == ActionPhase.confirmed) Tone.blue else if (phase.isOpen) Tone.violet else Tone.neutral
    Column(
        Modifier.fillMaxWidth().background(if (chosen) Palette.tonal.copy(alpha = 0.6f) else Color.Transparent)
            .clickable(role = Role.Tab, onClick = onClick).testTag("operations.action.${action.actionID}")
            .semantics(mergeDescendants = true) { selected = chosen },
    ) {
        Row(
            Modifier.fillMaxWidth().heightIn(min = 59.dp).padding(horizontal = 16.dp, vertical = 10.dp),
            horizontalArrangement = Arrangement.spacedBy(12.dp), verticalAlignment = Alignment.CenterVertically,
        ) {
            RowMark(glyph, tone, top = 0.dp)
            Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                Text(flight?.title ?: action.title, style = Type.rowTitle)
                Text(
                    // The journal's own state; "confirmed" only where the collector saw the outcome itself.
                    "${Format.shortAction(action.actionID)} · " + (flight?.stateText ?: (action.state.replace("_", " ") + if (phase == ActionPhase.confirmed) ", confirmed" else "")),
                    style = Type.detail,
                )
            }
            action.createdAt?.let { Text(Format.clock(it), style = Type.detail.mono) }
        }
        Hairline()
    }
}

/** Everything the journal recorded, newest first: the events of open and closed incidents and of every action. */
@Composable
private fun JournalRows(fleet: Fleet, clock: Clock) {
    val pane = LocalPane.current
    val journal = fleet.journalEvents
    Watch(listOf(journal))
    val feed = journal.collect()
    val page = feed.value
    Hairline()
    if (page == null) {
        if (feed.freshness.missed > 0) EmptyRow("The journal could not be read.", Glyph.triangle, Tone.orange)
        return
    }
    if (page.events.isEmpty()) EmptyRow("The journal holds no event.", Glyph.ring, Tone.neutral)
    for (event in page.events) EventRow(event, clock) { route -> pane?.open?.invoke(route) }
    if (page.truncated == true) EmptyRow("These are the newest events; the journal holds more.", Glyph.ring, Tone.neutral)
    if (page.journalComplete == false) EmptyRow("The journal is incomplete: some facts are still to be written.", Glyph.triangle, Tone.orange)
}

@Composable
private fun EventRow(event: JournalEvent, clock: Clock, open: (Route) -> Unit) {
    val action = event.actionID
    val incident = event.incidentID
    val route = action?.let { Route.Action(it) } ?: incident?.let { Route.Incident(it) }
    Column(Modifier.fillMaxWidth().then(if (route != null) Modifier.clickable(role = Role.Button) { open(route) } else Modifier).semantics(mergeDescendants = true) {}) {
        Row(Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 10.dp), horizontalArrangement = Arrangement.spacedBy(12.dp)) {
            Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                Text(event.kind.replace("_", " "), style = Type.body.mono)
                Text(
                    listOfNotNull(
                        action?.let { Format.shortAction(it) } ?: incident?.let { "incident ${it.take(8)}" },
                        event.actor ?: event.sourceKind,
                    ).joinToString(" · "),
                    style = Type.detail,
                )
            }
            Text(event.observedAt?.let { Format.clock(it, seconds = true) } ?: "–", style = Type.detail.mono)
        }
        Hairline()
    }
}

/** The guarded recoveries registered on this collector. One is started from the incident it would resolve. */
@Composable
private fun GuardedRows(fleet: Fleet) {
    val recoveries = fleet.recoveries
    Watch(listOf(recoveries))
    val feed = recoveries.collect()
    val view: RecoveryResources? = feed.value
    Hairline()
    if (view == null) {
        if (feed.freshness.missed > 0) EmptyRow("Guarded recoveries could not be read.", Glyph.triangle, Tone.orange)
        return
    }
    for (error in listOfNotNull(view.verificationError, view.recoveryError)) EmptyRow(error, Glyph.triangle, Tone.orange)
    if (view.resources.isEmpty()) EmptyRow("No guarded recovery is registered on this collector.", Glyph.ring, Tone.neutral)
    for (resource in view.resources) {
        val qualified = resource.qualification == "qualified"
        Row(
            Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 12.dp).semantics(mergeDescendants = true) {},
            horizontalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            RowMark(if (qualified) Glyph.dot else Glyph.triangle, if (qualified) Tone.blue else Tone.orange)
            Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                Text(resource.name ?: resource.resourceID.take(8), style = Type.rowTitle.mono.copy(fontWeight = FontWeight.Normal))
                Text(
                    listOfNotNull((resource.operation ?: "recovery").replace("_", " "), resource.qualification?.replace("_", " ")).joinToString(" · "),
                    style = Type.detail,
                )
            }
        }
        Hairline()
    }
    EmptyRow("A guarded recovery is started from the incident it would resolve, with its plan.", Glyph.ring, Tone.neutral)
}
