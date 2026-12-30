package tv.plurx.cifleet.incident

import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.withStyle
import androidx.compose.ui.unit.dp
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonPrimitive
import tv.plurx.cifleet.LocalApp
import tv.plurx.cifleet.control.ControlOffer
import tv.plurx.cifleet.control.ControlSpecs
import tv.plurx.cifleet.core.model.Attention
import tv.plurx.cifleet.core.model.CapacityView
import tv.plurx.cifleet.core.model.Incident
import tv.plurx.cifleet.core.model.IncidentDetail
import tv.plurx.cifleet.core.model.OperationsView
import tv.plurx.cifleet.core.model.Snapshot
import tv.plurx.cifleet.core.model.array
import tv.plurx.cifleet.core.model.get
import tv.plurx.cifleet.core.model.long
import tv.plurx.cifleet.core.model.string
import tv.plurx.cifleet.core.model.title
import tv.plurx.cifleet.core.nav.Deeplink
import tv.plurx.cifleet.core.nav.Destination
import tv.plurx.cifleet.core.nav.Route
import tv.plurx.cifleet.core.state.Fleet
import tv.plurx.cifleet.core.text.Format
import tv.plurx.cifleet.core.text.Span
import tv.plurx.cifleet.shell.FleetBar
import tv.plurx.cifleet.shell.IdentifierMenu
import tv.plurx.cifleet.shell.ScreenFrame
import tv.plurx.cifleet.shell.Watch
import tv.plurx.cifleet.shell.collect
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.unit.sp
import tv.plurx.cifleet.core.model.Action
import tv.plurx.cifleet.core.model.OperationsBoard
import tv.plurx.cifleet.shell.LocalPane
import tv.plurx.cifleet.shell.Pane
import tv.plurx.cifleet.theme.FleetButton
import tv.plurx.cifleet.theme.LocalInset
import tv.plurx.cifleet.theme.Notice
import tv.plurx.cifleet.theme.PlainRow
import tv.plurx.cifleet.theme.ButtonKind
import tv.plurx.cifleet.theme.Chip
import tv.plurx.cifleet.theme.Clock
import tv.plurx.cifleet.theme.EmptyRow
import tv.plurx.cifleet.theme.FactRow
import tv.plurx.cifleet.theme.FleetIcon
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.GlyphMark
import tv.plurx.cifleet.theme.Hairline
import tv.plurx.cifleet.theme.Palette
import tv.plurx.cifleet.theme.SectionHeading
import tv.plurx.cifleet.theme.StateWord
import tv.plurx.cifleet.theme.Tone
import tv.plurx.cifleet.theme.Type
import tv.plurx.cifleet.theme.codeString
import tv.plurx.cifleet.theme.mono

/**
 * One incident: its cause and impact, the next useful action, and the journal of what was tried
 * (png/AndroidIncident.png).
 */
@Composable
fun IncidentScreen(incidentID: String) {
    // Beside the tablet's list it has no bar and two columns (png/AndroidTabletOps.png); pushed, it is the phone's screen.
    val pane = LocalPane.current
    val wide = pane?.side == Pane.Side.detail && pane.root
    ScreenFrame(
        bar = { _, _ ->
            if (!wide) {
                FleetBar("Incident", back = true) {
                    IdentifierMenu("incident ID", incidentID, Deeplink(Destination.now, listOf(Route.Incident(incidentID))))
                }
            }
        },
        needs = { listOf(it.incident(incidentID), it.snapshot, it.operations, it.capacity) },
    ) { fleet, clock ->
        val attention = fleet.attention.collect().value
        val detail = fleet.incident(incidentID).collect().value
        val snapshot = fleet.snapshot.collect().value
        // The attention item that holds this incident: one per pool, across repositories.
        val item = attention?.items?.firstOrNull { (it.incidentIDs ?: listOf(it.id)).contains(incidentID) }
        if (detail != null) {
            val incident = detail.incident
            val cause: @Composable () -> Unit = {
                SectionHeading("Cause and impact")
                val pool = item?.pool
                if (pool != null && snapshot != null) {
                    PoolFacts(pool, snapshot, members(incidentID, item, fleet.operations.collect().value, incident), incident.resource["repo"].string)
                    Coverage(fleet.capacity.collect().value, incident)
                } else {
                    EvidenceFacts(incident, clock)
                }
                SectionHeading("Next useful action")
                NextAction(fleet, detail.plans ?: emptyList(), item?.control, snapshot, clock, wide)
                Closing(wide)
            }
            val journal: @Composable () -> Unit = { Journal(fleet, detail.actions ?: emptyList()) }
            Head(incident, item, attention, clock, wide)
            if (wide) {
                val rule = Palette.rule
                // One rule between the columns, as tall as the taller of them.
                Row(Modifier.fillMaxWidth().drawBehind { drawLine(rule, Offset(size.width / 2, 0f), Offset(size.width / 2, size.height), 1.dp.toPx()) }) {
                    Column(Modifier.weight(1f)) { cause() }
                    Column(Modifier.weight(1f)) {
                        journal()
                        Opened(incident)
                    }
                }
            } else {
                cause()
                journal()
            }
        } else if (wide && fleet.incident(incidentID).collect().freshness.missed > 0) {
            Notice(Glyph.triangle, "The incident could not be read", "The collector did not answer for it; it may have closed.")
        }
    }
}

