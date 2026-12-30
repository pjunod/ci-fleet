package tv.plurx.cifleet.releases

import android.content.ActivityNotFoundException
import android.content.Intent
import android.net.Uri
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.unit.dp
import tv.plurx.cifleet.LocalApp
import tv.plurx.cifleet.core.model.ReleaseWords
import tv.plurx.cifleet.core.model.ReleasesView
import tv.plurx.cifleet.core.model.automaticHeld
import tv.plurx.cifleet.core.model.current
import tv.plurx.cifleet.core.model.hasSomethingToBuild
import tv.plurx.cifleet.core.model.hasWaiting
import tv.plurx.cifleet.core.model.isHeld
import tv.plurx.cifleet.core.model.progress
import tv.plurx.cifleet.core.model.recorded
import tv.plurx.cifleet.core.model.said
import tv.plurx.cifleet.core.model.signingMac
import tv.plurx.cifleet.core.model.summary
import tv.plurx.cifleet.core.text.Format
import tv.plurx.cifleet.core.text.Span
import tv.plurx.cifleet.shell.FleetBar
import tv.plurx.cifleet.shell.ScreenFrame
import tv.plurx.cifleet.shell.collect
import tv.plurx.cifleet.theme.ButtonKind
import tv.plurx.cifleet.theme.EmptyRow
import tv.plurx.cifleet.theme.FactRow
import tv.plurx.cifleet.theme.FleetButton
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.GlyphLabel
import tv.plurx.cifleet.theme.GlyphMark
import tv.plurx.cifleet.theme.LinkRow
import tv.plurx.cifleet.theme.LocalInset
import tv.plurx.cifleet.theme.NavigationRow
import tv.plurx.cifleet.theme.Palette
import tv.plurx.cifleet.theme.PlainRow
import tv.plurx.cifleet.theme.SectionHeading
import tv.plurx.cifleet.theme.Tone
import tv.plurx.cifleet.theme.Type
import tv.plurx.cifleet.theme.mono

private const val BUILDS_SHOWN = 6

/** One app: what waits for a build, what went into each, who has it, and the controls. */
@Composable
internal fun ReleaseScreen(id: String) {
    val state = LocalApp.current
    val name = state.session?.fleet?.releases?.collect()?.value?.apps?.firstOrNull { it.id == id }?.name
    ScreenFrame(bar = { _, _ -> FleetBar(name ?: "Release", back = true) }, needs = { listOf(it.releases) }) { fleet, _ ->
        val feed = fleet.releases.collect()
        val view = feed.value
        val app = view?.apps?.firstOrNull { it.id == id }
        if (view == null || app == null) {
            val words = when {
                view != null -> "The collector has no app called $id."
                feed.freshness.missed > 0 -> "Releases could not be read."
                else -> "Reading releases."
            }
            EmptyRow(words, Glyph.ring, Tone.neutral)
        } else {
            Detail(view, app)
        }
    }
}

