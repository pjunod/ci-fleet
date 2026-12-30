package tv.plurx.cifleet.coordination

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.text.withStyle
import androidx.compose.ui.unit.dp
import tv.plurx.cifleet.LocalApp
import tv.plurx.cifleet.control.ControlOffer
import tv.plurx.cifleet.control.ControlSpecs
import tv.plurx.cifleet.core.model.AccessView
import tv.plurx.cifleet.core.model.ActivityView
import tv.plurx.cifleet.core.model.Attention
import tv.plurx.cifleet.core.model.Brief
import tv.plurx.cifleet.core.model.ClaimsView
import tv.plurx.cifleet.core.model.ControllerInbox
import tv.plurx.cifleet.core.model.ControllerRole
import tv.plurx.cifleet.core.model.ControllerView
import tv.plurx.cifleet.core.model.FleetRequest
import tv.plurx.cifleet.core.model.OverflowStatus
import tv.plurx.cifleet.core.model.string
import tv.plurx.cifleet.core.nav.Destination
import tv.plurx.cifleet.core.nav.Route
import tv.plurx.cifleet.core.state.Fleet
import tv.plurx.cifleet.core.text.Format
import tv.plurx.cifleet.fleet.shown
import tv.plurx.cifleet.core.text.Span
import tv.plurx.cifleet.shell.BarAction
import tv.plurx.cifleet.shell.FleetBar
import tv.plurx.cifleet.shell.ScreenFrame
import tv.plurx.cifleet.shell.SegmentTabs
import tv.plurx.cifleet.shell.collect
import tv.plurx.cifleet.theme.ButtonKind
import tv.plurx.cifleet.theme.Clock
import tv.plurx.cifleet.theme.CodeText
import tv.plurx.cifleet.theme.EmptyRow
import tv.plurx.cifleet.theme.FactRow
import tv.plurx.cifleet.theme.FleetIcon
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.GlyphMark
import tv.plurx.cifleet.theme.Hairline
import tv.plurx.cifleet.theme.NavigationRow
import tv.plurx.cifleet.theme.Palette
import tv.plurx.cifleet.theme.RowFrame
import tv.plurx.cifleet.theme.RowMark
import tv.plurx.cifleet.theme.SectionHeading
import tv.plurx.cifleet.theme.StateWord
import tv.plurx.cifleet.theme.Tone
import tv.plurx.cifleet.theme.Type
import tv.plurx.cifleet.theme.mono

private enum class Segment(val title: String) { control("Control"), maintenance("Maintenance"), access("Access"), observe("Observe") }

/**
 * Coordination: who holds the controller role, what waits for a decision,
 * and what room each host has left. A request is decided on its own screen; a hold is released through
 * the confirm sheet.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun CoordinationScreen() {
    val navigator = LocalApp.current.navigator
    val segment = navigator.segment(Destination.coordination)?.let { raw -> Segment.entries.firstOrNull { it.name == raw } } ?: Segment.control
    ScreenFrame(
        bar = { _, _ ->
            FleetBar("Coordination") {
                BarAction(FleetIcon.journal, "Decision history, not built yet")
                BarAction(FleetIcon.account, "Account, not built yet")
            }
        },
        needs = { listOf(it.controller, it.inbox, it.brief, it.claims, it.intents, it.access, it.activity, it.overflow) },
        pinned = { fleet, _ ->
            Summary(fleet)
            SegmentTabs(Segment.entries, segment, { it.title }, "coordination.tab") { navigator.setSegment(Destination.coordination, it.name) }
        },
    ) { fleet, clock ->
        when (segment) {
            Segment.control -> {
                val controller = fleet.controller.collect().value
                RoleSection(controller, fleet.inbox.collect().value?.open?.size ?: 0, clock)
                InboxSection(fleet.inbox.collect().value, controller?.limits?.requests, clock)
                RoomSection(fleet.brief.collect().value, fleet.attention.collect().value?.hosts, fleet.overflow.collect().value)
            }
            Segment.maintenance -> {
                HoldRows("Change intents", fleet.intents.collect().value, "No change is declared.", clock)
                HoldRows("Host claims", fleet.claims.collect().value, "No host is claimed.", clock)
            }
            Segment.access -> AccessRows(fleet.access.collect().value)
            Segment.observe -> ActivityRows(fleet.activity.collect().value, clock)
        }
    }
}

/** The line under the bar: how many holds are active, and the access mode. */
@Composable
private fun Summary(fleet: Fleet) {
    val claims = fleet.claims.collect().value
    val intents = fleet.intents.collect().value
    val holds = if (claims != null && intents != null) claims.active.size + intents.active.size else null
    val limit = fleet.controller.collect().value?.limits?.holds
    val mode = fleet.access.collect().value?.fleet?.mode
    Text(
        buildAnnotatedString {
            append((holds?.let { "$it ${if (it == 1) "hold" else "holds"} active" } ?: "holds not read") + (limit?.let { " of $it" } ?: "") + " · access mode ")
            withStyle(SpanStyle(fontFamily = FontFamily.Monospace, color = Palette.text)) { append(mode ?: "not read") }
        },
        Modifier.padding(start = 16.dp, end = 16.dp, bottom = 12.dp).testTag("coordination.summary"),
        style = Type.caption,
    )
}

