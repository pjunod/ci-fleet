package tv.plurx.cifleet.more

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.selected
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import java.util.Locale
import tv.plurx.cifleet.LocalApp
import tv.plurx.cifleet.core.model.Attention
import tv.plurx.cifleet.core.model.CapacityMatrix
import tv.plurx.cifleet.core.model.CapacityMatrix.CellState
import tv.plurx.cifleet.core.model.CapacityMatrix.Independence
import tv.plurx.cifleet.core.model.CapacityView
import tv.plurx.cifleet.core.model.OperationsView
import tv.plurx.cifleet.core.model.OverflowStatus
import tv.plurx.cifleet.core.model.Snapshot
import tv.plurx.cifleet.core.model.Utilisation
import tv.plurx.cifleet.core.model.utilisation
import tv.plurx.cifleet.core.nav.Deeplink
import tv.plurx.cifleet.core.nav.Destination
import tv.plurx.cifleet.core.nav.MoreList
import tv.plurx.cifleet.core.nav.Route
import tv.plurx.cifleet.core.text.Format
import tv.plurx.cifleet.core.text.Span
import tv.plurx.cifleet.more.lists.OverflowSection
import tv.plurx.cifleet.more.lists.Pools
import tv.plurx.cifleet.more.lists.Selectors
import tv.plurx.cifleet.more.lists.Totals
import tv.plurx.cifleet.shell.FleetBar
import tv.plurx.cifleet.shell.LocalTick
import tv.plurx.cifleet.shell.ScreenFrame
import tv.plurx.cifleet.shell.SegmentTabs
import tv.plurx.cifleet.shell.collect
import tv.plurx.cifleet.theme.ButtonKind
import tv.plurx.cifleet.theme.Clock
import tv.plurx.cifleet.theme.EmptyRow
import tv.plurx.cifleet.theme.FactRow
import tv.plurx.cifleet.theme.FleetButton
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.GlyphMark
import tv.plurx.cifleet.theme.Hairline
import tv.plurx.cifleet.theme.Palette
import tv.plurx.cifleet.theme.SectionHeading
import tv.plurx.cifleet.theme.StateWord
import tv.plurx.cifleet.theme.Tone
import tv.plurx.cifleet.theme.Type
import tv.plurx.cifleet.theme.mono

private enum class CapacitySegment(val title: String) {
    matrix("Host matrix"), pools("Pools"), overflow("Overflow"), planner("Planner")
}

private object CapacityMetrics {
    /** The side panel's width. */
    val panel = 300.dp
    val inset = 20.dp
    val panelInset = 16.dp
    val cell = 76.dp
    val last = 104.dp
}

/**
 * Capacity on a tablet (png/ipad-capacity.png): which host offers which lane and how busy it is,
 * each host's last day of slot use, and beside them the chosen lane and the overflow pool.
 */
@Composable
fun CapacityTabletScreen() {
    var segment by remember { mutableStateOf(CapacitySegment.matrix) }
    // The lane the panel describes; until one is chosen, the one that most needs a look.
    var chosen by remember { mutableStateOf<String?>(null) }
    val navigator = LocalApp.current.navigator
    // The host open in Fleet is the column picked out here.
    val marked = (navigator.path(Destination.fleet).firstOrNull() as? Route.Host)?.name
    Row(Modifier.fillMaxSize()) {
        Box(Modifier.weight(1f).fillMaxHeight()) {
            ScreenFrame(
                bar = { fleet, clock -> FleetBar("Capacity", fleet?.let { evidence(it.operations.collect().value, clock) }, back = true) },
                needs = { listOf(it.snapshot, it.capacity, it.overflow, it.operations, it.supervisor) },
                pinned = { _, _ ->
                    SegmentTabs(CapacitySegment.entries, segment, { it.title }, "capacity.segment") { segment = it }
                },
            ) { fleet, clock ->
                val snapshot = fleet.snapshot.collect().value
                val capacity = fleet.capacity.collect().value
                when (segment) {
                    CapacitySegment.matrix -> if (snapshot != null) {
                        val overflow = fleet.overflow.collect().value
                        val matrix = remember(snapshot, overflow, capacity) { CapacityMatrix(snapshot, overflow, capacity) }
                        MatrixTable(matrix, lane(matrix, chosen)?.id, marked) { chosen = it }
                        if (capacity != null && clock.now != null) UtilisationRows(capacity, matrix.columns, clock.now)
                    }
                    CapacitySegment.pools -> {
                        if (capacity != null) Totals(capacity)
                        if (snapshot != null) Pools(snapshot.pools)
                    }
                    CapacitySegment.overflow -> fleet.overflow.collect().value?.let { OverflowSection(it) }
                    CapacitySegment.planner -> if (capacity != null) Selectors(capacity)
                }
            }
        }
        Box(Modifier.width(1.dp).fillMaxHeight().background(Palette.rule))
        Panel(chosen, { chosen = it }) { segment = CapacitySegment.planner }
    }
}

