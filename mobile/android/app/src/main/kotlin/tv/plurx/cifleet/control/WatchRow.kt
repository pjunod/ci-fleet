package tv.plurx.cifleet.control

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.selection.toggleable
import androidx.compose.material3.Checkbox
import androidx.compose.material3.CheckboxDefaults
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.launch
import tv.plurx.cifleet.LocalApp
import tv.plurx.cifleet.core.state.Fleet
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.Palette
import tv.plurx.cifleet.theme.RowFrame
import tv.plurx.cifleet.theme.RowMark
import tv.plurx.cifleet.theme.Tone
import tv.plurx.cifleet.theme.Type

/**
 * "Tell me when it is confirmed": an ongoing notification while the action is in flight, then one
 * notification when the collector confirms it or it ends. The first time, it sets this device up for
 * push (permission, the push token, the registration, which asks for the token as sign-in does).
 *
 * @param open whether the action is still in flight: one that has ended has nothing left to tell.
 */
@Composable
fun WatchRow(actionID: String, fleet: Fleet, open: Boolean) {
    val push = LocalApp.current.push
    val scope = rememberCoroutineScope()
    var working by remember { mutableStateOf(false) }
    val watching = push.isWatching(actionID)
    val note = push.notes[actionID]
    RowFrame(
        Modifier.toggleable(value = watching, enabled = !working, role = Role.Checkbox) {
            working = true
            scope.launch {
                if (watching) {
                    push.unwatch(actionID)
                } else {
                    // This device's clock minus the collector's, so the notification's timers count from the right moment.
                    val now = System.currentTimeMillis()
                    val offset = fleet.attention.state.value.collectorNow(now)?.let { now / 1000 - it } ?: 0
                    push.watch(actionID, fleet, offset)
                }
                working = false
            }
        }.testTag("action.watch"),
    ) {
        RowMark(if (watching) Glyph.dashedRing else Glyph.ring, if (watching) Tone.violet else Tone.neutral)
        Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(2.dp)) {
            Text("Tell me when it is confirmed", style = Type.rowTitle)
            Text(
                note ?: detail(watching, open), style = Type.detail,
                color = if (note == null) Palette.secondary else Palette.orangeText,
            )
        }
        Checkbox(
            watching, onCheckedChange = null, Modifier.padding(top = 2.dp),
            colors = CheckboxDefaults.colors(
                checkedColor = Palette.blue, uncheckedColor = Palette.outline, checkmarkColor = Palette.canvas,
            ),
        )
    }
}

private fun detail(watching: Boolean, open: Boolean): String = when {
    !open && !watching -> "It has ended; there is nothing left to wait for."
    watching -> "Watching: an ongoing notification while it is in flight, then one notification"
    else -> "An ongoing notification while it is in flight, then one notification"
}