@Composable
private fun Detail(view: ReleasesView, app: ReleasesView.App) {
    val now = view.generated ?: 0
    val inset = LocalInset.current
    val open = linkOpener()
    Text(app.summary(now), Modifier.padding(horizontal = inset, vertical = 12.dp).testTag("release.summary"), style = Type.paragraph)
    app.error?.takeIf { it.isNotEmpty() }?.let {
        Text(it, Modifier.padding(horizontal = inset, vertical = 4.dp), style = Type.detail, color = Palette.orangeText)
    }
    app.failure?.let { Failure(view, app, it, open) }

    val changes = app.waiting.orEmpty()
    val next = app.automaticHeld ?: app.nextAt?.let { "next build ${Format.clock(it)}" }
    SectionHeading("Waiting for a build", trailing = next)
    if (changes.isEmpty()) {
        EmptyRow(
            when {
                app.current -> "Nothing is waiting."
                app.recorded -> "Not known for every platform."
                else -> "Unknown until the first upload is recorded."
            },
            if (app.current) Glyph.check else Glyph.ring, if (app.current) Tone.blue else Tone.neutral,
        )
    }
    for (change in changes) {
        val number = change.pr?.let { "#$it" } ?: change.sha.orEmpty().take(7)
        val line = "${ReleaseWords.reach(app, change.platforms.orEmpty())} · merged ${ReleaseWords.moment(change.at, now)}"
        val url = change.url
        if (url != null) {
            NavigationRow({ open(url) }, Modifier.testTag("release.change.$number")) { Change(number, change.title.orEmpty(), line) }
        } else {
            PlainRow(null) { Change(number, change.title.orEmpty(), line) }
        }
    }

    History(app, now)

    val asked = view.testers?.checked?.takeIf { app.pauses?.containsKey("external") == true }?.let { "Apple asked ${Span.text(now - it)} ago" }
    SectionHeading("Who has it", trailing = asked)
    for (platform in app.platforms) {
        PlainRow(null) {
            Text(ReleaseWords.platform(platform.id), style = Type.rowTitle)
            val build = platform.build
            if (build == null) {
                Text("No upload record", style = Type.detail)
            } else {
                Text("${platform.version.orEmpty()} ($build)".trim(), style = Type.body.mono)
                ReleaseWords.testers(platform.testers)?.let { Text(it, style = Type.detail) }
            }
        }
    }

    BuildNow(view, app)

    if (app.buildable == true) {
        SectionHeading("Before you build")
        val main = app.main
        val (glyph, tone, words) = when (main?.state) {
            "success" -> Triple(Glyph.check, Tone.blue, "Passing")
            "failure" -> Triple(Glyph.diamond, Tone.orange, "Failing: " + main.failing.orEmpty().joinToString(", "))
            "pending" -> Triple(Glyph.ring, Tone.neutral, "Still running")
            null -> Triple(Glyph.ring, Tone.neutral, "Not read yet")
            else -> Triple(Glyph.ring, Tone.neutral, "None recorded for this commit")
        }
        FactRow("Tests on main", words, color = tone.text, glyph = glyph, tone = tone)
        val mac = view.signingMac
        FactRow(
            "Signing Mac", mac.words.removePrefix("Signing Mac ").replaceFirstChar(Char::uppercase),
            glyph = if (mac.online) Glyph.dot else Glyph.ring, tone = if (mac.online) Tone.blue else Tone.neutral,
        )
    }
}

@Composable
private fun Change(number: String, title: String, line: String) {
    Text(number, style = Type.legend.mono, color = Palette.blueText)
    Text(title, style = Type.rowTitle)
    Text(line, style = Type.detail)
}

@Composable
private fun Failure(view: ReleasesView, app: ReleasesView.App, failure: ReleasesView.Failure, open: (String) -> Unit) {
    val state = LocalApp.current
    val now = view.generated ?: 0
    val inset = LocalInset.current
    val platforms = failure.platforms.orEmpty()
    Column(Modifier.testTag("release.failure")) {
        PlainRow(Glyph.diamond, Tone.orange) {
            Text(ReleaseWords.failed(platforms), style = Type.rowTitle, color = Palette.orangeText)
            Text(
                "${ReleaseWords.moment(failure.at, now)}. " +
                    if (platforms.size < app.platforms.size) "Only this has to go again." else "Nothing from this run is recorded as uploaded.",
                style = Type.detail,
            )
            failure.line?.takeIf { it.isNotEmpty() }?.let {
                Text(
                    it,
                    Modifier.fillMaxWidth().padding(top = 6.dp).background(Palette.bar, RoundedCornerShape(6.dp)).padding(10.dp),
                    style = Type.legend.mono, color = Palette.text,
                )
            }
        }
        if (app.progress(now) == null && app.buildable == true) {
            FleetButton(
                "Review retry", { state.offerBuild(view, app, platforms) },
                Modifier.fillMaxWidth().padding(horizontal = inset, vertical = 8.dp).testTag("release.retry"), ButtonKind.primary,
            )
        }
        failure.url?.let { url -> LinkRow("Open log") { open(url) } }
    }
}