/** What was tried for the incident: each action with its first steps, and the way to its own screen. */
@Composable
private fun Journal(fleet: Fleet, actions: List<Action>) {
    val navigator = LocalApp.current.navigator
    SectionHeading("Action journal", if (actions.size == 1) Format.shortAction(actions[0].actionID) else "${actions.size}")
    if (actions.isEmpty()) EmptyRow("No action is recorded against this incident.", Glyph.ring, Tone.neutral)
    for (action in actions) {
        Box(
            Modifier.fillMaxWidth().heightIn(min = 44.dp)
                .clickable(role = Role.Button) { navigator.push(Route.Action(action.actionID)) }
                .padding(start = LocalInset.current, end = LocalInset.current, top = 14.dp),
        ) {
            Text(
                buildAnnotatedString {
                    append(action.title + " · ")
                    withStyle(SpanStyle(color = Palette.violetText)) { append(action.state.replace("_", " ")) }
                },
                style = Type.body,
            )
        }
        ActionSteps(fleet, action.actionID, action, brief = true)
    }
}

/** When the incident opened and on what, under the journal of what was tried since. */
@Composable
private fun Opened(incident: Incident) {
    PlainRow(Glyph.dash, Tone.neutral, Modifier.semantics(mergeDescendants = true) {}) {
        Text("Incident opened", style = Type.rowTitle)
        Text(
            listOfNotNull(incident.firstSeenAt?.let { Format.clock(it) }, OperationsBoard.opening(incident.kind)).joinToString(" · "),
            style = Type.detail,
        )
    }
}

/** "pool offline" as Swift's `capitalized` writes it: every word's first letter up, the rest down. */
private fun capitalized(text: String): String =
    text.split(" ").joinToString(" ") { word -> word.lowercase().replaceFirstChar(Char::uppercase) }

@Composable
private fun Head(incident: Incident, item: Attention.Item?, attention: Attention?, clock: Clock, wide: Boolean) {
    val open = incident.lifecycle == "open"
    val kind = incident.kind.replace("_", " ")
    Column(Modifier.fillMaxWidth().padding(horizontal = LocalInset.current, vertical = 16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
        Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            Chip(kind, Glyph(item?.glyph ?: "triangle"), Tone(item?.tone ?: "orange"))
            Chip(if (open) "open ${clock.since(incident.firstSeenAt)}" else "${incident.lifecycle ?: "closed"} ${clock.since(incident.clearedAt)} ago")
        }
        val headline = item?.headline ?: item?.title ?: capitalized(kind)
        Text(
            codeString(headline, if (wide) FontWeight.Medium else FontWeight.SemiBold),
            Modifier.semantics { heading() },
            style = if (wide) Type.headline.copy(fontSize = 28.sp, lineHeight = 36.sp) else Type.headline.copy(fontWeight = FontWeight.SemiBold),
        )
        // Beside the list, the list's own bar says how current the evidence is.
        if (!wide) Text(evidence(attention, clock), style = Type.caption, color = Palette.secondary)
    }
    Hairline()
}

