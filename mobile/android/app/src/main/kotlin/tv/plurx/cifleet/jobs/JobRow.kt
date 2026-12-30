package tv.plurx.cifleet.jobs

import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import tv.plurx.cifleet.LocalApp
import tv.plurx.cifleet.core.model.Attention
import tv.plurx.cifleet.core.nav.Route
import tv.plurx.cifleet.core.text.Span
import tv.plurx.cifleet.theme.Chevron
import tv.plurx.cifleet.theme.Chip
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.RowFrame
import tv.plurx.cifleet.theme.Tone
import tv.plurx.cifleet.theme.Type
import tv.plurx.cifleet.theme.mono

/**
 * A waiting job: its name and class, where it is from and why it waits, how long, and, where a
 * person can do something about it, the way to the screen that explains it.
 */
@OptIn(ExperimentalLayoutApi::class)
@Composable
fun JobRow(job: Attention.Job, now: Long?) {
    val navigator = LocalApp.current.navigator
    // The renderings give the chevron to the jobs a person is needed for; the rest explain themselves.
    val leads = job.needsPerson == true
    RowFrame(
        Modifier.clickable(role = Role.Button) { navigator.push(Route.Job(job.jobID)) }
            .semantics(mergeDescendants = true) {}.testTag("job.row"),
        minHeight = 64.dp,
    ) {
        Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(2.dp)) {
            FlowRow(
                horizontalArrangement = Arrangement.spacedBy(10.dp), verticalArrangement = Arrangement.spacedBy(4.dp),
                itemVerticalAlignment = Alignment.CenterVertically,
            ) {
                Text(job.name, style = Type.rowTitle.mono.copy(fontWeight = FontWeight.Normal), maxLines = 1, overflow = TextOverflow.Ellipsis)
                Chip(job.label ?: job.kind, if (job.kind == "blocked") Glyph.dash else Glyph(job.glyph), Tone(job.tone))
            }
            Text(
                listOf(listOfNotNull(job.repo, job.pr).joinToString(" "), job.why ?: "").filter(String::isNotEmpty).joinToString(" · "),
                style = Type.detail,
            )
        }
        val since = job.since
        if (now != null && since != null) {
            Text(Span.text(now - since), Modifier.padding(top = 2.dp), style = Type.detail.mono)
        }
        if (leads) Chevron(Modifier.padding(top = 2.dp))
    }
}