/** The chosen lane, else the first with no runner online, else the first. */
private fun lane(matrix: CapacityMatrix, chosen: String?): CapacityMatrix.Row? =
    matrix.rows.firstOrNull { it.id == chosen && chosen != null }
        ?: matrix.rows.firstOrNull { (it.pool.registered ?: 0) > 0 && it.pool.online == 0L } ?: matrix.rows.firstOrNull()

/** "Evidence committed 6 s ago · workstation stale" */
private fun evidence(operations: OperationsView?, clock: Clock): String {
    if (operations == null) return "Operations has not been read."
    val stale = (operations.sources ?: emptyMap()).filter { it.key.startsWith("agent:") && it.value.quality == "stale" }
        .map { it.key.removePrefix("agent:") }.sorted()
    return (listOf("Evidence committed ${clock.since(operations.committedAt)} ago") + stale.map { "$it stale" }).joinToString(" · ")
}

// Matrix

private val CellState.glyph: Glyph
    get() = when (this) {
        CellState.notObserved -> Glyph.triangle
        CellState.drainRequested -> Glyph.dashedRing
        CellState.drained -> Glyph.pause
        CellState.offline -> Glyph.diamond
        CellState.busy -> Glyph.dot
        CellState.idle -> Glyph.ring
    }

private val CellState.tone: Tone
    get() = when (this) {
        CellState.notObserved, CellState.offline -> Tone.orange
        CellState.drainRequested -> Tone.violet
        CellState.drained -> Tone.neutral
        CellState.busy, CellState.idle -> Tone.blue
    }

private val CellState.word: String
    get() = when (this) {
        CellState.notObserved -> "not observed"
        CellState.drainRequested -> "drain requested"
        CellState.drained -> "drained"
        CellState.offline -> "offline"
        CellState.busy -> "busy"
        CellState.idle -> "online, idle"
    }

