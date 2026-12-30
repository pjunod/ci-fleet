package tv.plurx.cifleet.fleet

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.withStyle
import androidx.compose.ui.unit.dp
import tv.plurx.cifleet.LocalApp
import tv.plurx.cifleet.control.ControlOffer
import tv.plurx.cifleet.control.ControlSpecs
import tv.plurx.cifleet.core.control.isCordon
import tv.plurx.cifleet.core.model.Brief
import tv.plurx.cifleet.core.model.ClaimsView
import tv.plurx.cifleet.core.model.ControllerInbox
import tv.plurx.cifleet.core.model.RunnerState
import tv.plurx.cifleet.core.model.Snapshot
import tv.plurx.cifleet.core.model.deferral
import tv.plurx.cifleet.core.model.form
import tv.plurx.cifleet.core.model.get
import tv.plurx.cifleet.core.model.state
import tv.plurx.cifleet.core.model.string
import tv.plurx.cifleet.core.nav.Deeplink
import tv.plurx.cifleet.core.nav.Destination
import tv.plurx.cifleet.core.nav.Route
import tv.plurx.cifleet.core.text.Format
import tv.plurx.cifleet.core.text.Span
import tv.plurx.cifleet.shell.BarAction
import tv.plurx.cifleet.shell.FleetBar
import tv.plurx.cifleet.shell.IdentifierMenu
import tv.plurx.cifleet.shell.ScreenFrame
import tv.plurx.cifleet.shell.collect
import tv.plurx.cifleet.theme.ButtonKind
import tv.plurx.cifleet.theme.Clock
import tv.plurx.cifleet.theme.CodeText
import tv.plurx.cifleet.theme.EmptyRow
import tv.plurx.cifleet.theme.FleetButton
import tv.plurx.cifleet.theme.FleetIcon
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.GlyphMark
import tv.plurx.cifleet.theme.Hairline
import tv.plurx.cifleet.theme.NavigationRow
import tv.plurx.cifleet.theme.Notice
import tv.plurx.cifleet.theme.Palette
import tv.plurx.cifleet.theme.SectionHeading
import tv.plurx.cifleet.theme.StateWord
import tv.plurx.cifleet.theme.Swatch
import tv.plurx.cifleet.theme.Tone
import tv.plurx.cifleet.theme.Type
import tv.plurx.cifleet.theme.hatch
import tv.plurx.cifleet.theme.mono
import kotlinx.serialization.json.JsonPrimitive
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.geometry.Offset
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.width
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.sp
import tv.plurx.cifleet.core.model.Attention
import tv.plurx.cifleet.shell.LocalPane
import tv.plurx.cifleet.shell.Pane
import tv.plurx.cifleet.theme.LocalInset
import tv.plurx.cifleet.theme.PlainRow

/**
 * One host (png/AndroidHost.png): its memory, what holds it, and its runners with the controls each
 * offers. A control is drawn when the runner's owner offers it and goes through the confirm sheet.
 */