// Control

@Composable
private fun RoleSection(
    view: ControllerView?,
    /** Requests open in the inbox: what a revocation leaves waiting for a person. */
    open: Int,
    clock: Clock,
) {
    val role = view?.role ?: return
    SectionHeading("Controller role", role.epoch?.let { "epoch $it" })
    Column(Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 14.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        if (role.state == "held") {
            val live = (clock.now ?: 0) < (role.lapsesAt ?: 0)
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Text("Held by ${Format.holder(role.holder)}", Modifier.weight(1f).alignByBaseline(), style = Type.rowTitle.copy(fontWeight = FontWeight.SemiBold))
                StateWord(if (live) Glyph.dot else Glyph.triangle, if (live) Tone.blue else Tone.orange, if (live) "live" else "lapsed", Modifier.alignByBaseline())
            }
            Text(
                buildAnnotatedString {
                    append("Heartbeat ${clock.since(role.heartbeatAt)} ago · ${due(role, clock)} · lapses in ")
                    withStyle(SpanStyle(fontFamily = FontFamily.Monospace, color = Palette.text)) { append(clock.until(role.lapsesAt)) }
                    append(" · held ${clock.since(role.takenAt)}")
                },
                style = Type.detail,
            )
            Row(Modifier.fillMaxWidth().padding(top = 6.dp), horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                ControlOffer("Hand over", Modifier.weight(1f), kind = ButtonKind.outline) { ControlSpecs.handover(role, clock, it) }
                ControlOffer("Revoke", Modifier.weight(1f), kind = ButtonKind.outline) { ControlSpecs.revoke(role, open, clock, it) }
            }
        } else {
            Text("No session holds the role", style = Type.rowTitle.copy(fontWeight = FontWeight.SemiBold))
            Text("Requests wait until a session takes it, or a person decides them here.", style = Type.detail)
        }
    }
    Hairline()
}

private fun due(role: ControllerRole, clock: Clock): String {
    val now = clock.now
    val due = role.heartbeatDueAt
    if (now == null || due == null) return "due –"
    return if (due >= now) "due in ${Span.text(due - now)}" else "overdue ${Span.text(now - due)}"
}

@Composable
private fun InboxSection(inbox: ControllerInbox?, limit: Long?, clock: Clock) {
    if (inbox == null) return
    SectionHeading("Inbox", "${inbox.open.size} open" + (limit?.let { " of $it" } ?: ""))
    if (inbox.open.isEmpty()) EmptyRow("Nothing waits for a decision.")
    // What needs a decision first, then what was queued.
    for (request in inbox.open.sortedWith(compareBy({ if (it.state == "pending") 0 else 1 }, { it.createdAt ?: 0L }))) {
        RequestRow(request, clock)
    }
}

/** A request waiting in the inbox. It opens its own screen, where it is decided. */
@Composable
private fun RequestRow(request: FleetRequest, clock: Clock) {
    val navigator = LocalApp.current.navigator
    NavigationRow(
        { navigator.push(Route.Request(request.id)) },
        Modifier.semantics(mergeDescendants = true) {}.testTag("coordination.request.${request.kind}"),
        glyph = Glyph.dashedRing, tone = Tone.violet,
    ) {
        Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
            CodeText(requestTitle(request), style = Type.rowTitle)
            Text(requestDetail(request, clock), style = Type.detail)
            for (conflict in request.conflicts ?: emptyList()) {
                Row(Modifier.padding(top = 2.dp), verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                    GlyphMark(Glyph.diamond, Tone.orange, 9.dp)
                    Text(
                        "Conflicts with ${if (conflict.kind == "host") "claim" else conflict.kind ?: "hold"} " +
                            "${Format.shortClaim(conflict.id)}, ${clock.until(conflict.expiresAt)} left",
                        style = Type.detail, color = Palette.orangeText,
                    )
                }
            }
            if (request.kind == "intent" && request.state != "decided" && request.expiresAt != null) {
                // A conflicting change waits and admits itself when what is in its way ends.
                Text("Admits itself when clear; the wait ends in ${clock.until(request.expiresAt)}.", style = Type.detail)
            }
        }
    }
}

