package tv.plurx.cifleet.control

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.IntrinsicSize
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.SnackbarDuration
import androidx.compose.material3.SnackbarHostState
import androidx.compose.material3.SnackbarResult
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.PathEffect
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import tv.plurx.cifleet.LocalApp
import tv.plurx.cifleet.core.control.ActionPhase
import tv.plurx.cifleet.core.model.Action
import tv.plurx.cifleet.core.model.Attention
import tv.plurx.cifleet.core.model.JournalStep
import tv.plurx.cifleet.core.model.Snapshot
import tv.plurx.cifleet.core.model.get
import tv.plurx.cifleet.core.model.string
import tv.plurx.cifleet.core.model.title
import tv.plurx.cifleet.core.nav.Route
import tv.plurx.cifleet.core.state.Fleet
import tv.plurx.cifleet.core.text.Format
import tv.plurx.cifleet.core.text.InlineCode
import tv.plurx.cifleet.core.text.Span
import tv.plurx.cifleet.shell.BarAction
import tv.plurx.cifleet.shell.FleetBar
import tv.plurx.cifleet.shell.LocalTick
import tv.plurx.cifleet.shell.ScreenFrame
import tv.plurx.cifleet.shell.collect
import tv.plurx.cifleet.theme.ButtonKind
import tv.plurx.cifleet.theme.Clock
import tv.plurx.cifleet.theme.EmptyRow
import tv.plurx.cifleet.theme.FleetButton
import tv.plurx.cifleet.theme.FleetIcon
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.GlyphMark
import tv.plurx.cifleet.theme.Hairline
import tv.plurx.cifleet.theme.NavigationRow
import tv.plurx.cifleet.theme.Notice
import tv.plurx.cifleet.theme.LocalInset
import tv.plurx.cifleet.theme.Palette
import tv.plurx.cifleet.theme.PlainRow
import tv.plurx.cifleet.theme.SectionHeading
import tv.plurx.cifleet.theme.Tone
import tv.plurx.cifleet.theme.Type
import tv.plurx.cifleet.theme.mono

private fun copy(context: Context, actionID: String) {
    context.getSystemService(ClipboardManager::class.java)?.setPrimaryClip(ClipData.newPlainText("Action ID", actionID))
}

private fun runnerOf(action: Action, snapshot: Snapshot?): Snapshot.Runner? {
    val target = action.target["target"].string ?: return null
    return snapshot?.runners?.firstOrNull { it.name == target || it.vm == target }
}

/**
 * One action as it stands (png/AndroidAction.png): the journal's state in large words, what is known
 * and what nothing has observed, its incident, and the owner's receipt in a snackbar. The screen
 * moves only when the collector's journal or the runner's owner does; the app never marks anything done.
 */