/** A small capitals heading over a table: "LANE". */
@Composable
private fun Caps(text: String, modifier: Modifier = Modifier) {
    Text(
        text, modifier.semantics { heading() },
        style = Type.caption.copy(fontWeight = FontWeight.SemiBold, letterSpacing = 0.78.sp), color = Palette.tertiary,
    )
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun MatrixTable(matrix: CapacityMatrix, chosen: String?, marked: String?, choose: (String) -> Unit) {
    val inset = CapacityMetrics.inset
    Row(Modifier.fillMaxWidth().padding(horizontal = inset).padding(top = 10.dp, bottom = 8.dp), verticalAlignment = Alignment.Bottom) {
        Caps("LANE", Modifier.weight(1f))
        for (column in matrix.columns) {
            Text(
                column.title, Modifier.width(CapacityMetrics.cell),
                style = Type.caption.mono.copy(fontWeight = if (column.id == marked) FontWeight.Bold else FontWeight.Normal, textAlign = TextAlign.Center),
                color = if (column.id == marked) Palette.blueText else Palette.text, maxLines = 1, overflow = TextOverflow.Clip,
            )
        }
        Text(
            "Independent\nhosts", Modifier.width(CapacityMetrics.last), style = Type.legend.copy(textAlign = TextAlign.End), color = Palette.tertiary,
        )
    }
    Hairline()
    if (matrix.rows.isEmpty()) EmptyRow("No runner pool is configured.", Glyph.ring, Tone.neutral)
    for (row in matrix.rows) {
        Row(
            Modifier.fillMaxWidth().height(48.dp).background(if (row.id == chosen) Palette.tonal.copy(alpha = 0.55f) else Palette.canvas)
                .clickable(role = Role.Button) { choose(row.id) }.padding(horizontal = inset).testTag("capacity.lane.${row.id}")
                .semantics(mergeDescendants = true) { selected = row.id == chosen },
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Text(row.id, Modifier.weight(1f), style = Type.body.mono, maxLines = 1, overflow = TextOverflow.Ellipsis)
            for (column in matrix.columns) {
                Box(Modifier.width(CapacityMetrics.cell), contentAlignment = Alignment.Center) { CellMark(row.cells[column.id]) }
            }
            Box(Modifier.width(CapacityMetrics.last), contentAlignment = Alignment.CenterEnd) { IndependenceWord(row.independence) }
        }
        Hairline()
    }
    Column(Modifier.fillMaxWidth().padding(horizontal = inset, vertical = 12.dp).semantics(mergeDescendants = true) {}, verticalArrangement = Arrangement.spacedBy(14.dp)) {
        FlowRow(horizontalArrangement = Arrangement.spacedBy(18.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
            for (state in listOf(CellState.busy, CellState.idle, CellState.drained, CellState.drainRequested, CellState.offline, CellState.notObserved)) {
                Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                    GlyphMark(state.glyph, state.tone, 10.dp)
                    Text(state.word, style = Type.legend, color = state.tone.text)
                }
            }
        }
        Text("Cells read busy / slots. A cell is one eligible host, not extra capacity.", style = Type.legend)
    }
    Hairline()
}

@Composable
private fun CellMark(cell: CapacityMatrix.Cell?) {
    if (cell == null) {
        Text("–", Modifier.clearAndSetSemantics { contentDescription = "none" }, style = Type.legend, color = Palette.tertiary)
        return
    }
    Column(
        Modifier.clearAndSetSemantics {
            contentDescription = if (cell.state == CellState.notObserved) "not observed" else "${cell.busy} of ${cell.slots} busy, ${cell.state.word}"
        },
        horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.spacedBy(4.dp),
    ) {
        GlyphMark(cell.state.glyph, cell.state.tone, 12.dp)
        Text(cell.text, style = Type.legend.mono, color = cell.state.tone.text)
    }
}

@Composable
private fun IndependenceWord(value: Independence?) {
    when (value) {
        is Independence.All -> StateWord(Glyph.ring, Tone.blue, "${value.count}")
        is Independence.Partly -> StateWord(Glyph.diamond, Tone.orange, "${value.online} of ${value.known}")
        is Independence.Stale -> StateWord(Glyph.triangle, Tone.orange, "${value.count}, stale")
        Independence.Unknown -> StateWord(Glyph.triangle, Tone.orange, "not known")
        null -> Text("–", style = Type.legend, color = Palette.tertiary)
    }
}

// Utilisation

/** Each host's share of slots busy, hour by hour over the last day. */
@Composable
private fun UtilisationRows(capacity: CapacityView, columns: List<CapacityMatrix.Column>, now: Long) {
    val inset = CapacityMetrics.inset
    Row(Modifier.fillMaxWidth().padding(start = inset, end = inset, top = 20.dp, bottom = 8.dp), verticalAlignment = Alignment.Bottom) {
        Caps("SLOT UTILISATION, LAST 24 H", Modifier.weight(1f))
        Text("orange = every slot busy that hour", style = Type.caption, color = Palette.tertiary)
    }
    Hairline()
    if (capacity.hostHours == null) EmptyRow("This collector does not serve per-host slot use yet.", Glyph.ring, Tone.neutral)
    for (column in columns) {
        val use = capacity.utilisation(column.id, now) ?: continue
        val said = if (use.hoursAtCapacity == 0) "never full" else "${use.hoursAtCapacity} h at capacity"
        Row(
            Modifier.fillMaxWidth().height(42.dp).padding(horizontal = inset)
                .clearAndSetSemantics { contentDescription = "${column.title}, ${if (use.hoursAtCapacity == 0) "never full" else "${use.hoursAtCapacity} hours at capacity"} in the last 24 hours" },
            verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            Text(column.title, Modifier.width(66.dp), style = Type.caption.mono, color = Palette.text, maxLines = 1)
            Bars(use, Modifier.weight(1f).height(24.dp))
            Text(said, Modifier.width(104.dp), style = Type.legend.copy(textAlign = TextAlign.End))
        }
        Hairline()
    }
    Row(
        Modifier.fillMaxWidth().padding(start = inset + 66.dp + 12.dp, end = inset + 104.dp + 12.dp, top = 8.dp, bottom = 8.dp).clearAndSetSemantics {},
        horizontalArrangement = Arrangement.SpaceBetween,
    ) {
        val hour = now - now % 3600
        for (label in listOf("${Format.clock(hour - 23 * 3600)} yesterday", Format.clock(hour - 11 * 3600), "now")) {
            Text(label, style = Type.chip, color = Palette.tertiary)
        }
    }
}

/** An hour with nothing sampled is a thin rule on the floor, not an empty hour; a full hour is orange. */
@Composable
private fun Bars(use: Utilisation, modifier: Modifier) {
    Canvas(modifier) {
        val slot = size.width / use.hours.size
        val gap = 1.5.dp.toPx()
        for ((index, share) in use.hours.withIndex()) {
            val height = if (share == null) 1.dp.toPx() else maxOf(1.5.dp.toPx(), minOf(1.0, share).toFloat() * size.height)
            drawRect(
                if (share == null) Palette.track else if (use.full[index]) Palette.orange else Palette.blue,
                Offset(index * slot, size.height - height), Size(slot - gap, height),
            )
        }
    }
}

// The panel

@Composable
private fun Panel(chosen: String?, choose: (String) -> Unit, plan: () -> Unit) {
    val app = LocalApp.current
    val fleet = app.session?.fleet ?: return
    val tick = LocalTick.current
    val attention = fleet.attention.collect()
    val clock = Clock(tick, attention.collectorNow(tick))
    val snapshot = fleet.snapshot.collect().value
    val overflow = fleet.overflow.collect().value
    Column(
        Modifier.width(CapacityMetrics.panel).fillMaxHeight().background(Palette.bar).statusBarsPadding().verticalScroll(rememberScrollState())
            .alpha(if (attention.freshness.isLive) 1f else 0.55f),
    ) {
        if (snapshot != null) {
            val capacity = fleet.capacity.collect().value
            val matrix = remember(snapshot, overflow, capacity) { CapacityMatrix(snapshot, overflow, capacity) }
            lane(matrix, chosen)?.let { row ->
                LanePanel(row, snapshot, attention.value?.items?.firstOrNull { it.pool == row.id }, fleet.supervisor.collect().value?.policy?.mode, plan)
            }
        }
        if (overflow != null) OverflowPanel(overflow, clock)
    }
}

@Composable
private fun PanelFact(name: String, value: String) = FactRow(name, value, inset = CapacityMetrics.panelInset)

@Composable
private fun LanePanel(row: CapacityMatrix.Row, snapshot: Snapshot, item: Attention.Item?, policy: String?, plan: () -> Unit) {
    val navigator = LocalApp.current.navigator
    val pool = row.pool
    val (glyph, tone, words) = standing(row)
    val inset = CapacityMetrics.panelInset
    Column(Modifier.fillMaxWidth().padding(start = inset, end = inset, top = 24.dp, bottom = 14.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        Caps("SELECTED LANE")
        Text(pool.name, style = Type.headline.mono.copy(fontSize = 20.sp, lineHeight = 26.sp, fontWeight = FontWeight.Bold), maxLines = 2)
        Row(Modifier.semantics(mergeDescendants = true) {}, verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
            GlyphMark(glyph, tone, 11.dp)
            Text(words, style = Type.status, color = tone.text)
        }
    }
    Hairline()
    PanelFact("Registered", registered(row, snapshot))
    PanelFact("Online", count(pool.online))
    PanelFact(
        "Waiting",
        if ((pool.waiting ?: 0) == 0L) "none" else "${pool.waiting} ${if (pool.waiting == 1L) "job" else "jobs"}, oldest ${Span.text(pool.oldestWait ?: 0)}",
    )
    PanelFact("Recovers alone", policy?.let { (if (it == "guarded") "yes" else "no") + " · policy $it" } ?: "not read")
    Column(Modifier.fillMaxWidth().padding(horizontal = inset, vertical = 14.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
        // An incident opens where the tablet keeps them: beside the Operations list.
        val incident = item?.target?.takeIf { it.route == "incident" }?.id
        if (incident != null) {
            FleetButton(
                "Open incident", { navigator.open(Deeplink(Destination.more, listOf(Route.List(MoreList.operations), Route.Incident(incident)))) },
                Modifier.fillMaxWidth(), ButtonKind.primary,
            )
        }
        FleetButton("Compare a capacity change", plan, Modifier.fillMaxWidth(), ButtonKind.outline)
    }
    Hairline()
}

private fun count(value: Long?): String = value?.toString() ?: "–"

/** "1 · store-01 on worker3" */
private fun registered(row: CapacityMatrix.Row, snapshot: Snapshot): String {
    val names = (row.pool.runners ?: emptyList()).mapNotNull { name -> snapshot.runners.firstOrNull { it.name == name } }
    val listed = if (names.size <= 2) names.joinToString(", ") { "${it.name} on ${it.alias ?: "–"}" } else ""
    return listOf(count(row.pool.registered)).plus(if (listed.isEmpty()) emptyList() else listOf(listed)).joinToString(" · ")
}

private fun standing(row: CapacityMatrix.Row): Triple<Glyph, Tone, String> {
    val pool = row.pool
    if ((pool.registered ?: 0) > 0 && pool.online == 0L) {
        val independence = row.independence
        if (independence is Independence.Partly && independence.known == 1L) return Triple(Glyph.diamond, Tone.orange, "hangs on one host, and it is offline")
        return Triple(Glyph.diamond, Tone.orange, "no runner online")
    }
    if (pool.unsatisfiable == true) return Triple(Glyph.diamond, Tone.orange, "no runner carries these labels")
    if ((pool.waiting ?: 0) > 0 && pool.free == 0L) return Triple(Glyph.ring, Tone.blue, "every online slot is busy")
    return Triple(Glyph.dot, Tone.blue, "serving")
}

/** The scaler's pools, read-only: what it runs, what is idle, the month's hours and where it runs. */
@Composable
private fun OverflowPanel(status: OverflowStatus, clock: Clock) {
    val pools = status.pools ?: emptyList()
    SectionHeading("AWS overflow", if (pools.size == 1) "${pools[0].name} pool" else "${pools.size} pools", inset = CapacityMetrics.panelInset)
    if (status.live == true) {
        val live = pools.mapNotNull { it.liveVMs }.sum()
        val most = pools.mapNotNull { it.maxVMs }.sum()
        val shapes = (status.vms ?: emptyList()).mapNotNull { vm -> vm.type?.let { "$it ${if (vm.spot == true) "spot" else "on demand"}" } }.toSortedSet()
        PanelFact("VMs", (listOf("$live of $most") + shapes).joinToString(" · "))
        // "1 for 6 min · stops at 20"
        val waiting = (status.vms ?: emptyList()).mapNotNull { it.idleSince?.toLong() }
        PanelFact(
            "Idle",
            if (waiting.isEmpty()) "none" else "${waiting.size} for ${clock.since(waiting.min())}" + (status.config?.idleLimit?.let { " · stops at ${it / 60}" } ?: ""),
        )
    }
    val spend = status.spend
    val hours = spend?.vmHours
    if (spend != null && hours != null) {
        // The scaler's ceiling is a month's, so the hours are the month's (not "today").
        PanelFact(
            "VM-hours",
            String.format(Locale.US, "%.1f", hours) + (spend.ceiling?.let { " of " + String.format(Locale.US, "%.0f", it) } ?: "") + " this month",
        )
    }
    val host = status.host?.let { " on $it" } ?: ""
    val (glyph, tone, words) = when {
        status.live != true -> Triple(Glyph.triangle, Tone.orange, (status.state ?: "no status") + host)
        status.paused == true -> Triple(Glyph.pause, Tone.neutral, "paused$host")
        else -> Triple(Glyph.dot, Tone.blue, "running$host")
    }
    FactRow("Scaler", CapacityMetrics.panelInset) { StateWord(glyph, tone, words, style = Type.body.copy(fontWeight = FontWeight.Medium)) }
}
