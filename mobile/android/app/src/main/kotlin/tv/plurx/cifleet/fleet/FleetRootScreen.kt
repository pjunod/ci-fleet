package tv.plurx.cifleet.fleet

import androidx.compose.foundation.background
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.semantics.selected
import tv.plurx.cifleet.shell.LocalPane
import tv.plurx.cifleet.shell.Pane
import tv.plurx.cifleet.theme.Palette
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import tv.plurx.cifleet.LocalApp
import tv.plurx.cifleet.core.model.Attention
import tv.plurx.cifleet.core.model.Brief
import tv.plurx.cifleet.core.model.OverflowStatus
import tv.plurx.cifleet.core.model.RunnerState
import tv.plurx.cifleet.core.model.SchedulerView
import tv.plurx.cifleet.core.model.Snapshot
import tv.plurx.cifleet.core.model.state
import tv.plurx.cifleet.core.nav.Deeplink
import tv.plurx.cifleet.core.nav.Destination
import tv.plurx.cifleet.core.nav.MoreList
import tv.plurx.cifleet.core.nav.Route
import tv.plurx.cifleet.core.text.Format
import tv.plurx.cifleet.core.text.Span
import tv.plurx.cifleet.shell.BarAction
import tv.plurx.cifleet.shell.FleetBar
import tv.plurx.cifleet.shell.ScreenFrame
import tv.plurx.cifleet.shell.SegmentTabs
import tv.plurx.cifleet.shell.collect
import tv.plurx.cifleet.theme.EmptyRow
import tv.plurx.cifleet.theme.FleetIcon
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.NavigationRow
import tv.plurx.cifleet.theme.RowFrame
import tv.plurx.cifleet.theme.RowMark
import tv.plurx.cifleet.theme.SectionHeading
import tv.plurx.cifleet.theme.StateWord
import tv.plurx.cifleet.theme.Tone
import tv.plurx.cifleet.theme.Type
import tv.plurx.cifleet.theme.mono

private enum class Segment(val title: String) { hosts("Hosts"), runners("Runners"), pools("Pools"), drift("Drift") }