@Composable
fun HostScreen(name: String) {
    /** Seconds since the snapshot was built: an agent's age in it has grown by that much. */
    fun lag(snapshot: Snapshot?, clock: Clock): Long {
        val now = clock.now ?: return 0
        val generated = snapshot?.generated ?: return 0
        return maxOf(0, now - generated)
    }
    // Beside the tablet's list it has no bar and two columns (png/ipad-fleet.png); pushed, it is the phone's screen.
    val pane = LocalPane.current
    val wide = pane?.side == Pane.Side.detail && pane.root
    ScreenFrame(
        bar = { fleet, clock ->
            if (wide) return@ScreenFrame
            val snapshot = fleet?.snapshot?.collect()?.value
            val host = snapshot?.hosts?.firstOrNull { it.name == name }
            val state = fleet?.attention?.collect()?.value?.hosts?.firstOrNull { it.name == name }
            val parts = mutableListOf<String>()
            if (host?.cloud == true) {
                parts.add("Owned by the overflow scaler")
            } else if (host?.agentAge != null) {
                parts.add("Agent reported ${Span.text(host.agentAge!! + lag(snapshot, clock))} ago")
            } else if (host != null) {
                parts.add("Agent not reporting")
            }
            host?.metrics?.memTotal?.let { parts.add(Format.gib(it)) }
            host?.metrics?.cpuCores?.let { parts.add("$it CPU") }
            FleetBar(state?.shown ?: name, parts.joinToString(" · ").ifEmpty { null }, mono = true, back = true) {
                IdentifierMenu("host name", name, Deeplink(Destination.fleet, listOf(Route.Host(name))))
            }
        },
        needs = { listOf(it.snapshot, it.brief, it.claims, it.intents, it.inbox) },
    ) { fleet, clock ->
        val snapshot = fleet.snapshot.collect().value
        val host = snapshot?.hosts?.firstOrNull { it.name == name }
        val state = fleet.attention.collect().value?.hosts?.firstOrNull { it.name == name }
        // What needs a decision first: a drain not confirmed, then what is offline, working, idle, stopped.
        val runners = (snapshot?.runners ?: emptyList()).filter { it.alias == (host?.alias ?: name) }
            .sortedWith(compareBy({ it.state.rank }, { it.name }))
        // "drain requested on 1 of 3 runners" (png/AndroidHost.png): the host's state word with how far it reaches.
        val word = state?.let { said ->
            val draining = runners.count { it.draining == true }
            if (said.state == "drain_requested" && draining > 0) "${said.label} on $draining of ${runners.size} ${if (runners.size == 1) "runner" else "runners"}" else said.label
        }
        if (wide) {
            // The control most lately asked of one of its runners.
            val journal = runners.mapNotNull { it.pause }.filter { it.actionID != null }.maxByOrNull { it.at ?: 0 }?.actionID
            PaneHead(name, state, word, host, runners.size, lag(snapshot, clock), journal)
        } else if (state != null) {
            StateWord(Glyph(state.glyph), Tone(state.tone), word ?: state.label, Modifier.padding(start = LocalInset.current, end = LocalInset.current, top = 2.dp, bottom = 12.dp), Type.section, 12.dp)
            Hairline()
        }
        if (snapshot != null && host == null) {
            Notice(Glyph.triangle, "The collector does not know this host", "$name is not in the fleet snapshot.")
        }
        val row = fleet.brief.collect().value?.hosts?.firstOrNull { it.host == name }
        val claims = fleet.claims.collect().value
        val intents = fleet.intents.collect().value
        val inbox = fleet.inbox.collect().value
        val runnersSection: @Composable () -> Unit = {
            if (snapshot != null) {
                val probeAge = host?.agentAge?.let { it + lag(snapshot, clock) }
                SectionHeading("Runners", "drain or resume")
                if (runners.isEmpty()) EmptyRow("No runner is registered on this host.", Glyph.ring, Tone.neutral)
                for (runner in runners) {
                    fun labels(of: List<String>?) = (of ?: emptyList()).toSet() - "self-hosted"
                    RunnerBlock(
                        runner,
                        vmControls = (host?.vms ?: emptyList()).firstOrNull { it.name == runner.vm }?.controls ?: emptyList(),
                        job = snapshot.jobs.running.firstOrNull { it.runner == runner.name },
                        pool = snapshot.pools.firstOrNull { labels(it.labels) == labels(runner.labels) },
                        clock = clock, probeAge = probeAge,
                    )
                }
            }
        }
        if (wide) {
            // One rule between the columns, as tall as the taller of them.
            val rule = Palette.rule
            val aside = 300.dp
            Row(
                Modifier.fillMaxWidth().drawBehind {
                    val x = size.width - aside.toPx()
                    drawLine(rule, Offset(x, 0f), Offset(x, size.height), 1.dp.toPx())
                },
            ) {
                Column(Modifier.weight(1f)) { runnersSection() }
                Column(Modifier.width(aside)) {
                    if (row != null) MemorySection(row, heading = true)
                    HoldsSection(name, claims, intents, inbox, clock, title = "Holds")
                    RunningSection(snapshot?.jobs?.running?.filter { job -> runners.any { it.name == job.runner } } ?: emptyList(), clock)
                    if (host != null && host.cloud != true) {
                        Column(Modifier.padding(horizontal = LocalInset.current, vertical = 14.dp)) {
                            CordonControl(name, runners.size, claims, intents, inbox, clock)
                        }
                    }
                }
            }
        } else {
            if (row != null) MemorySection(row)
            HoldsSection(name, claims, intents, inbox, clock)
            runnersSection()
            if (host != null && host.cloud != true) {
                HostFoot { CordonControl(name, runners.size, claims, intents, inbox, clock) }
            }
        }
    }
}