@Composable
fun ActionScreen(actionID: String) {
    val app = LocalApp.current
    val context = LocalContext.current
    val snackbar = remember { SnackbarHostState() }
    var receipt by remember { mutableStateOf<String?>(null) }
    // The owner's receipt is shown once it exists, and stays until it is dismissed or the ID is copied.
    LaunchedEffect(receipt) {
        val words = receipt ?: return@LaunchedEffect
        val answer = snackbar.showSnackbar("Receipt: $words", "Copy action ID", withDismissAction = false, duration = SnackbarDuration.Indefinite)
        if (answer == SnackbarResult.ActionPerformed) copy(context, actionID)
    }
    ScreenFrame(
        bar = { fleet, _ ->
            val action = fleet?.action(actionID)?.collect()?.value?.action
            val runner = action?.let { runnerOf(it, fleet.snapshot.collect().value) }
            var menu by remember { mutableStateOf(false) }
            FleetBar(
                "Action ${Format.shortAction(actionID)}",
                subtitle = action?.let { listOf(it.title, runner?.alias ?: "").filter(String::isNotEmpty).joinToString(" · ") },
                back = true,
            ) {
                Box {
                    BarAction(FleetIcon.overflow, "More") { menu = true }
                    DropdownMenu(menu, { menu = false }, containerColor = Palette.tonal) {
                        DropdownMenuItem({ Text("Copy action ID", style = Type.body) }, {
                            menu = false
                            copy(context, actionID)
                        })
                        DropdownMenuItem({ Text("Inspect action and journal", style = Type.body) }, {
                            menu = false
                            app.navigator.push(Route.Journal(actionID))
                        })
                    }
                }
            }
        },
        needs = { listOf(it.action(actionID), it.journal(actionID), it.snapshot) },
        snackbar = snackbar,
    ) { fleet, clock ->
        val feed = fleet.action(actionID).collect()
        val action = feed.value?.action
        if (action == null) {
            if (feed.freshness.missed > 0) {
                Notice(
                    Glyph.triangle, "The action could not be read",
                    "The collector did not answer for ${Format.shortAction(actionID)}. Nothing is known of it here.",
                )
            }
            return@ScreenFrame
        }
        val snapshot = fleet.snapshot.collect().value
        val runner = runnerOf(action, snapshot)
        val phase = ActionPhase(action, if (action.action == "start_vm") null else runner)
        val busy = busy(runner, snapshot, clock)
        val said = (if (runner?.pause?.actionID == actionID) runner.pause?.receipt else null) ?: action.evidence["reason"].string
        LaunchedEffect(said) { receipt = said }

        Head(action, phase, busy != null)
        SectionHeading("What is known", feed.sinceAnswer(LocalTick.current)?.let { "updated ${Span.text(it)} ago" }, top = 16.dp)
        Known(action, actionID, runner, fleet, busy)
        Hairline()
        IncidentRow(action, fleet.attention.collect().value)
        if (action.action == "start_vm" && phase == ActionPhase.reported) {
            PlainRow(Glyph.dash, Tone.neutral, Modifier.semantics(mergeDescendants = true) {}) {
                Text("Do not send it again", style = Type.rowTitle)
                Text("Inspect before retrying; an uncertain start is never replayed.", style = Type.detail)
            }
        }
        Undo(action, actionID, runner)
        WatchRow(actionID, fleet, phase.isOpen)
        NavigationRow({ app.navigator.push(Route.Journal(actionID)) }, Modifier.testTag("action.journal"), glyph = Glyph.dash) {
            Text("Inspect action and journal", style = Type.rowTitle)
            Text("Full fact history for ${Format.shortAction(actionID)}", style = Type.detail)
        }
    }
}

/** "Busy at last probe: plurx #1352 heavy-test, 11 min in, p50 17 min." */
private fun busy(runner: Snapshot.Runner?, snapshot: Snapshot?, clock: Clock): String? {
    if (runner == null || (runner.busy ?: 0) <= 0) return null
    val job = snapshot?.jobs?.running?.firstOrNull { it.runner == runner.name } ?: return "Busy at last probe."
    var text = "Busy at last probe: " + listOf(Format.shortRepo(job.repo), job.pr ?: "", job.name).filter(String::isNotEmpty).joinToString(" ")
    job.started?.let { text += ", ${clock.since(it)} in" }
    job.p50?.let { text += ", p50 ${Span.text(it)}" }
    return "$text."
}

/**
 * The fixed sentences for each phase of each control. They say what the journal's state does and
 * does not establish, and nothing more.
 */
private class Words(action: Action, phase: ActionPhase, busy: Boolean) {
    var glyph = Glyph.dashedRing
    var tone = Tone.violet
    var state = "Requested"
    val outcome: String
    val body: String

