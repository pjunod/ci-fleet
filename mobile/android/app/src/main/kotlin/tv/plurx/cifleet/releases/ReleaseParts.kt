package tv.plurx.cifleet.releases

import tv.plurx.cifleet.AppState
import tv.plurx.cifleet.control.Account
import tv.plurx.cifleet.control.ConfirmSpec
import tv.plurx.cifleet.core.model.ReleasesView
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.Tone

internal fun mark(state: String?): Pair<Glyph, Tone> = when (state) {
    "waiting" -> Glyph.triangle to Tone.orange
    "current" -> Glyph.check to Tone.blue
    "failed" -> Glyph.diamond to Tone.orange
    else -> Glyph.ring to Tone.neutral
}

/** Puts a Releases sheet up; releases are read again once the collector has answered it. */
internal fun AppState.offer(spec: (Account, () -> Unit) -> ConfirmSpec) {
    val current = session ?: return
    controls.ask(spec(current.account) { launch { current.fleet.releases.refresh() } }, current.account)
}

internal fun AppState.offerBuild(view: ReleasesView, app: ReleasesView.App, only: List<String>? = null) =
    offer { account, answered -> ReleaseSpecs.build(view, app, only, account, answered) }