/** One line across the pane: the host, its state, the agent line, and the way to its latest action. */
@Composable
private fun PaneHead(name: String, state: Attention.HostState?, word: String?, host: Snapshot.Host?, runners: Int, lag: Long, journal: String?) {
    val navigator = LocalApp.current.navigator
    val parts = mutableListOf<String>()
    if (host?.cloud == true) {
        parts.add("Owned by the overflow scaler")
    } else if (host?.agentAge != null) {
        parts.add("Agent reported ${Span.text(host.agentAge!! + lag)} ago")
    } else if (host != null) {
        parts.add("Agent not reporting")
    }
    // Beside the list the total heads the Memory section instead.
    host?.metrics?.cpuCores?.let { parts.add("$it CPU") }
    if (host != null && state?.state != "drain_requested") parts.add("$runners ${if (runners == 1) "runner" else "runners"}")
    Row(
        Modifier.fillMaxWidth().heightIn(min = 72.dp).padding(horizontal = LocalInset.current, vertical = 8.dp),
        verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        Text(
            state?.shown ?: name, Modifier.semantics { heading() },
            style = Type.headline.mono.copy(fontSize = 28.sp, lineHeight = 34.sp, fontWeight = FontWeight.Medium), maxLines = 1, softWrap = false,
        )
        if (state != null) StateWord(Glyph(state.glyph), Tone(state.tone), word ?: state.label)
        Text(parts.joinToString(" · "), Modifier.weight(1f), style = Type.caption, color = Palette.secondary, maxLines = 2)
        if (journal != null) {
            FleetButton("Action journal", { navigator.push(Route.Action(journal)) }, kind = ButtonKind.text, icon = FleetIcon.journal)
        }
    }
    Hairline()
}

// Memory

private class Part(val id: String, val bytes: Long, val color: Color, val hatched: Boolean = false)