    init {
        val name = action.action ?: ""
        val unconfirmed = mapOf("drain" to "Not confirmed stopped", "resume" to "Not confirmed resumed")[name] ?: "Outcome not observed"
        fun mark(glyph: Glyph, tone: Tone, state: String) {
            this.glyph = glyph
            this.tone = tone
            this.state = state
        }
        when (phase) {
            ActionPhase.requested -> {
                outcome = "Not yet offered to its owner"
                body = "The collector recorded your request. The owning agent collects it on its next report; " +
                    "one that is not collected within a minute expires and does nothing."
            }
            ActionPhase.offered -> {
                outcome = "Offered, no receipt yet"
                body = "The owning agent was handed the request and has not answered. Nothing says it was carried out."
            }
            ActionPhase.reported -> {
                outcome = unconfirmed
                body = when (name) {
                    "drain" -> "Your request was delivered and the pause marker is written. " +
                        (if (busy) "The runner is still working and still polling. " else "") +
                        "This screen changes only when the watchdog says the unit stopped."
                    "resume" -> "Your request was delivered and its owner answered. This screen changes only when the " +
                        "owner reports the marker gone."
                    "start_vm" -> {
                        state = "Boot requested"
                        "The owner accepted the start. That is a receipt, not recovery: nothing here has seen the " +
                            "runner online or a job picked up."
                    }
                    else -> "Its owner answered. Nothing has observed the outcome."
                }
            }
            ActionPhase.confirmed -> {
                mark(Glyph.check, Tone.blue, "Confirmed")
                outcome = mapOf(
                    "drain" to "Stopped", "resume" to "Resumed", "start_vm" to "Service restored",
                    "cancel_run" to "The forge cancelled the run",
                )[name] ?: "Done"
                body = if (name == "cancel_run") {
                    "The forge answered the request. Its jobs leave the queue on the next poll."
                } else {
                    "The owning tool reports it, not this app."
                }
            }
            ActionPhase.refused -> {
                mark(Glyph.triangle, Tone.orange, "Refused")
                outcome = "Nothing was done"
                body = "The collector recorded the request and refused it. The journal keeps the refusal."
            }
            ActionPhase.expired -> {
                mark(Glyph.triangle, Tone.orange, "Expired")
                outcome = "Never delivered"
                body = "No agent collected the request within its minute, so nothing was done. Send it again if it is still wanted."
            }
            ActionPhase.uncertain -> {
                mark(Glyph.diamond, Tone.orange, "Uncertain")
                outcome = "Outcome not observed"
                body = "An effect may have happened and the collector cannot say. It is not replayed; inspect before retrying."
            }
            ActionPhase.closed -> {
                mark(Glyph.ring, Tone.neutral, action.state.split("_").joinToString(" ") { it.replaceFirstChar(Char::uppercase) })
                outcome = "The journal has closed it"
                body = "No further observation is expected for this action."
            }
        }
    }
}

@Composable
private fun Head(action: Action, phase: ActionPhase, busy: Boolean) {
    val words = Words(action, phase, busy)
    Column(Modifier.fillMaxWidth().padding(start = 16.dp, end = 16.dp, top = 6.dp, bottom = 18.dp)) {
        Row(
            Modifier.semantics(mergeDescendants = true) {}.testTag("action.state"),
            verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            GlyphMark(words.glyph, words.tone, 30.dp)
            Column {
                Text(words.state, style = Type.headline, color = words.tone.text)
                Text(words.outcome, style = Type.rowTitle)
            }
        }
        Text(words.body, Modifier.padding(top = 12.dp), style = Type.paragraph)
    }
    Hairline()
}

@Composable
private fun Known(action: Action, actionID: String, runner: Snapshot.Runner?, fleet: Fleet, busy: String?) {
    val journal = fleet.journal(actionID).collect()
    val page = journal.value
    if (page != null) {
        val steps = if (action.action == "drain" || action.action == "resume") {
            JournalStep.runnerControl(
                page.events, action, runner, if (runner?.pause?.actionID == actionID) runner.pause?.receipt else null, busy,
            )
        } else {
            JournalStep.steps(page.events, action, brief = true)
        }
        StepColumn(steps)
    } else if (journal.freshness.missed > 0) {
        EmptyRow("The action's journal could not be read.", Glyph.triangle, Tone.orange)
    }
}

/**
 * The incident the action was sent for, while it is still among what needs a person. The journal
 * names it; where it does not (a guarded start is journaled against its resource), it is the item
 * whose own offered control this action is.
 */
@Composable
private fun IncidentRow(action: Action, attention: Attention?) {
    val navigator = LocalApp.current.navigator
    val named = action.incidentID
    val target = action.target["target"].string
    val item = attention?.items?.firstOrNull { named != null && (it.id == named || (it.incidentIDs ?: emptyList()).contains(named)) }
        ?: attention?.items?.firstOrNull { it.control != null && it.control?.action == action.action && it.control?.target == target }
    val incident = named ?: item?.target?.takeIf { it.route == "incident" }?.id ?: return
    NavigationRow(
        { navigator.push(Route.Incident(incident)) }, Modifier.semantics(mergeDescendants = true) {}.testTag("action.incident"),
        glyph = if (item != null) Glyph(item.glyph) else Glyph.ring, tone = if (item != null) Tone(item.tone) else Tone.neutral,
    ) {
        Text(if (item != null) "Incident still open" else "Its incident", style = Type.rowTitle)
        Text(
            item?.let { InlineCode(it.title).plain + waiting(it) } ?: "No longer among what needs you. Open it for how it ended.",
            style = Type.detail,
        )
    }
}