/**
 * Fleet (png/AndroidFleet.png): hosts worst first, then runners, pools and drift. A host row opens the host.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun FleetRootScreen() {
    val navigator = LocalApp.current.navigator
    val segment = navigator.segment(Destination.fleet)?.let { raw -> Segment.entries.firstOrNull { it.name == raw } } ?: Segment.hosts
    ScreenFrame(
        bar = { _, _ ->
            FleetBar("Fleet") {
                // Filtering and search arrive with the lists they act on.
                BarAction(FleetIcon.overflow, "Filter, not built yet")
                BarAction(FleetIcon.search, "Search, not built yet")
            }
        },
        needs = { listOf(it.snapshot, it.brief, it.scheduler, it.overflow) },
        pinned = { fleet, _ ->
            Text(
                summary(fleet.snapshot.collect().value),
                Modifier.padding(start = 16.dp, end = 16.dp, bottom = 12.dp).testTag("fleet.summary"),
                style = Type.caption,
            )
            SegmentTabs(Segment.entries, segment, { it.title }, "fleet.tab") { navigator.setSegment(Destination.fleet, it.name) }
        },
    ) { fleet, _ ->
        val snapshot = fleet.snapshot.collect().value
        when (segment) {
            Segment.hosts -> {
                HostRows(fleet.attention.collect().value?.hosts, fleet.brief.collect().value, fleet.overflow.collect().value)
                SchedulerRows(fleet.scheduler.collect().value)
            }
            Segment.runners -> RunnerRows(snapshot?.runners)
            Segment.pools -> PoolRows(snapshot?.pools)
            Segment.drift -> DriftRows(snapshot?.drift)
        }
    }
}

private fun summary(snapshot: Snapshot?): String {
    if (snapshot == null) return "The fleet snapshot has not been read."
    val hosts = snapshot.hosts.count { it.cloud != true }
    fun count(value: Long?) = value?.toString() ?: "–"
    return "$hosts ${if (hosts == 1) "host" else "hosts"} · ${count(snapshot.counts?.registered)} runners · " +
        "${count(snapshot.counts?.online)} online"
}

// Hosts

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun HostRows(worstFirst: List<Attention.HostState>?, brief: Brief?, overflow: OverflowStatus?) {
    val navigator = LocalApp.current.navigator
    // Beside its host's detail the list stays put: by name, the scaler's pool last (as the iPad's does).
    // A phone lists the worst first.
    val pane = LocalPane.current?.takeIf { it.side == Pane.Side.list }
    val hosts = if (pane == null) worstFirst else worstFirst?.sortedWith(compareBy({ if (it.cloud == true) 1 else 0 }, { it.name }))
    val chosen = (pane?.chosen as? Route.Host)?.name
    // With nothing chosen the first host is shown: the detail is never an empty pane.
    val first = hosts?.firstOrNull()?.name
    LaunchedEffect(pane?.chosen == null, first) { if (pane != null && pane.chosen == null && first != null) pane.open(Route.Host(first)) }
    SectionHeading("Hosts", if (pane == null) "worst first" else "by name")
    if (hosts == null) {
        EmptyRow("This collector does not say which hosts need attention yet.", Glyph.ring, Tone.neutral)
        return
    }
    if (hosts.isEmpty()) EmptyRow("The collector knows no host.", Glyph.ring, Tone.neutral)
    for (host in hosts) {
        NavigationRow(
            { if (pane == null) navigator.push(Route.Host(host.name)) else pane.open(Route.Host(host.name)) },
            Modifier.background(if (host.name == chosen) Palette.tonal.copy(alpha = 0.6f) else Color.Transparent)
                .semantics(mergeDescendants = true) { selected = host.name == chosen }.testTag("fleet.host.${host.name}"),
            glyph = Glyph(host.glyph), tone = Tone(host.tone),
            trailing = { Text(figure(host, brief, overflow), Modifier.padding(top = 2.dp), style = Type.detail.mono) },
        ) {
            // The state word sits beside the name when it fits, under it when it does not.
            FlowRow(horizontalArrangement = Arrangement.spacedBy(12.dp), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                Text(host.shown, style = Type.rowTitle.mono.copy(fontWeight = FontWeight.Normal), maxLines = 1, overflow = TextOverflow.Ellipsis)
                StateWord(Glyph(host.glyph), Tone(host.tone), host.label, Modifier.padding(top = 2.dp), Type.caption.copy(fontWeight = FontWeight.Medium))
            }
            Text((host.detail ?: emptyList()).joinToString(" · "), style = Type.detail)
        }
    }
}

/** What the VMs of the overflow pools count, as `live / max`. */
private fun vms(overflow: OverflowStatus?): String {
    val pools = overflow?.pools ?: emptyList()
    if (overflow?.live != true || pools.isEmpty()) return "– / –"
    return "${pools.mapNotNull { it.liveVMs }.sum()} / ${pools.mapNotNull { it.maxVMs }.sum()}"
}

/** The figure at the row's edge: memory spoken for, the overflow pool's VMs, or that nothing is known. */
private fun figure(host: Attention.HostState, brief: Brief?, overflow: OverflowStatus?): String {
    if (host.cloud == true) return vms(overflow)
    if (host.observed != true) return "stale"
    val row = brief?.hosts?.firstOrNull { it.host == host.name } ?: return ""
    val committed = row.memCommitted ?: return ""
    val share = Format.percent(committed, row.memTotal) ?: return ""
    return "mem $share"
}

@Composable
private fun SchedulerRows(view: SchedulerView?) {
    if (view == null) return
    val navigator = LocalApp.current.navigator
    SectionHeading("Scheduler", "Firecracker")
    val hosts = view.controller?.hosts ?: emptyList()
    if (!view.configured) {
        EmptyRow("No Firecracker scheduler is configured on this collector.", Glyph.ring, Tone.neutral)
    } else if (hosts.isEmpty()) {
        EmptyRow("The Firecracker controller reports no worker.", Glyph.ring, Tone.neutral)
    }
    val waiting = (view.controller?.queueStatus?.attempts ?: emptyList()).count { listOf("waiting", "no_capacity", "yielded").contains(it.state ?: "") }
    for (host in hosts) {
        NavigationRow(
            { navigator.open(Deeplink(Destination.more, listOf(Route.List(MoreList.scheduler)))) },
            Modifier.semantics(mergeDescendants = true) {}, glyph = Glyph.dot, tone = Tone.blue,
        ) {
            Text("Leased VMs on ${host.name}", style = Type.rowTitle)
            Text(reserved(host) + if (waiting > 0) " · $waiting waiting" else "", style = Type.detail)
        }
    }
}

