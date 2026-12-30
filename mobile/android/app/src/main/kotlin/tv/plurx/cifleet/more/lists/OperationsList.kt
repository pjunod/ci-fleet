package tv.plurx.cifleet.more.lists

import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.semantics
import androidx.compose.material3.Text
import tv.plurx.cifleet.LocalApp
import tv.plurx.cifleet.core.model.Incident
import tv.plurx.cifleet.core.model.OperationsView
import tv.plurx.cifleet.core.model.array
import tv.plurx.cifleet.core.model.bool
import tv.plurx.cifleet.core.model.get
import tv.plurx.cifleet.core.model.long
import tv.plurx.cifleet.core.model.string
import tv.plurx.cifleet.core.nav.MoreList
import tv.plurx.cifleet.core.nav.Route
import tv.plurx.cifleet.core.text.Format
import tv.plurx.cifleet.shell.collect
import tv.plurx.cifleet.theme.Clock
import tv.plurx.cifleet.theme.EmptyRow
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.NavigationRow
import tv.plurx.cifleet.theme.Palette
import tv.plurx.cifleet.theme.SectionHeading
import tv.plurx.cifleet.theme.Tone
import tv.plurx.cifleet.theme.Type

@Composable
internal fun OperationsList() {
    ListFrame(MoreList.operations, needs = { listOf(it.operations) }) { fleet, clock ->
        val view = fleet.operations.collect().value
        if (view != null) {
            ReadLine(
                "Committed ${clock.since(view.committedAt)} ago" +
                    (if (view.observationStale == true) ", and the collector calls that observation stale." else "."),
            )
            SectionHeading("Incidents", trailing = view.total?.toString() ?: "${view.incidents.size}")
            if (view.incidents.isEmpty()) EmptyRow("No incident is open.")
            for (incident in view.incidents) IncidentRow(incident, clock)
            if (view.truncated == true) {
                EmptyRow("The list is cut off; more incidents are open than shown.", Glyph.triangle, Tone.orange)
            }
            Facts(view)
            Sources(view)
        }
    }
}

/** What the incident is about, as its resource names it: a pool's labels in a repository, an agent, a host. */
private fun resource(incident: Incident): String {
    val parts = mutableListOf<String>()
    incident.resource["labels"].array?.let { labels -> parts.add(Format.pool(labels.mapNotNull { it.string })) }
    for (key in listOf("repo", "agent", "host")) {
        incident.resource[key].string?.let { parts.add(if (key == "repo") Format.shortRepo(it) else it) }
    }
    return parts.filter { it.isNotEmpty() }.joinToString(" · ")
}

@Composable
private fun IncidentRow(incident: Incident, clock: Clock) {
    val app = LocalApp.current
    val severity = incident.severity ?: ""
    val glyph = if (severity == "blocking") Glyph.diamond else if (severity == "warn") Glyph.triangle else Glyph.ring
    NavigationRow(
        { app.navigator.push(Route.Incident(incident.incidentID)) },
        Modifier.semantics(mergeDescendants = true) {},
        glyph = glyph, tone = if (glyph == Glyph.ring) Tone.neutral else Tone.orange,
    ) {
        Text(incident.kind.replace("_", " "), style = Type.rowTitle)
        Text(
            listOf(resource(incident), severity, incident.lifecycle ?: "", "first seen ${clock.since(incident.firstSeenAt)} ago")
                .filter { it.isNotEmpty() }.joinToString(" · "),
            style = Type.detail, color = Palette.secondary,
        )
    }
}

@Composable
private fun Facts(view: OperationsView) {
    SectionHeading("Evidence")
    val coverage = view.coverage
    coverage["complete"].bool?.let { Fact("Coverage complete", if (it) "yes" else "no") }
    coverage["missing_source_count"].long?.let { Fact("Sources missing", it.toString()) }
    Fact("Open incidents", count(view.counts?.openIncidents))
    Fact("Retained events", count(view.counts?.retainedEvents))
    Fact("Retained actions", count(view.counts?.retainedActions))
    Fact("Journal complete", view.journalComplete?.let { if (it) "yes" else "no" } ?: "–")
}

@Composable
private fun Sources(view: OperationsView) {
    val sources = view.sources ?: emptyMap()
    SectionHeading("Sources by quality", trailing = "${view.sourcesTotal ?: sources.size}")
    if (sources.isEmpty()) EmptyRow("The collector sent no sources.", Glyph.ring, Tone.neutral)
    val byQuality = sources.values.groupBy { it.quality ?: "not stated" }
    for (quality in byQuality.keys.sorted()) {
        val group = byQuality[quality] ?: emptyList()
        val notOK = group.count { it.status != "ok" }
        Fact(quality.replace("_", " "), "${group.size}" + (if (notOK > 0) " · $notOK not ok" else ""))
    }
    if (view.sourcesTruncated == true) EmptyRow("Only part of the source list is shown.", Glyph.triangle, Tone.orange)
}