private fun waiting(item: Attention.Item): String {
    val jobs = item.jobIDs?.size ?: return ""
    return " · $jobs ${if (jobs == 1) "job" else "jobs"} waiting"
}

/**
 * The control that undoes it: a drain that still stands can be cancelled, while the runner's owner
 * offers the resume.
 */
@Composable
private fun Undo(action: Action, actionID: String, runner: Snapshot.Runner?) {
    val app = LocalApp.current
    val account = app.session?.account ?: return
    if (action.action != "drain" || runner == null || runner.name != action.target["target"].string) return
    if (runner.pause?.actionID != actionID || !(runner.controls ?: emptyList()).contains("resume")) return
    val draining = runner.draining == true
    Column(Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 12.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        FleetButton(
            if (draining) "Cancel drain (Resume)" else "Resume", { app.controls.ask(ControlSpecs.resume(runner, null, account), account) },
            Modifier.fillMaxWidth().testTag("action.undo"), ButtonKind.tonal, FleetIcon.play,
        )
        Text(
            if (draining) "Removes the marker. The runner keeps taking jobs; nothing is restarted." else "Removes the marker and starts the runner unit again.",
            Modifier.fillMaxWidth(), style = Type.caption, textAlign = TextAlign.Center,
        )
    }
    Hairline()
}

/**
 * Steps as a column joined by a rule: ticked and solid when recorded, dashed and dotted when not
 * observed.
 */
@Composable
fun StepColumn(steps: List<JournalStep>) {
    Column(Modifier.fillMaxWidth().padding(top = 14.dp)) {
        steps.forEachIndexed { index, step ->
            val last = index == steps.lastIndex
            Row(
                Modifier.fillMaxWidth().height(IntrinsicSize.Min).padding(horizontal = LocalInset.current).semantics(mergeDescendants = true) {
                    contentDescription = "${step.name}, ${if (step.observed) "recorded" else "not observed"}. ${step.detail}"
                },
                horizontalArrangement = Arrangement.spacedBy(12.dp),
            ) {
                Column(Modifier.width(18.dp).fillMaxHeight().padding(top = 5.dp), horizontalAlignment = Alignment.CenterHorizontally) {
                    GlyphMark(if (step.observed) Glyph.check else Glyph.dashedRing, if (step.observed) Tone.blue else Tone.violet)
                    if (!last) {
                        Box(
                            Modifier.padding(top = 4.dp).width(2.dp).weight(1f).heightIn(min = 14.dp).then(
                                if (step.observed) {
                                    Modifier.background(Palette.outline)
                                } else {
                                    Modifier.drawBehind {
                                        drawLine(
                                            Palette.outline, Offset(size.width / 2, 0f), Offset(size.width / 2, size.height), size.width,
                                            pathEffect = PathEffect.dashPathEffect(floatArrayOf(size.width, size.width * 1.5f)),
                                        )
                                    }
                                },
                            ),
                        )
                    }
                }
                Column(Modifier.weight(1f).padding(bottom = 16.dp), verticalArrangement = Arrangement.spacedBy(3.dp)) {
                    Row(horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                        Text(
                            step.name, Modifier.weight(1f).alignByBaseline(),
                            style = Type.detail.mono.copy(fontWeight = FontWeight.Medium), color = if (step.observed) Palette.blueText else Palette.violetText,
                        )
                        Text(
                            step.at?.let { Format.clock(it, seconds = true) }
                                ?: if (step.observed) "recorded" else if (step.name == "unit stop") "waiting" else "not observed",
                            Modifier.alignByBaseline(), style = Type.legend.mono, color = Palette.tertiary,
                        )
                    }
                    if (step.detail.isNotEmpty()) Text(step.detail, style = Type.detail)
                }
            }
        }
    }
}