private fun requestTitle(request: FleetRequest): String {
    val resources = (request.resources ?: emptyList()).joinToString(" ") { "`$it`" }
    return when (request.kind) {
        "question" -> "Question from ${Format.holder(request.requester)}"
        "intent" -> "Change on ${resources.ifEmpty { "the fleet" }}"
        else -> request.kind.replace("_", " ").split(" ").joinToString(" ") { word ->
            word.lowercase().replaceFirstChar(Char::uppercase)
        } + if (resources.isEmpty()) "" else " on $resources"
    }
}

private fun requestDetail(request: FleetRequest, clock: Clock): String {
    val summary = request.summary ?: ""
    if (request.kind == "question") {
        return listOf(
            summary,
            if (request.state == "queued") "Queued ${clock.since(request.decidedAt)}; a decision is the answer." else "Pending ${clock.since(request.createdAt)}.",
        ).filter { it.isNotEmpty() }.joinToString(" ")
    }
    return listOf(
        Format.holder(request.requester), summary,
        if (request.state == "queued") "queued ${clock.since(request.decidedAt)}" else "${request.state} ${clock.since(request.createdAt)}",
    ).filter { it.isNotEmpty() }.joinToString(" · ")
}

/** What each host has left for a claim, as admission would count it, and why a host takes none. */
@Composable
private fun RoomSection(brief: Brief?, hosts: List<Attention.HostState>?, overflow: OverflowStatus?) {
    if (brief == null) return
    val navigator = LocalApp.current.navigator
    SectionHeading("Hosts", "room left for claims")
    for (row in brief.hosts) {
        val state = hosts?.firstOrNull { it.name == row.host }
        val blocked = row.blocked.string
        NavigationRow(
            { navigator.push(Route.Host(row.host)) },
            Modifier.semantics(mergeDescendants = true) {},
            glyph = if (blocked == null) Glyph.dot else Glyph.triangle, tone = if (blocked == null) Tone.blue else Tone.orange,
            trailing = { Text(row.leftMemory?.let { Format.gib(maxOf(0L, it)) } ?: "unknown", Modifier.padding(top = 2.dp), style = Type.detail.mono) },
        ) {
            Text(row.host, style = Type.rowTitle.mono.copy(fontWeight = FontWeight.Normal))
            Text(blocked?.let { "Refuses claims: $it" } ?: holds(state, row), style = Type.detail)
        }
    }
    for (cloud in (hosts ?: emptyList()).filter { it.cloud == true }) {
        NavigationRow(
            { navigator.push(Route.Host(cloud.name)) },
            Modifier.semantics(mergeDescendants = true) {}, glyph = Glyph.ring, tone = Tone.blue,
            trailing = { Text(vms(overflow), Modifier.padding(top = 2.dp), style = Type.detail.mono) },
        ) {
            Text("${cloud.shown} pool", style = Type.rowTitle)
            Text("Scaler-owned · not claimable", style = Type.detail)
        }
    }
    ControlOffer("Request a host claim", Modifier.padding(horizontal = 16.dp, vertical = 14.dp), kind = ButtonKind.outline) {
        ControlSpecs.claim(brief, it)
    }
}

private fun holds(state: Attention.HostState?, row: Brief.Host): String {
    val claims = row.claims?.size ?: 0
    val changes = state?.waitingChanges ?: 0L
    val parts = listOf(
        if (claims > 0) "$claims ${if (claims == 1) "claim" else "claims"}" else "",
        if (changes > 0) "$changes waiting ${if (changes == 1L) "change" else "changes"}" else "",
    ).filter { it.isNotEmpty() }
    return if (parts.isEmpty()) "no holds" else parts.joinToString(" · ")
}