/** Memory spoken for: what the agent measures in use, by owner, and what claims hold. */
@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun MemorySection(row: Brief.Host, heading: Boolean = false) {
    if (heading) SectionHeading("Memory", row.memTotal?.let { Format.gib(it) })
    val total = row.memTotal
    val committed = row.memCommitted
    if (total == null || total <= 0 || committed == null) {
        row.blocked.string?.let { Notice(Glyph.triangle, "Memory is not known", "This host takes no claim: $it.") }
        return
    }
    val used = row.memUsed ?: emptyMap()
    val parts = listOf(
        Part("CI jobs", used["ci"] ?: 0, Palette.blue), Part("plurx", used["plurx"] ?: 0, Palette.blueText),
        Part("claims", row.memClaimed ?: 0, Palette.violet, hatched = true), Part("other", used["other"] ?: 0, Palette.tertiary),
    ).filter { it.bytes > 0 }
    Column(Modifier.fillMaxWidth().padding(horizontal = LocalInset.current, vertical = 12.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        Row {
            Text("Memory", Modifier.weight(1f), style = Type.detail)
            Text("${Format.gib(committed, unit = false)} of ${Format.gib(total)}", style = Type.detail.mono, color = Palette.text)
        }
        Row(
            Modifier.fillMaxWidth().height(6.dp).clip(RoundedCornerShape(2.dp)).background(Palette.track).clearAndSetSemantics {},
            horizontalArrangement = Arrangement.spacedBy(2.dp),
        ) {
            for (part in parts) {
                Box(Modifier.weight(part.bytes.toFloat()).height(6.dp).then(if (part.hatched) Modifier.hatch(part.color) else Modifier.background(part.color)))
            }
            val free = total - parts.sumOf { it.bytes }
            if (free > 0) Spacer(Modifier.weight(free.toFloat()))
        }
    }
    Hairline()
    FlowRow(
        Modifier.fillMaxWidth().padding(horizontal = LocalInset.current, vertical = 10.dp),
        horizontalArrangement = Arrangement.spacedBy(14.dp), verticalArrangement = Arrangement.spacedBy(6.dp),
    ) {
        for (part in parts) {
            Row(Modifier.semantics(mergeDescendants = true) {}, verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                Swatch(part.color, part.hatched)
                Text("${part.id} ${Format.gib(part.bytes, unit = false)}", style = Type.legend)
            }
        }
        // What admission would grant, after its margin and each runner's bound: not total minus used.
        row.leftMemory?.let { Text("room for claims ${Format.gib(maxOf(0, it))}", style = Type.legend, color = Palette.text) }
    }
    Hairline()
}

// Holds

@Composable
private fun HoldsSection(host: String, claims: ClaimsView?, intents: ClaimsView?, inbox: ControllerInbox?, clock: Clock, title: String = "Holds on this host") {
    val navigator = LocalApp.current.navigator
    val resource = "host:$host"
    // Claims hold its room; a change declared on it (a cordon is one) holds the host itself.
    val held = ((claims?.active ?: emptyList()) + (intents?.active ?: emptyList())).filter { (it.resources ?: emptyList()).contains(resource) }
    val waiting = (inbox?.open ?: emptyList()).filter { it.kind == "intent" && (it.resources ?: emptyList()).contains(resource) }
    val known = claims != null && intents != null && inbox != null
    SectionHeading(title, if (known) "${held.size + waiting.size}" else "–")
    if (known && held.isEmpty() && waiting.isEmpty()) EmptyRow("Nothing holds this host.", Glyph.ring, Tone.neutral)
    for (claim in held) {
        NavigationRow(
            { navigator.open(Deeplink(Destination.coordination)) }, Modifier.semantics(mergeDescendants = true) {},
            glyph = if (claim.kind == "host") Glyph.dot else Glyph.pause, tone = if (claim.kind == "host") Tone.blue else Tone.orange,
            chevron = false,
        ) {
            CodeText(
                "${if (claim.kind == "host") "Claim" else "Change"} `${Format.shortClaim(claim.id)}`" + (claim.purpose?.let { " · $it" } ?: ""),
                style = Type.rowTitle,
            )
            Text(
                listOf(Format.holder(claim.holder), Format.need(claim.need?.memoryMiB, claim.need?.cpus), "${clock.until(claim.expiresAt)} left")
                    .filter(String::isNotEmpty).joinToString(" · "),
                style = Type.detail,
            )
        }
    }
    for (request in waiting) {
        NavigationRow(
            { navigator.open(Deeplink(Destination.coordination, listOf(Route.Request(request.id)))) },
            Modifier.semantics(mergeDescendants = true) {}, glyph = Glyph.dashedRing, tone = Tone.violet, chevron = false,
        ) {
            Text("Change waiting" + (request.summary?.let { " · $it" } ?: ""), style = Type.rowTitle)
            Text(
                listOf(
                    Format.holder(request.requester),
                    if (request.detail["intent"]["disruptive"] == JsonPrimitive(true)) "disruptive" else "",
                    if (request.state == "pending") "pending controller approval" else request.state,
                ).filter(String::isNotEmpty).joinToString(" · "),
                style = Type.detail,
            )
        }
    }
}

// Running here

/** The jobs running on this host's runners, as the iPad's pane lists them. */
@Composable
private fun RunningSection(jobs: List<Snapshot.Job>, clock: Clock) {
    SectionHeading("Running here", "${jobs.size}")
    if (jobs.isEmpty()) EmptyRow("No job is running here.", Glyph.ring, Tone.neutral)
    for (job in jobs) {
        PlainRow(Glyph.dot, Tone.blue, Modifier.semantics(mergeDescendants = true) {}) {
            Text(job.name, style = Type.rowTitle.mono)
            // "plurx #1352 · runner 60 · 11 min, p50 17"
            val run = listOf(Format.shortRepo(job.repo), job.pr ?: "").filter(String::isNotEmpty).joinToString(" ")
            val time = job.started?.let { clock.since(it) + (job.p50?.let { p50 -> ", p50 ${Span.text(p50)}" } ?: "") } ?: ""
            Text(listOf(run, job.runner ?: "", time).filter(String::isNotEmpty).joinToString(" · "), style = Type.detail)
        }
    }
}

// Runners

@Composable
private fun RunnerBlock(
    runner: Snapshot.Runner,
    /** What the host offers on the VM this runner is, when it is one. */
    vmControls: List<String>,
    job: Snapshot.Job?,
    pool: Snapshot.Pool?,
    clock: Clock,
    probeAge: Long?,
) {
    val navigator = LocalApp.current.navigator
    val state = runner.state
    var showsWhyIdle by remember { mutableStateOf(false) }

    /** "Drain requested 09:15 by operator: kernel update.", as far as the marker and the journal say. */
    fun requested(verb: String): String? {
        val pause = runner.pause ?: return null
        var text = verb
        pause.at?.let { text += " ${Format.clock(it)}" }
        pause.by?.let { text += " by $it" }
        pause.reason?.let { text += ": $it" }
        return if (text == verb) null else "$text."
    }
    val probe = probeAge?.let { "Probe ${Span.text(it)} ago." }
    val busyLine = if (job == null) {
        if ((runner.busy ?: 0) > 0) "Busy at last probe." else null
    } else {
        var text = "Busy at last probe with " + listOf(Format.shortRepo(job.repo), job.pr ?: "", job.name).filter(String::isNotEmpty).joinToString(" ")
        job.started?.let { text += ", ${clock.since(it)} in" }
        job.p50?.let { text += ", p50 ${Span.text(it)}" }
        "$text."
    }
    val lead = if (state == RunnerState.drainRequested) "Not confirmed stopped." else ""
    val rest = when (state) {
        RunnerState.drainRequested -> listOfNotNull(requested("Drain requested"), busyLine, "It can still accept a job until the unit stops.")
        RunnerState.drained -> listOfNotNull(
            runner.pause?.confirmedAt?.let { "Stopped, confirmed ${Format.clock(it)}." } ?: "Stopped. The collector did not see when.",
            requested("Paused"),
        )
        RunnerState.offline -> listOfNotNull(
            runner.offlineReason?.takeIf { it.isNotEmpty() }?.let { it.replaceFirstChar(Char::uppercase) + "." } ?: "Offline at the forge.",
            runner.deferral(),
        )
        RunnerState.busy -> listOfNotNull(probe, busyLine)
        RunnerState.idle -> listOfNotNull(probe, runner.idleSince?.let { "No job since ${Format.clock(it)}." })
    }.joinToString(" ")

    Column(Modifier.fillMaxWidth().padding(horizontal = LocalInset.current, vertical = 14.dp).testTag("host.runner.${runner.name}")) {
        Row(horizontalArrangement = Arrangement.spacedBy(10.dp)) {
            Text(runner.name, Modifier.weight(1f).alignByBaseline(), style = Type.runner)
            StateWord(state.glyph, if (state == RunnerState.drained) Tone.neutral else state.tone, state.label, Modifier.alignByBaseline())
        }
        // "ci-nonvoter-heavy-amd64 · Incus VM plurx-heavy-60": the pool in the monospaced face.
        Text(
            buildAnnotatedString {
                withStyle(SpanStyle(fontFamily = FontFamily.Monospace)) { append(Format.pool(runner.labels)) }
                runner.form?.let { append(" · $it") }
            },
            Modifier.padding(top = 3.dp), style = Type.caption,
        )
        Text(
            buildAnnotatedString {
                withStyle(SpanStyle(color = Palette.violetText)) { append(lead) }
                append(if (lead.isEmpty()) rest else " $rest")
            },
            Modifier.padding(top = 8.dp), style = Type.detail,
        )
        Row(Modifier.fillMaxWidth().padding(top = 12.dp), horizontalArrangement = Arrangement.spacedBy(10.dp), verticalAlignment = Alignment.CenterVertically) {
            val offered = runner.controls ?: emptyList()
            val vm = runner.vm
            when {
                offered.contains("resume") -> ControlOffer(
                    if (state == RunnerState.drainRequested) "Cancel drain" else "Resume", Modifier.weight(1f), FleetIcon.play,
                    if (state == RunnerState.drainRequested) ButtonKind.outline else ButtonKind.tonal,
                ) { ControlSpecs.resume(runner, probeAge, it) }
                offered.contains("drain") -> ControlOffer("Drain", Modifier.weight(1f), FleetIcon.drain) { ControlSpecs.drain(runner, pool, probeAge, it) }
                vmControls.contains("start_vm") && vm != null ->
                    ControlOffer("Start VM", Modifier.weight(1f), FleetIcon.play) { ControlSpecs.startVM(vm, runner, it) }
                else -> Text("Its owner offers no control now.", Modifier.weight(1f), style = Type.detail, color = Palette.tertiary)
            }
            val action = runner.pause?.actionID
            when {
                action != null -> FleetButton("Action journal", { navigator.push(Route.Action(action)) }, Modifier.weight(1f), ButtonKind.text, FleetIcon.journal)
                state == RunnerState.idle -> FleetButton("Why idle", { showsWhyIdle = !showsWhyIdle }, Modifier.weight(1f), ButtonKind.text)
                else -> Spacer(Modifier.weight(1f))
            }
        }
        if (showsWhyIdle) {
            val waiting = pool?.waiting ?: 0
            CodeText(
                when {
                    pool == null -> "The snapshot names no pool for this runner's labels."
                    waiting == 0L -> "Nothing waiting asks for `${pool.name}`."
                    else -> "$waiting waiting ${if (waiting == 1L) "job asks" else "jobs ask"} for `${pool.name}` and this runner has not taken one."
                },
                Modifier.padding(top = 8.dp), style = Type.detail,
            )
        }
    }
    Hairline()
}

@Composable
private fun HostFoot(cordon: @Composable () -> Unit) {
    Row(Modifier.fillMaxWidth().padding(horizontal = LocalInset.current, vertical = 12.dp), horizontalArrangement = Arrangement.spacedBy(10.dp)) {
        GlyphMark(Glyph.dashedRing, Tone.violet, 12.dp, Modifier.padding(top = 3.dp))
        Text(
            "Controls are refused when this host agent has not reported for 60 s. A drain is an intent: " +
                "it reads requested until the owning tool confirms the unit stopped.",
            style = Type.detail,
        )
    }
    Hairline()
    Column(Modifier.padding(horizontal = LocalInset.current, vertical = 14.dp)) { cordon() }
}

/**
 * The host's cordon as it stands, and the control that changes it: declare one, cancel the one that
 * holds the host, or withdraw the one still waiting behind other holds.
 */
@Composable
private fun CordonControl(
    host: String,
    runners: Int,
    claims: ClaimsView?,
    intents: ClaimsView?,
    inbox: ControllerInbox?,
    clock: Clock,
) {
    val waiting = (inbox?.open ?: emptyList()).filter { it.kind == "intent" }
    val cordon = intents?.active?.firstOrNull { it.isCordon(host) }
    val queued = waiting.firstOrNull { it.isCordon(host) }
    if (cordon != null) {
        Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
            StateWord(Glyph.pause, Tone.orange, "cordoned · ${clock.until(cordon.expiresAt)} left")
            ControlOffer("Cancel cordon", icon = FleetIcon.lockOpen, kind = ButtonKind.outline) { ControlSpecs.release(cordon, clock, it) }
        }
    } else if (queued != null) {
        Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
            StateWord(Glyph.dashedRing, Tone.violet, "cordon queued · waits for the holds in its way")
            ControlOffer("Withdraw cordon", kind = ButtonKind.outline) { ControlSpecs.withdrawCordon(queued, host, clock, it) }
        }
    } else {
        ControlOffer("Cordon $host", icon = FleetIcon.lock, kind = ButtonKind.outline) {
            ControlSpecs.cordon(host, (claims?.active ?: emptyList()) + (intents?.active ?: emptyList()), waiting, runners, it)
        }
    }
}
