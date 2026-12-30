package tv.plurx.cifleet.jobs

import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.withStyle
import androidx.compose.ui.unit.dp
import tv.plurx.cifleet.LocalApp
import tv.plurx.cifleet.control.ControlOffer
import tv.plurx.cifleet.control.ControlSpecs
import tv.plurx.cifleet.more.EffortControls
import tv.plurx.cifleet.core.model.PullRequest
import tv.plurx.cifleet.core.model.Attention
import tv.plurx.cifleet.core.model.Snapshot
import tv.plurx.cifleet.core.model.deferral
import tv.plurx.cifleet.core.model.form
import tv.plurx.cifleet.core.model.RunnerState
import tv.plurx.cifleet.core.model.state
import tv.plurx.cifleet.core.nav.Deeplink
import tv.plurx.cifleet.core.nav.Destination
import tv.plurx.cifleet.core.nav.Route
import tv.plurx.cifleet.core.text.Format
import tv.plurx.cifleet.fleet.glyph
import tv.plurx.cifleet.fleet.tone
import tv.plurx.cifleet.shell.FleetBar
import tv.plurx.cifleet.shell.IdentifierMenu
import tv.plurx.cifleet.shell.ScreenFrame
import tv.plurx.cifleet.shell.collect
import tv.plurx.cifleet.theme.ButtonKind
import tv.plurx.cifleet.theme.Chip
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
import tv.plurx.cifleet.theme.RowFrame
import tv.plurx.cifleet.theme.SectionHeading
import tv.plurx.cifleet.theme.StateWord
import tv.plurx.cifleet.theme.Tone
import tv.plurx.cifleet.theme.Type
import tv.plurx.cifleet.theme.mono

/** Why one job waits, what it holds up and what would clear it (png/AndroidWhyWaiting.png). */
@Composable
fun WaitingJobScreen(jobID: Long) {
    val navigator = LocalApp.current.navigator
    ScreenFrame(
        bar = { _, _ ->
            FleetBar("Why waiting", back = true) {
                IdentifierMenu("job ID", jobID.toString(), Deeplink(Destination.jobs, listOf(Route.Job(jobID))))
            }
        },
        needs = { listOf(it.snapshot) },
        footer = { fleet, _ ->
            // The screen ends in what can be done, held at the bottom as the rendering has it: the
            // control the cause's owner offers, the incident that tracks the cause, and cancelling the run.
            val attention = fleet.attention.collect().value
            val job = attention?.waiting?.jobs?.firstOrNull { it.jobID == jobID } ?: return@ScreenFrame
            val cause = attention.items.firstOrNull { (it.jobIDs ?: emptyList()).contains(jobID) }
            val snapshot = fleet.snapshot.collect().value
            Hairline()
            Column(
                Modifier.fillMaxWidth().background(Palette.canvas).padding(horizontal = 16.dp, vertical = 10.dp),
                verticalArrangement = Arrangement.spacedBy(6.dp),
            ) {
                val control = cause?.control
                if (control != null) {
                    ControlOffer(control.title ?: control.action, Modifier.fillMaxWidth(), FleetIcon.play, ButtonKind.primary, 50.dp) {
                        ControlSpecs.offered(control, snapshot, it)
                    }
                }
                Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                    if (cause != null) {
                        FleetButton(
                            "Open incident", { navigator.push(Route.Incident(cause.id)) },
                            Modifier.weight(1f).testTag("job.incident"), ButtonKind.text,
                        )
                    }
                    val run = job.runID
                    if (run != null) {
                        ControlOffer("Cancel run $run", Modifier.weight(1f), kind = ButtonKind.text) { ControlSpecs.cancelRun(job, it) }
                    }
                }
            }
        },
    ) { fleet, clock ->
        val attention = fleet.attention.collect().value
        val feed = fleet.snapshot.collect()
        val snapshot = feed.value
        val job = attention?.waiting?.jobs?.firstOrNull { it.jobID == jobID }
        if (job != null) {
            val verdict = snapshot?.let { (it.jobs.waiting + it.jobs.blocked).firstOrNull { waiting -> waiting.jobID == jobID } }
            Head(job, clock)
            if (snapshot != null && verdict != null) {
                EligibleRunners(verdict, snapshot)
                AsksFor(verdict.runsOn ?: emptyList())
                HoldingUp(verdict, snapshot)
            }
            val number = (job.pr ?: verdict?.pr)?.removePrefix("#")?.toLongOrNull()
            if (number != null && number > 0) {
                val repo = job.repo ?: verdict?.repo
                SectionHeading("Pull request", trailing = repo.orEmpty() + " #$number")
                EffortControls(snapshot?.attribution(repo, number), feed.freshness)
            }
            SectionHeading("What to do")
            val advice = job.advice
            if (!advice.isNullOrEmpty()) {
                Text(advice, Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 14.dp), style = Type.body, color = Palette.secondary)
            }
        } else if (attention != null) {
            Notice(
                Glyph.check, "This job is no longer waiting",
                "It started, finished or was cancelled since this screen was opened.", Tone.blue,
            )
        }
    }
}