private fun vms(overflow: OverflowStatus?): String {
    val pools = overflow?.pools ?: emptyList()
    if (overflow?.live != true || pools.isEmpty()) return "– / –"
    return "${pools.mapNotNull { it.liveVMs }.sum()} / ${pools.mapNotNull { it.maxVMs }.sum()}"
}

// Maintenance, access, observe

@Composable
private fun HoldRows(title: String, holds: ClaimsView?, empty: String, clock: Clock) {
    if (holds == null) return
    SectionHeading(title, "${holds.active.size}")
    if (holds.active.isEmpty()) EmptyRow(empty, Glyph.ring, Tone.neutral)
    for (hold in holds.active) {
        RowFrame {
            RowMark(Glyph.dot, Tone.blue)
            Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                CodeText("`${Format.shortClaim(hold.id)}` · " + (hold.purpose ?: hold.kind), style = Type.rowTitle)
                Text(
                    listOf(
                        Format.holder(hold.holder), (hold.resources ?: emptyList()).joinToString(" "),
                        Format.need(hold.need?.memoryMiB, hold.need?.cpus), if (hold.disruptive == true) "disruptive" else "",
                    ).filter { it.isNotEmpty() }.joinToString(" · "),
                    style = Type.detail,
                )
            }
            Column(horizontalAlignment = Alignment.End, verticalArrangement = Arrangement.spacedBy(6.dp)) {
                Text(clock.until(hold.expiresAt), Modifier.padding(top = 2.dp), style = Type.detail.mono)
                ControlOffer(if (hold.kind == "host") "Release" else "Close", kind = ButtonKind.outline, height = 36.dp) {
                    ControlSpecs.release(hold, clock, it)
                }
            }
        }
    }
}

@Composable
private fun AccessRows(view: AccessView?) {
    if (view == null) return
    SectionHeading("Brokered access", view.fleet?.mode?.let { "mode $it" })
    view.fleet?.setBy?.let { by ->
        FactRow("Set by") { Text(by + (view.fleet?.reason?.let { ": $it" } ?: ""), style = Type.body.copy(textAlign = TextAlign.End)) }
    }
    for (host in view.hosts ?: emptyList()) {
        val problems = host.problems ?: emptyList()
        RowFrame(Modifier.semantics(mergeDescendants = true) {}) {
            RowMark(if (problems.isEmpty()) Glyph.dot else Glyph.triangle, if (problems.isEmpty()) Tone.blue else Tone.orange)
            Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                Text(host.host, style = Type.rowTitle.mono.copy(fontWeight = FontWeight.Normal))
                Text((listOf("wants ${host.mode?.wanted ?: "–"}", "${host.grants ?: 0} grants") + problems).joinToString(" · "), style = Type.detail)
            }
        }
    }
}

@Composable
private fun ActivityRows(view: ActivityView?, clock: Clock) {
    if (view == null) return
    val unclaimed = view.unattributed ?: emptyList()
    SectionHeading("Unclaimed activity", "${unclaimed.size}")
    if (unclaimed.isEmpty()) {
        val complete = view.complete == true
        EmptyRow(
            if (complete) "No activity outside CI and claims." else "None seen, on the hosts that are observed.",
            if (complete) Glyph.check else Glyph.ring, if (complete) Tone.blue else Tone.neutral,
        )
    }
    for (item in unclaimed) {
        RowFrame(Modifier.semantics(mergeDescendants = true) {}) {
            RowMark(Glyph.triangle, Tone.orange)
            Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                Text(
                    item.command ?: item.name ?: item.kind ?: "activity",
                    style = Type.rowTitle.mono.copy(fontWeight = FontWeight.Normal), maxLines = 2, overflow = TextOverflow.Ellipsis,
                )
                Text(
                    listOf(item.host ?: "", item.user ?: "", "for ${clock.since(item.unattributedSince)}").filter { it.isNotEmpty() }.joinToString(" · "),
                    style = Type.detail,
                )
            }
        }
    }
    SectionHeading("Observed hosts")
    for (host in view.hosts ?: emptyList()) {
        val observed = host.coverage == "observed"
        RowFrame(Modifier.semantics(mergeDescendants = true) {}) {
            RowMark(if (observed) Glyph.dot else Glyph.triangle, if (observed) Tone.blue else Tone.orange)
            Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                Text(host.host, style = Type.rowTitle.mono.copy(fontWeight = FontWeight.Normal))
                Text(host.reason ?: (host.coverage ?: "").replace("_", " "), style = Type.detail)
            }
        }
    }
}
