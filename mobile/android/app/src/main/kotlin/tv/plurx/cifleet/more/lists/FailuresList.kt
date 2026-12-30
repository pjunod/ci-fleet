package tv.plurx.cifleet.more.lists

import androidx.compose.runtime.Composable
import tv.plurx.cifleet.core.model.FailuresView
import tv.plurx.cifleet.core.nav.MoreList
import tv.plurx.cifleet.core.text.Format
import tv.plurx.cifleet.shell.collect
import tv.plurx.cifleet.theme.Clock
import tv.plurx.cifleet.theme.EmptyRow
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.Notice
import tv.plurx.cifleet.theme.SectionHeading
import tv.plurx.cifleet.theme.Tone

@Composable
internal fun FailuresList() {
    ListFrame(MoreList.failures, needs = { listOf(it.failures) }) { fleet, clock ->
        val view = fleet.failures.collect().value
        if (view != null) {
            ReadLine(
                "${count(view.total)} failed jobs in the last ${count(view.days)} days" +
                    (if (view.truncated == true) ", counted over the newest rows only." else "."),
            )
            if ((view.pending ?: 0) > 0) {
                Notice(
                    Glyph.ring, "${view.pending ?: 0} failures not read yet",
                    "Their logs have not been classified; they are not in the counts below.", Tone.neutral,
                )
            }
            SectionHeading("By side")
            for (side in (view.bySide ?: emptyMap()).keys.sorted()) Fact(side, count(view.bySide?.get(side)), mono = true)
            Causes(view.causes ?: emptyList(), clock)
            Recent(view.recent ?: emptyList(), clock)
            view.oldest?.let { Fact("Ledger begins", "${clock.since(it)} ago") }
        }
    }
}

@Composable
private fun Causes(causes: List<FailuresView.Cause>, clock: Clock) {
    SectionHeading("Causes", trailing = "${causes.size}")
    if (causes.isEmpty()) EmptyRow("No failure is recorded in this window.")
    for (cause in causes) {
        val runners = (cause.runners ?: emptyList()).take(3).map { "${it.runner} ×${count(it.count)}" }
        ItemRow(
            cause.title ?: cause.cause, Glyph.triangle, Tone.orange,
            details = listOf("${cause.side ?: "unknown side"} · last ${clock.since(cause.last)} ago") +
                (if (runners.isEmpty()) emptyList() else listOf(runners.joinToString(", "))) +
                listOfNotNull(cause.example?.line?.takeIf { it.isNotEmpty() }),
            trailing = count(cause.count),
        )
    }
}

@Composable
private fun Recent(rows: List<FailuresView.Row>, clock: Clock) {
    SectionHeading("Recent", trailing = "${rows.size}")
    if (rows.isEmpty()) EmptyRow("Nothing has failed recently.")
    for (row in rows) {
        ItemRow(
            row.name ?: "job ${row.taskID}", Glyph.triangle, Tone.orange,
            details = listOf(listOf(Format.shortRepo(row.repo), row.runner ?: "", row.cause ?: "").filter { it.isNotEmpty() }.joinToString(" · ")),
            trailing = row.stopped?.let { clock.since(it) },
        )
    }
}
