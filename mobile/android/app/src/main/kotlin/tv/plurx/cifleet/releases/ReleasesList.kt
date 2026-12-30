package tv.plurx.cifleet.releases

import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import tv.plurx.cifleet.LocalApp
import tv.plurx.cifleet.core.model.ReleaseWords
import tv.plurx.cifleet.core.model.ReleasesView
import tv.plurx.cifleet.core.model.automaticHeld
import tv.plurx.cifleet.core.model.hasSomethingToBuild
import tv.plurx.cifleet.core.model.hasWaiting
import tv.plurx.cifleet.core.model.latest
import tv.plurx.cifleet.core.model.progress
import tv.plurx.cifleet.core.model.signingMac
import tv.plurx.cifleet.core.model.silent
import tv.plurx.cifleet.core.nav.MoreList
import tv.plurx.cifleet.core.nav.Route
import tv.plurx.cifleet.core.text.Format
import tv.plurx.cifleet.more.lists.ListFrame
import tv.plurx.cifleet.shell.LocalPane
import tv.plurx.cifleet.shell.collect
import tv.plurx.cifleet.theme.ButtonKind
import tv.plurx.cifleet.theme.EmptyRow
import tv.plurx.cifleet.theme.FleetButton
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.GlyphLabel
import tv.plurx.cifleet.theme.Hairline
import tv.plurx.cifleet.theme.LocalInset
import tv.plurx.cifleet.theme.NavigationRow
import tv.plurx.cifleet.theme.Palette
import tv.plurx.cifleet.theme.StateWord
import tv.plurx.cifleet.theme.Tone
import tv.plurx.cifleet.theme.Type

/** Releases: the signing Mac, and each app's platforms with what waits for a build. */
@Composable
internal fun ReleasesList() {
    ListFrame(MoreList.releases, needs = { listOf(it.releases) }) { fleet, _ ->
        val feed = fleet.releases.collect()
        val view = feed.value
        if (view == null) {
            EmptyRow(if (feed.freshness.missed > 0) "Releases could not be read." else "Reading releases.", Glyph.ring, Tone.neutral)
        } else if (view.configured == false) {
            EmptyRow("No apps are set up on this collector yet.", Glyph.ring, Tone.neutral)
        } else {
            val mac = view.signingMac
            GlyphLabel(
                if (mac.online) Glyph.dot else Glyph.ring, if (mac.online) Tone.blue else Tone.neutral, mac.words,
                Modifier.padding(horizontal = LocalInset.current, vertical = 12.dp).testTag("releases.signing"),
            )
            Hairline()
            val (quiet, speaking) = view.apps.partition { it.silent }
            for (app in speaking) AppBlock(view, app)
            if (quiet.isNotEmpty()) Quiet(quiet)
        }
    }
}

/** Opens an app's screen: pushed on a phone, beside the list on a tablet. */
@Composable
private fun opener(): (String) -> Unit {
    val app = LocalApp.current
    val pane = LocalPane.current
    return { id ->
        val route = Route.Release(id)
        if (pane != null) pane.open(route) else app.navigator.push(route)
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun AppBlock(view: ReleasesView, app: ReleasesView.App) {
    val state = LocalApp.current
    val open = opener()
    val inset = LocalInset.current
    val now = view.generated ?: 0
    val chosen = LocalPane.current?.chosen == Route.Release(app.id)
    val busy = app.progress(now)
    val waits = app.hasWaiting
    val next = if (waits) app.automaticHeld ?: app.nextAt?.let { "Next ${Format.clock(it)}" } else null
    Column(
        Modifier.fillMaxWidth().background(if (chosen) Palette.bar else Palette.canvas)
            .clickable(role = Role.Button) { open(app.id) }.testTag("releases.app.${app.id}"),
    ) {
        Row(
            Modifier.fillMaxWidth().padding(start = inset, end = inset, top = 18.dp, bottom = 2.dp),
            horizontalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            Text(app.name, Modifier.alignByBaseline().weight(1f).semantics { heading() }, style = Type.runner.copy(fontSize = 18.sp))
            (next ?: app.latest)?.let { Text(it, Modifier.alignByBaseline(), style = Type.caption) }
        }
        // With the next build at the head, what testers have now goes under it.
        if (next != null) app.latest?.let { Text(it, Modifier.padding(horizontal = inset), style = Type.legend) }
        for (platform in app.platforms) {
            val (glyph, tone) = mark(platform.state)
            Hairline(Modifier.padding(horizontal = inset))
            Row(
                Modifier.fillMaxWidth().heightIn(min = 40.dp).padding(horizontal = inset).semantics(mergeDescendants = true) {},
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Text(ReleaseWords.platform(platform.id), Modifier.weight(1f), style = Type.body)
                StateWord(glyph, tone, ReleaseWords.state(platform))
            }
        }
        val notes = listOfNotNull(
            app.error?.takeIf { it.isNotEmpty() },
            app.blocked?.takeIf { waits && app.buildable != true && it.isNotEmpty() },
        )
        for (note in notes) {
            Text(note, Modifier.padding(horizontal = inset, vertical = 8.dp), style = Type.detail, color = Palette.orangeText)
        }
        if (busy != null) {
            GlyphLabel(Glyph.dashedRing, Tone.violet, busy, Modifier.padding(horizontal = inset, vertical = 10.dp))
        }
        val failed = app.failure
        if (busy == null && app.buildable == true && (failed != null || app.hasSomethingToBuild)) {
            FlowRow(Modifier.padding(horizontal = inset, vertical = 10.dp), horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                FleetButton(
                    if (failed != null) "Review retry" else "Review build",
                    { state.offerBuild(view, app, failed?.platforms) },
                    Modifier.testTag("releases.build.${app.id}"), ButtonKind.primary,
                )
                FleetButton("See changes", { open(app.id) }, Modifier.testTag("releases.changes.${app.id}"), ButtonKind.tonal)
            }
        }
    }
    Hairline()
}

/** The apps with no upload record, as one line; opened, each leads to its own screen. */
@Composable
private fun Quiet(apps: List<ReleasesView.App>) {
    val open = opener()
    var shown by rememberSaveable { mutableStateOf(false) }
    NavigationRow({ shown = !shown }, Modifier.testTag("releases.quiet"), Glyph.ring, minHeight = 48.dp, chevron = false) {
        Text("${ReleaseWords.plural(apps.size, "app")} not reporting yet", style = Type.detail)
    }
    if (shown) {
        for (app in apps) {
            NavigationRow({ open(app.id) }, Modifier.testTag("releases.app.${app.id}"), minHeight = 48.dp) {
                Text(app.name, style = Type.rowTitle)
                app.blocked?.takeIf { it.isNotEmpty() }?.let { Text(it, style = Type.detail) }
            }
        }
    }
}