private fun evidence(attention: Attention?, clock: Clock): String {
    val parts = mutableListOf("Evidence committed ${clock.since(attention?.committedAt)} ago")
    val sources = attention?.sources
    val reporting = sources?.reporting
    val expected = sources?.expected
    if (reporting != null && expected != null) {
        val silent = (sources.silent ?: emptyList()).joinToString(", ") { "$it agent silent" }
        parts.add("sources $reporting of $expected" + if (silent.isEmpty()) "" else " ($silent)")
    }
    return parts.joinToString(" · ")
}

/** Every incident the item groups, as Operations lists them now; this one alone until that is read. */
private fun members(incidentID: String, item: Attention.Item?, operations: OperationsView?, incident: Incident): List<Incident> {
    val ids = item?.incidentIDs ?: listOf(incidentID)
    val found = (operations?.incidents ?: emptyList()).filter { ids.contains(it.incidentID) }
    return found.ifEmpty { listOf(incident) }
}

@Composable
private fun Closing(wide: Boolean) {
    Row(
        Modifier.fillMaxWidth().padding(horizontal = LocalInset.current, vertical = 14.dp),
        horizontalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        GlyphMark(Glyph.triangle, Tone.orange, 12.dp, Modifier.padding(top = 3.dp))
        Text(
            // Each as its rendering words it: the phone's Incident, the tablet's Operations.
            if (wide) {
                "Operator-attested terminal means execution and recovery remain unverified. Closing this by hand " +
                    "does not qualify the lane."
            } else {
                "This incident closes on evidence, not on a receipt. An agent receipt or an online " +
                    "registration does not establish that service is restored."
            },
            style = Type.detail,
        )
    }
    Hairline()
}

/** A fact whose value is plain text: backticks in it are the collector's own and are not code marks. */
@Composable
private fun PlainFact(name: String, value: String, mono: Boolean = false) {
    FactRow(name) { Text(value, style = if (mono) Type.body.mono else Type.body, textAlign = TextAlign.End) }
}

/** A pool incident's facts: the pool, the runners behind it, what waits on it and the pull requests held. */
@Composable
private fun PoolFacts(pool: String, snapshot: Snapshot, members: List<Incident>, repo: String?) {
    val navigator = LocalApp.current.navigator
    val row = snapshot.pools.firstOrNull { it.name == pool }
    val runners = snapshot.runners.filter { (row?.runners ?: emptyList()).contains(it.name) }
    PlainFact("Pool", row?.let { "registered ${it.registered ?: 0} · online ${it.online ?: 0}" } ?: "not in the snapshot")
    for (runner in runners) {
        val reason = runner.offlineReason ?: ""
        PlainFact("Runner", runner.name + (runner.alias?.let { " on $it" } ?: "") + if (reason.isEmpty()) "" else ", $reason")
    }
    FactRow("Waiting") {
        val waiting = row?.waiting ?: 0
        Text(
            "$waiting ${if (waiting == 1L) "job" else "jobs"}" + (row?.oldestWait?.let { ", oldest ${Span.text(it)}" } ?: ""),
            Modifier.heightIn(min = 24.dp).clickable(role = Role.Button) { navigator.open(Deeplink(Destination.jobs)) },
            style = Type.body, color = Palette.blueText, textAlign = TextAlign.End,
        )
    }
    val held = pulls(members, repo)
    if (held.isNotEmpty()) PlainFact("PRs held", held.joinToString(", "))
}

/** "#1340, #1347, curator #212": this incident's repository bare, the others by name. */
private fun pulls(members: List<Incident>, repo: String?): List<String> {
    val seen = mutableListOf<String>()
    // This incident's repository first, as the rendering lists them.
    for (incident in members.sortedBy { if (it.resource["repo"].string == repo) 0 else 1 }) {
        val rows = incident.impact["prs"].array ?: continue
        for (row in rows) {
            val pair = row.array?.takeIf { it.size == 2 } ?: continue
            val name = pair[0].string ?: continue
            val number = pair[1].string ?: continue
            val text = if (name == repo) number else "${Format.shortRepo(name)} $number"
            if (!seen.contains(text)) seen.add(text)
        }
    }
    return seen
}

/**
 * How many physical hosts stand behind the incident's pool, when the capacity view knows and the
 * answer is one: losing that host is losing the pool.
 */