private fun reserved(host: SchedulerView.Host): String {
    val reserved = host.reserved ?: return "lease sizes not reported"
    val memory = reserved.memoryMiB?.let { Format.gibMiB(it) } ?: "–"
    return "reserved $memory · ${reserved.vcpus?.toString() ?: "–"} vCPU"
}

// Runners, pools, drift

@Composable
private fun RunnerRows(runners: List<Snapshot.Runner>?) {
    val navigator = LocalApp.current.navigator
    val pane = LocalPane.current?.takeIf { it.side == Pane.Side.list }
    SectionHeading("Runners", runners?.let { "${it.size}" })
    for (runner in runners ?: emptyList()) {
        val state = runner.state
        NavigationRow(
            {
                val host = Route.Host(runner.alias ?: runner.host ?: runner.name)
                if (pane == null) navigator.push(host) else pane.open(host)
            },
            Modifier.semantics(mergeDescendants = true) {}, glyph = state.glyph, tone = state.tone,
            trailing = {
                Text(state.label, Modifier.padding(top = 3.dp), style = Type.caption.copy(fontWeight = FontWeight.Medium), color = state.tone.text)
            },
        ) {
            Text(runner.name, style = Type.rowTitle.mono.copy(fontWeight = FontWeight.Normal), maxLines = 1, overflow = TextOverflow.Ellipsis)
            Text(
                listOf(Format.pool(runner.labels), runner.alias ?: "", if (state == RunnerState.offline) runner.offlineReason ?: "" else "")
                    .filter { it.isNotEmpty() }.joinToString(" · "),
                style = Type.detail,
            )
        }
    }
}

@Composable
private fun PoolRows(pools: List<Snapshot.Pool>?) {
    SectionHeading("Pools", pools?.let { "${it.size}" })
    for (pool in pools ?: emptyList()) {
        val down = (pool.registered ?: 0) > 0 && pool.online == 0L
        val stuck = pool.unsatisfiable == true || (down && (pool.waiting ?: 0) > 0)
        RowFrame(Modifier.semantics(mergeDescendants = true) {}) {
            RowMark(if (stuck) Glyph.diamond else if (down) Glyph.slashed else Glyph.dot, if (stuck) Tone.orange else if (down) Tone.neutral else Tone.blue)
            Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                Text(pool.name, style = Type.rowTitle.mono.copy(fontWeight = FontWeight.Normal))
                Text(poolLine(pool), style = Type.detail)
            }
            Text(
                "${pool.busySlots ?: 0} / ${pool.onlineSlots ?: 0}",
                Modifier.padding(top = 2.dp).semantics { contentDescription = "${pool.busySlots ?: 0} of ${pool.onlineSlots ?: 0} online slots busy" },
                style = Type.detail.mono,
            )
        }
    }
}

private fun poolLine(pool: Snapshot.Pool): String {
    val parts = mutableListOf("registered ${pool.registered ?: 0}", "online ${pool.online ?: 0}")
    if (pool.unsatisfiable == true) parts.add(0, "no runner carries these labels")
    val waiting = pool.waiting
    if (waiting != null && waiting > 0) parts.add("$waiting waiting" + (pool.oldestWait?.let { ", oldest ${Span.text(it)}" } ?: ""))
    return parts.joinToString(" · ")
}

@Composable
private fun DriftRows(findings: List<Snapshot.Drift>?) {
    SectionHeading("Drift", findings?.let { "${it.size}" })
    if (findings != null && findings.isEmpty()) EmptyRow("The fleet is as declared.")
    for (finding in findings ?: emptyList()) {
        val blocking = finding.severity == "blocking"
        val info = finding.severity == "info"
        RowFrame(Modifier.semantics(mergeDescendants = true) {}) {
            RowMark(if (blocking) Glyph.diamond else if (info) Glyph.ring else Glyph.triangle, if (info) Tone.neutral else Tone.orange)
            Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                Text(finding.title, style = Type.rowTitle)
                val fix = finding.fix
                if (!fix.isNullOrEmpty()) Text(fix, style = Type.detail)
            }
        }
    }
}
