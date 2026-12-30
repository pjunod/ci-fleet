package tv.plurx.cifleet.incident

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import tv.plurx.cifleet.control.StepColumn
import tv.plurx.cifleet.core.control.ActionPhase
import tv.plurx.cifleet.core.model.Action
import tv.plurx.cifleet.core.model.JournalStep
import tv.plurx.cifleet.core.model.get
import tv.plurx.cifleet.core.model.string
import tv.plurx.cifleet.core.model.title
import tv.plurx.cifleet.core.state.Fleet
import tv.plurx.cifleet.core.text.Format
import tv.plurx.cifleet.shell.BarAction
import tv.plurx.cifleet.shell.FleetBar
import tv.plurx.cifleet.shell.ScreenFrame
import tv.plurx.cifleet.shell.Watch
import tv.plurx.cifleet.shell.collect
import tv.plurx.cifleet.theme.EmptyRow
import tv.plurx.cifleet.theme.FactRow
import tv.plurx.cifleet.theme.FleetIcon
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.Hairline
import tv.plurx.cifleet.theme.Palette
import tv.plurx.cifleet.theme.SectionHeading
import tv.plurx.cifleet.theme.StateWord
import tv.plurx.cifleet.theme.Tone
import tv.plurx.cifleet.theme.Type
import tv.plurx.cifleet.theme.mono

private fun copyID(context: Context, actionID: String) {
    context.getSystemService(ClipboardManager::class.java)?.setPrimaryClip(ClipData.newPlainText("Action ID", actionID))
}

private fun shareID(context: Context, actionID: String) {
    val send = Intent(Intent.ACTION_SEND).setType("text/plain").putExtra(Intent.EXTRA_TEXT, actionID)
    context.startActivity(Intent.createChooser(send, null).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
}

/** One control's journal: what was recorded, when, and what nothing has observed yet. */
@Composable
fun JournalScreen(actionID: String) {
    val context = LocalContext.current
    ScreenFrame(
        bar = { _, _ ->
            var menu by remember { mutableStateOf(false) }
            FleetBar("Journal ${Format.shortAction(actionID)}", back = true) {
                Box {
                    BarAction(FleetIcon.overflow, "Share or copy action ID") { menu = true }
                    DropdownMenu(menu, { menu = false }, containerColor = Palette.tonal) {
                        DropdownMenuItem({ Text("Copy action ID", style = Type.body) }, {
                            menu = false
                            copyID(context, actionID)
                        })
                        DropdownMenuItem({ Text("Share action ID", style = Type.body) }, {
                            menu = false
                            shareID(context, actionID)
                        })
                    }
                }
            }
        },
        needs = { listOf(it.action(actionID), it.journal(actionID), it.snapshot) },
    ) { fleet, clock ->
        val action = fleet.action(actionID).collect().value?.action
        val snapshot = fleet.snapshot.collect().value
        val flight = fleet.attention.collect().value?.inFlight?.firstOrNull { it.actionID == actionID }
        Column(Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 16.dp)) {
            Text(
                flight?.title ?: action?.title ?: "Action",
                Modifier.semantics { heading() },
                style = Type.headline.copy(fontWeight = FontWeight.SemiBold),
            )
            Text(Format.shortAction(actionID), Modifier.padding(top = 6.dp), style = Type.detail.mono)
            val said = flight?.stateText
            if (flight != null && said != null) {
                StateWord(Glyph(flight.glyph), Tone(flight.tone), said, Modifier.padding(top = 10.dp))
            } else if (action != null) {
                // A tick only for an outcome something confirmed; a receipt is still a dashed ring.
                val phase = ActionPhase(action, snapshot?.runners?.firstOrNull { it.name == action.target["target"].string })
                StateWord(
                    if (phase == ActionPhase.confirmed) Glyph.check else if (phase.isOpen) Glyph.dashedRing else Glyph.ring,
                    if (phase == ActionPhase.confirmed) Tone.blue else if (phase.isOpen) Tone.violet else Tone.neutral,
                    action.state.replace("_", " "),
                    Modifier.padding(top = 10.dp),
                )
            }
        }
        Hairline()
        if (action != null) {
            FactRow("Requested by") { Text(action.actor ?: "–", style = Type.body) }
            val reason = action.target["reason"].string
            if (!reason.isNullOrEmpty()) FactRow("Reason") { Text(reason, style = Type.body) }
            FactRow("Updated") { Text("${clock.since(action.updatedAt)} ago", style = Type.body.mono) }
            // What the owning agent answered, while the pause it made stands: where the marker is.
            val receipt = snapshot?.runners?.firstOrNull { it.pause?.actionID == actionID }?.pause?.receipt
            if (receipt != null) {
                Column(
                    Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 12.dp).semantics(mergeDescendants = true) {},
                    verticalArrangement = Arrangement.spacedBy(4.dp),
                ) {
                    Text("Receipt", style = Type.body, color = Palette.secondary)
                    Text(receipt, style = Type.caption.mono, color = Palette.text)
                }
                Hairline()
            }
        }
        SectionHeading("Action journal", Format.shortAction(actionID))
        ActionSteps(fleet, actionID, action)
    }
}

/**
 * The steps of one action, as a column joined by a rule: ticked when recorded, dashed when not
 * observed.
 *
 * @param brief the request, the offer and the owner's answer only; the journal screen lists every event.
 */
@Composable
internal fun ActionSteps(fleet: Fleet, actionID: String, action: Action?, brief: Boolean = false) {
    val journal = fleet.journal(actionID)
    // On screen before anything is read: it is what starts the read.
    Watch(listOf(journal))
    val state = journal.collect()
    val page = state.value
    Column(Modifier.fillMaxWidth()) {
        if (page != null) {
            val steps: List<JournalStep> = JournalStep.steps(page.events, action, brief)
            if (steps.isEmpty()) EmptyRow("The journal holds no event for this action.", Glyph.ring, Tone.neutral)
            StepColumn(steps)
            if (page.truncated == true || page.journalComplete == false) {
                EmptyRow("The journal is incomplete here; earlier events may be missing.", Glyph.triangle, Tone.orange)
            }
            Hairline()
        } else if (state.freshness.missed > 0) {
            EmptyRow("The action's journal could not be read.", Glyph.triangle, Tone.orange)
        }
    }
}