@Composable
private fun Coverage(capacity: CapacityView?, incident: Incident) {
    val row = capacity?.items?.firstOrNull {
        it.repo == incident.resource["repo"].string &&
            JsonArray((it.labels ?: emptyList()).map { label -> JsonPrimitive(label) }) == incident.resource["labels"]
    }
    if (row != null && row.knownPhysicalHosts == 1L) {
        FactRow("Coverage") {
            StateWord(Glyph.triangle, Tone.orange, "hangs on one physical host" + (row.hostExcerpt?.firstOrNull()?.let { ", $it" } ?: ""))
        }
    }
}

/** Any other incident: what its resource is and when its evidence was last confirmed. */
@Composable
private fun EvidenceFacts(incident: Incident, clock: Clock) {
    incident.resource["agent"].string?.let { PlainFact("Agent", it, mono = true) }
    incident.resource["host"].string?.let { PlainFact("Host", it, mono = true) }
    incident.evidence["last_received_at"].long?.let { PlainFact("Last report", "${clock.since(it, precise = true)} ago") }
    PlainFact("Evidence", incident.evidenceQuality ?: "unknown")
    PlainFact("Last confirmed", "${clock.since(incident.lastConfirmedAt)} ago")
}

@Composable
private fun NextAction(
    fleet: Fleet,
    plans: List<IncidentDetail.Plan>,
    control: Attention.Control?,
    snapshot: Snapshot?,
    clock: Clock,
    wide: Boolean,
) {
    val navigator = LocalApp.current.navigator
    // On the tablet the buttons sit side by side at their own width, with the way to the waiting jobs.
    val waiting: @Composable () -> Unit = {
        FleetButton("Open waiting jobs", { navigator.open(Deeplink(Destination.jobs)) }, kind = ButtonKind.outline)
    }
    if (plans.isEmpty()) {
        Column(Modifier.fillMaxWidth().padding(horizontal = LocalInset.current, vertical = 14.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            Text(
                if (control == null) "Nothing here can act on it" else "${control.title ?: "A control"} is offered by its owner",
                style = Type.rowTitle.copy(fontWeight = FontWeight.SemiBold),
            )
            Text(
                "No guarded recovery is registered for this incident's runners" +
                    if (control == null) "." else ", so no plan with checked preconditions exists. The control is unguarded.",
                style = Type.detail,
            )
            if (control != null) {
                Row(horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                    ControlOffer(control.title ?: control.action, if (wide) Modifier else Modifier.fillMaxWidth(), FleetIcon.play, ButtonKind.primary) {
                        ControlSpecs.offered(control, snapshot, it)
                    }
                    if (wide) waiting()
                }
            }
        }
        Hairline()
    }
    for (plan in plans) PlanBlock(fleet, plan, clock, if (wide) waiting else null)
}

@Composable
private fun PlanBlock(fleet: Fleet, plan: IncidentDetail.Plan, clock: Clock, beside: (@Composable () -> Unit)?) {
    val feed = fleet.recoveryPlan(plan.resourceID)
    Watch(listOf(feed))
    val state = feed.collect()
    val current = state.value
    val operation = if (plan.operation == "start_vm") "start" else (plan.operation ?: "recovery").replace("_", " ")
    Column(Modifier.fillMaxWidth().padding(horizontal = LocalInset.current, vertical = 14.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
        Text("Guarded $operation of ${plan.name ?: plan.resourceID}", style = Type.rowTitle.copy(fontWeight = FontWeight.SemiBold))
        if (current != null) {
            val refusals = current.refusals?.size ?: 0
            Text(
                listOf(
                    (current.effect ?: "").trim { it == '.' || it == ' ' },
                    "Plan is current for ${clock.until(current.validUntil)}",
                    "policy ${current.mode ?: "unknown"}",
                    if (refusals == 0) "no refusals" else "$refusals refusals",
                ).filter(String::isNotEmpty).joinToString(" · "),
                style = Type.detail,
            )
        } else if (state.freshness.missed > 0) {
            Text("The plan could not be read.", style = Type.detail, color = Palette.orangeText)
        }
        Row(horizontalArrangement = Arrangement.spacedBy(10.dp)) {
            ControlOffer("Review recovery plan", if (beside == null) Modifier.fillMaxWidth() else Modifier, kind = ButtonKind.primary) {
                ControlSpecs.guardedStart(plan, current = { fleet.recoveryPlan(plan.resourceID).value }, clock = clock, account = it)
            }
            beside?.invoke()
        }
    }
    Hairline()
}