@Composable
private fun History(app: ReleasesView.App, now: Long) {
    val builds = app.builds.orEmpty()
    var all by rememberSaveable(app.id) { mutableStateOf(false) }
    SectionHeading("Builds and what went in")
    if (builds.isEmpty()) EmptyRow("No upload record.", Glyph.ring, Tone.neutral)
    for (build in if (all) builds else builds.take(BUILDS_SHOWN)) {
        val said = app.said(build)
        PlainRow(null, trailing = { Text(ReleaseWords.moment(build.at, now), style = Type.caption) }) {
            Text("${build.build}", style = Type.rowTitle.mono)
            Text(ReleaseWords.platforms(app.platforms.map { it.id }.filter { it in build.platforms }), style = Type.body)
            if (said.unchanged) {
                Row(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                    GlyphMark(Glyph.triangle, Tone.orange, 11.dp, Modifier.padding(top = 4.dp))
                    Text(said.words, style = Type.detail, color = Palette.orangeText)
                }
            } else {
                Text(said.words, style = Type.detail)
            }
            for (change in build.changes.orEmpty()) {
                Text("• ${change.title.orEmpty()}" + (change.pr?.let { " #$it" } ?: ""), style = Type.caption, color = Palette.text)
            }
        }
    }
    if (builds.size > BUILDS_SHOWN) LinkRow(if (all) "Newest only" else "All ${builds.size} builds") { all = !all }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun BuildNow(view: ReleasesView, app: ReleasesView.App) {
    val state = LocalApp.current
    val now = view.generated ?: 0
    val inset = LocalInset.current
    val busy = app.progress(now)
    SectionHeading("Build now")
    val automatic = app.pauses?.get("automatic")
    val words = when {
        busy != null -> null
        app.buildable != true -> app.blocked?.takeIf { it.isNotEmpty() } ?: "This app cannot be built from here."
        app.hasSomethingToBuild ->
            (app.nextAt?.takeIf { app.hasWaiting && !automatic.isHeld }?.let { "Skips the wait until ${Format.clock(it)}. " } ?: "") +
                "You review what goes out first."
        app.current -> "Nothing has changed, so a build would be identical."
        else -> "It is not known whether anything has changed since the last build."
    }
    val pad = Modifier.padding(horizontal = inset, vertical = 6.dp)
    if (busy != null) GlyphLabel(Glyph.dashedRing, Tone.violet, busy, pad.testTag("release.progress"))
    words?.let { Text(it, pad, style = Type.paragraph) }
    val request = app.request
    val last = app.lastRequest
    if (request == null && last != null && last.state in listOf("expired", "unconfirmed", "cancelled")) {
        Text("Last request, ${ReleaseWords.moment(last.stateAt, now)}: ${last.state}. ${last.detail.orEmpty()}", pad, style = Type.detail)
    }
    for ((kind, what) in listOf("automatic" to "Automatic builds", "external" to "Sending to external testers")) {
        val pause = app.pauses?.get(kind) ?: continue
        val held = when (pause.state) {
            "paused" -> "paused"
            "pausing" -> "pausing, waiting for the signing Mac"
            "resuming" -> "resuming, waiting for the signing Mac"
            else -> continue
        }
        Text(
            "$what: $held" + (pause.actor?.let { " by $it" } ?: "") + (pause.reason?.takeIf { it.isNotEmpty() }?.let { ". $it" } ?: ""),
            pad, style = Type.detail, color = Palette.orangeText,
        )
    }
    FlowRow(
        Modifier.padding(horizontal = inset, vertical = 8.dp),
        horizontalArrangement = Arrangement.spacedBy(10.dp), verticalArrangement = Arrangement.spacedBy(8.dp),
    ) {
        if (busy == null && app.buildable == true) {
            if (app.hasSomethingToBuild) {
                FleetButton("Review build", { state.offerBuild(view, app) }, Modifier.testTag("release.build"), ButtonKind.primary)
            } else if (app.canRebuild == true) {
                FleetButton(
                    "Build anyway", { state.offerBuild(view, app, app.platforms.map { it.id }) },
                    Modifier.testTag("release.build"), ButtonKind.tonal,
                )
            }
        }
        if (request != null && request.state == "queued") {
            FleetButton(
                "Cancel request",
                { state.offer { account, answered -> ReleaseSpecs.cancel(app, request.id, account, answered) } },
                Modifier.testTag("release.cancel"), ButtonKind.tonal,
            )
        }
        for ((kind, what) in listOf("automatic" to "automatic builds", "external" to "external testers")) {
            val pause = app.pauses?.get(kind) ?: continue
            FleetButton(
                "${if (pause.isHeld) "Resume" else "Pause"} $what",
                { state.offer { account, answered -> ReleaseSpecs.pause(app, kind, account, answered) } },
                Modifier.testTag("release.pause.$kind"), ButtonKind.tonal,
            )
        }
    }
}

/** Opens a pull request or a run's log in the browser; only a web address is followed. */
@Composable
private fun linkOpener(): (String) -> Unit {
    val context = LocalContext.current
    return { url ->
        if (url.startsWith("http://") || url.startsWith("https://")) {
            try {
                context.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url)))
            } catch (_: ActivityNotFoundException) {
                // A device with no browser has nothing to open it with.
            }
        }
    }
}
