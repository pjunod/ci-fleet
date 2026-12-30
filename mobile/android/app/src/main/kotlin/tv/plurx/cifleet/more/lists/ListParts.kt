package tv.plurx.cifleet.more.lists

import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.foundation.layout.ColumnScope
import tv.plurx.cifleet.core.nav.MoreList
import tv.plurx.cifleet.core.state.Fleet
import tv.plurx.cifleet.core.state.PolledFeed
import tv.plurx.cifleet.shell.FleetBar
import tv.plurx.cifleet.shell.ScreenFrame
import tv.plurx.cifleet.theme.Clock
import tv.plurx.cifleet.theme.FactRow
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.Palette
import tv.plurx.cifleet.theme.PlainRow
import tv.plurx.cifleet.theme.Tone
import tv.plurx.cifleet.theme.Type
import tv.plurx.cifleet.theme.mono

/** The frame every list shares: the pushed screen's bar named for the list, and the feeds it reads. */
@Composable
internal fun ListFrame(
    list: MoreList,
    needs: (Fleet) -> List<PolledFeed>,
    content: @Composable ColumnScope.(Fleet, Clock) -> Unit,
) {
    ScreenFrame(bar = { _, _ -> FleetBar(list.title, back = true) }, needs = needs, content = content)
}

/** One line at the top of a list: what was read and how old it is. */
@Composable
internal fun ReadLine(text: String) {
    Text(text, Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 12.dp), style = Type.detail)
}

/** A sentence under a section's rows, in the quietest grey. */
@Composable
internal fun SideNote(text: String, color: androidx.compose.ui.graphics.Color = Palette.secondary) {
    Text(text, Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 10.dp), style = Type.detail, color = color)
}

/** A name and a value in the monospaced face: counts, identifiers and durations. */
@Composable
internal fun Fact(name: String, value: String, mono: Boolean = true) {
    FactRow(name) {
        Text(value, style = (if (mono) Type.body.mono else Type.body).copy(textAlign = TextAlign.End))
    }
}

/** A count as the collector sent it; a dash when it did not. */
internal fun count(value: Long?): String = value?.toString() ?: "–"

/** An item row: a mark, a title, detail lines and a trailing figure. */
@Composable
internal fun ItemRow(
    title: String,
    glyph: Glyph = Glyph.ring,
    tone: Tone = Tone.neutral,
    mono: Boolean = false,
    details: List<String> = emptyList(),
    trailing: String? = null,
) {
    PlainRow(
        glyph, tone, Modifier.semantics(mergeDescendants = true) {},
        trailing = if (trailing != null) {
            { Text(trailing, style = Type.detail.mono) }
        } else {
            null
        },
    ) {
        Text(title, style = if (mono) Type.rowTitle.mono else Type.rowTitle)
        for (line in details) Text(line, style = Type.detail)
    }
}