@Composable
private fun Head(job: Attention.Job, clock: Clock) {
    Column(Modifier.fillMaxWidth().padding(start = 16.dp, end = 16.dp, top = 18.dp, bottom = 18.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
        Chip(job.label ?: job.kind, Glyph(job.glyph), Tone(job.tone))
        Text(job.name, Modifier.semantics { heading() }, style = Type.headline.mono.copy(fontWeight = FontWeight.SemiBold))
        Text(
            buildAnnotatedString {
                withStyle(SpanStyle(color = Palette.secondary)) {
                    append(
                        listOfNotNull(job.repo, job.pr?.let { "PR $it" }, job.runID?.let { "run $it" }, "waiting").joinToString(" · ") + " ",
                    )
                }
                withStyle(SpanStyle(fontFamily = FontFamily.Monospace, color = Palette.text)) { append(clock.since(job.since)) }
            },
            style = Type.detail,
        )
        val headline = job.headline
        if (!headline.isNullOrEmpty()) {
            CodeText(headline, Modifier.padding(top = 6.dp), style = Type.rowTitle.copy(fontWeight = FontWeight.Normal))
        }
    }
    Hairline()
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun EligibleRunners(job: Snapshot.Job, snapshot: Snapshot) {
    val navigator = LocalApp.current.navigator
    val names = job.eligible ?: emptyList()
    val runners = snapshot.runners.filter { names.contains(it.name) }
    SectionHeading("Eligible runners", "${names.size} of ${snapshot.counts?.registered ?: snapshot.runners.size}")
    if (names.isEmpty()) EmptyRow("No registered runner can take it.", Glyph.diamond, Tone.orange)
    for (runner in runners) {
        val state = runner.state
        NavigationRow(
            { navigator.push(Route.Host(runner.alias ?: runner.name)) },
            Modifier.semantics(mergeDescendants = true) {},
            glyph = state.glyph, tone = state.tone,
        ) {
            // Title and state word on one line when they fit, else the word under the title.
            FlowRow(horizontalArrangement = Arrangement.spacedBy(12.dp), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                Text(
                    runner.name + (runner.alias?.let { " on $it" } ?: ""),
                    style = Type.rowTitle,
                )
                StateWord(state.glyph, state.tone, state.label, style = Type.caption.copy(fontWeight = FontWeight.Medium))
            }
            CodeText(detail(runner, snapshot), style = Type.detail, color = Palette.secondary)
        }
    }
}

/** What the runner's owner says of it: its VM's state when it is one, else its offline reason. */
private fun detail(runner: Snapshot.Runner, snapshot: Snapshot): String {
    val host = snapshot.hosts.firstOrNull { it.alias == runner.alias }
    val vm = runner.vm
    val status = if (vm != null) host?.vms?.firstOrNull { it.name == vm }?.status else null
    if (vm != null && status != null && status.lowercase() != "running") {
        return "Incus VM `$vm` is ${status.lowercase()}." + (runner.deferral()?.let { " $it" } ?: "")
    }
    if (runner.state == RunnerState.offline || runner.state == RunnerState.drained || runner.state == RunnerState.drainRequested) {
        val reason = runner.offlineReason ?: ""
        return if (reason.isEmpty()) "Offline at the forge." else reason.replaceFirstChar(Char::uppercase) + "."
    }
    return listOf(runner.form ?: "", Format.pool(runner.labels)).filter(String::isNotEmpty).joinToString(" · ")
}

@Composable
private fun AsksFor(labels: List<String>) {
    SectionHeading("Asks for")
    Row(
        Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()).padding(horizontal = 16.dp, vertical = 12.dp)
            .clearAndSetSemantics { contentDescription = "Asks for " + labels.joinToString(", ") },
        horizontalArrangement = Arrangement.spacedBy(8.dp),
    ) {
        for (label in labels) {
            Row(
                Modifier.heightIn(min = 26.dp).border(1.dp, Palette.outline, RoundedCornerShape(5.dp)).padding(horizontal = 8.dp),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(6.dp),
            ) {
                GlyphMark(Glyph.check, Tone.blue, 10.dp)
                Text(label, style = Type.caption.mono, color = Palette.text, maxLines = 1, softWrap = false)
            }
        }
    }
    Hairline()
}

/** The flags the classifier can raise on a waiting job, and how each reads when it is not raised. */
private val flags = listOf(
    Triple("superseded", "superseded", "not superseded"),
    Triple("dead_on_pickup", "dead on pickup", "not dead on pickup"),
    Triple("loaded_host", "loaded host", "no loaded host"),
)

@Composable
private fun HoldingUp(job: Snapshot.Job, snapshot: Snapshot) {
    val behind = snapshot.jobs.blocked.filter { it.runID == job.runID && (it.needs ?: emptyList()).contains(job.name) }
    val pull = (snapshot.prs ?: emptyList()).firstOrNull { it.repo == job.repo && it.number?.let { number -> "#$number" } == job.pr }
    val navigator = LocalApp.current.navigator
    SectionHeading("Holding up")
    if (behind.isEmpty()) {
        RowFrame(Modifier.semantics(mergeDescendants = true) {}) {
            Dash()
            Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                Text("No job in this run needs it", style = Type.rowTitle)
            }
        }
    }
    // One row per blocked job, each opening that job's own screen.
    for (blocked in behind) {
        NavigationRow(
            { navigator.push(Route.Job(blocked.jobID)) },
            Modifier.semantics(mergeDescendants = true) {}.testTag("job.blocked"),
            glyph = Glyph.dash,
        ) {
            Text(blocked.name, style = Type.rowTitle.mono)
            Text("Blocked behind this job." + (checks(pull)?.let { " $it" } ?: ""), style = Type.detail)
        }
    }
    RowFrame(Modifier.semantics(mergeDescendants = true) {}) {
        Dash()
        Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(2.dp)) {
            Text("Flags", style = Type.rowTitle)
            Text(
                flags.joinToString(" · ") { (key, raised, clear) -> if ((job.flags ?: emptyList()).contains(key)) raised else clear }
                    .replaceFirstChar(Char::uppercase),
                style = Type.detail,
            )
        }
    }
}

/** The dash in the mark's column: nothing here to tick. */
@Composable
private fun Dash() {
    Box(Modifier.width(18.dp).padding(top = 11.dp).clearAndSetSemantics {}, contentAlignment = Alignment.TopCenter) {
        Box(Modifier.width(10.dp).height(2.dp).background(Palette.tertiary))
    }
}

/** The pull request's required checks, when the collector has loaded it. */
private fun checks(pull: PullRequest?): String? {
    val passed = pull?.checks?.passed ?: return null
    val total = pull.checks?.total ?: return null
    return "PR #${pull.number ?: 0}: required checks $passed of $total."
}
