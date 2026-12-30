package tv.plurx.cifleet.now

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.IntrinsicSize
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.RowScope
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.withStyle
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import tv.plurx.cifleet.LocalApp
import tv.plurx.cifleet.control.ControlSpecs
import tv.plurx.cifleet.core.model.Attention
import tv.plurx.cifleet.core.nav.Deeplink
import tv.plurx.cifleet.core.nav.Destination
import tv.plurx.cifleet.core.nav.Route
import tv.plurx.cifleet.core.state.FeedState
import tv.plurx.cifleet.core.state.Freshness
import tv.plurx.cifleet.core.text.Format
import tv.plurx.cifleet.core.text.InlineCode
import tv.plurx.cifleet.core.text.Span
import tv.plurx.cifleet.jobs.JobRow
import tv.plurx.cifleet.shell.BarAction
import tv.plurx.cifleet.shell.FleetBar
import tv.plurx.cifleet.shell.LocalTick
import tv.plurx.cifleet.shell.ScreenFrame
import tv.plurx.cifleet.shell.collect
import tv.plurx.cifleet.theme.ClassBar
import tv.plurx.cifleet.theme.CodeText
import tv.plurx.cifleet.theme.FleetIcon
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.GlyphLabel
import tv.plurx.cifleet.theme.Hairline
import tv.plurx.cifleet.theme.LinkRow
import tv.plurx.cifleet.theme.NavigationRow
import tv.plurx.cifleet.theme.Notice
import tv.plurx.cifleet.theme.Palette
import tv.plurx.cifleet.theme.PlainRow
import tv.plurx.cifleet.theme.SectionHeading
import tv.plurx.cifleet.theme.Tone
import tv.plurx.cifleet.theme.Type
import tv.plurx.cifleet.theme.mono

/** Now: what needs a person, what they have in flight, and what is waiting (png/AndroidNow.png). */
@Composable
fun NowScreen() {
    val app = LocalApp.current
    ScreenFrame(
        bar = { _, _ ->
            FleetBar("Now") {
                // Search arrives with the lists it searches.
                BarAction(FleetIcon.search, "Search, not built yet")
                BarAction(FleetIcon.account, app.session?.account?.who?.let { "Signed in as ${it.login}" } ?: "Not signed in") {
                    app.navigator.open(Deeplink(Destination.more))
                }
            }
        },
        pinned = { fleet, _ -> StatusLine(fleet.attention.collect()) },
    ) { fleet, clock ->
        val attention = fleet.attention.collect().value ?: return@ScreenFrame
        CountStrip(attention.counts)
        val unread = attention.unavailable ?: emptyList()
        if (unread.isNotEmpty()) {
            Notice(
                Glyph.triangle, "Not everything could be read",
                "The collector could not read ${unread.joinToString(", ")}. A dash is an unknown count, not zero.",
            )
        }
        NeedsYou(attention.items, complete = unread.isEmpty())
        InFlightSection(attention.inFlight, attention.inFlightScope)
        UnansweredSection()
        WaitingSection(attention.waiting, clock.now)
    }
}

/** "● collector live   polled 4 s ago   △ agents 5 of 6", or what is true instead. */
@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun StatusLine(model: FeedState<Attention>) {
    val tick = LocalTick.current
    FlowRow(
        Modifier.fillMaxWidth().padding(start = 16.dp, end = 16.dp, bottom = 14.dp).testTag("now.status"),
        horizontalArrangement = Arrangement.spacedBy(12.dp), verticalArrangement = Arrangement.spacedBy(4.dp),
    ) {
        @Composable
        fun aged(what: String, seconds: Long?) {
            if (seconds != null) Text("$what ${Span.text(seconds)} ago", style = Type.caption)
        }
        when (model.freshness.link) {
            Freshness.Link.Connecting -> GlyphLabel(Glyph.ring, Tone.neutral, "reading the collector")
            Freshness.Link.Live -> {
                GlyphLabel(Glyph.dot, Tone.blue, "collector live")
                aged("polled", model.age(tick))
            }
            Freshness.Link.CollectorStale -> {
                GlyphLabel(Glyph.triangle, Tone.orange, "collector stale")
                aged("last forge poll", model.age(tick))
            }
            is Freshness.Link.Stale -> {
                GlyphLabel(Glyph.triangle, Tone.orange, "stale")
                aged("last answer", model.sinceAnswer(tick))
            }
            is Freshness.Link.Unavailable -> {
                GlyphLabel(Glyph.diamond, Tone.orange, "collector unavailable")
                aged("last answer", model.sinceAnswer(tick))
            }
        }
        val sources = model.value?.sources
        val reporting = sources?.reporting
        val expected = sources?.expected
        if (model.freshness.isLive && reporting != null && expected != null) {
            val short = reporting < expected
            GlyphLabel(if (short) Glyph.triangle else Glyph.dot, if (short) Tone.orange else Tone.blue, "agents $reporting of $expected")
        }
    }
}

@Composable
private fun CountStrip(counts: Attention.Counts?) {
    @Composable
    fun RowScope.cell(count: Long?, noun: String, suffix: String, glyph: Glyph, tone: Tone, leading: Dp) {
        val label = (if (count == 1L) noun else noun + "s") + suffix
        Column(
            Modifier.weight(1f).heightIn(min = 44.dp).padding(start = leading, top = 12.dp, bottom = 12.dp)
                .clearAndSetSemantics { contentDescription = count?.let { "$it $label" } ?: "$label: not read" },
            verticalArrangement = Arrangement.spacedBy(4.dp),
        ) {
            Text(count?.toString() ?: "–", style = Type.figure)
            GlyphLabel(glyph, tone, label)
        }
    }

    @Composable
    fun divider() = Box(Modifier.width(1.dp).fillMaxHeight().background(Palette.rule))
    Column(Modifier.padding(horizontal = 16.dp)) {
        Hairline()
        Row(Modifier.fillMaxWidth().height(IntrinsicSize.Min)) {
            cell(counts?.incidents, "incident", "", Glyph.diamond, Tone.orange, 0.dp)
            divider()
            cell(counts?.jobsWaiting, "job", " waiting", Glyph.triangle, Tone.orange, 14.dp)
            divider()
            cell(counts?.requests, "request", "", Glyph.dashedRing, Tone.violet, 14.dp)
        }
        Hairline()
    }
}

@Composable
private fun NeedsYou(items: List<Attention.Item>, complete: Boolean) {
    val navigator = LocalApp.current.navigator
    SectionHeading("Needs you")
    if (items.isEmpty()) {
        PlainRow(if (complete) Glyph.check else Glyph.ring, if (complete) Tone.blue else Tone.neutral) {
            Text(if (complete) "Nothing needs you." else "Nothing that could be read needs you.", style = Type.rowTitle)
        }
    }
    for (item in items) {
        val glyph = Glyph(item.glyph)
        NavigationRow(
            onClick = { item.target?.let { Deeplink.of(it, Destination.now) }?.let(navigator::open) },
            modifier = Modifier.testTag("now.item.${item.kind}").semantics(mergeDescendants = true) {
                contentDescription = "${glyph.spoken}: ${InlineCode(item.title).plain}. ${InlineCode(item.detail ?: "").plain}"
            },
            glyph = glyph, tone = Tone(item.tone),
        ) {
            CodeText(item.title, style = Type.rowTitle)
            item.detail?.let { CodeText(it, style = Type.detail) }
        }
    }
}

@Composable
private fun InFlightSection(actions: List<Attention.InFlight>, scope: String?) {
    if (actions.isEmpty()) return
    val navigator = LocalApp.current.navigator
    SectionHeading("In flight", if (scope == "actor") "your actions" else "all operators")
    for (action in actions) {
        val tone = Tone(action.tone)
        NavigationRow(
            onClick = { navigator.push(Route.Action(action.actionID)) },
            modifier = Modifier.testTag("now.inflight").semantics(mergeDescendants = true) {},
            glyph = Glyph(action.glyph), tone = tone,
            trailing = { action.shortID?.let { Text(it, Modifier.padding(top = 2.dp), style = Type.detail.mono) } },
        ) {
            Text(action.title, style = Type.rowTitle)
            // The journal's state in the tone of "requested, not confirmed"; the probe's fact after it, plain.
            Text(
                buildAnnotatedString {
                    withStyle(SpanStyle(color = tone.text)) { append(action.stateText ?: "") }
                    if (!action.detail.isNullOrEmpty()) append(" " + action.detail)
                },
                style = Type.detail,
            )
        }
    }
}

/**
 * Controls this device sent that the collector never answered. Each stays here until the collector
 * says what became of it; asking sends its own request ID again.
 */
@Composable
private fun UnansweredSection() {
    val app = LocalApp.current
    val account = app.session?.account ?: return
    if (account.unanswered.isEmpty()) return
    SectionHeading("Sent, no answer", "this device")
    for (kept in account.unanswered) {
        NavigationRow(
            onClick = { app.controls.ask(ControlSpecs.unanswered(kept), account) },
            modifier = Modifier.testTag("now.unanswered").semantics(mergeDescendants = true) {},
            glyph = Glyph.dashedRing, tone = Tone.violet,
        ) {
            Text(kept.request.title, style = Type.rowTitle)
            Text(
                "Sent ${Format.clock(kept.sentAt / 1000)}, ${kept.attempts} ${if (kept.attempts == 1) "attempt" else "attempts"}. Outcome unknown.",
                style = Type.detail, color = Palette.violetText,
            )
        }
    }
}

/** The renderings show the two jobs a person can do most about, then the way to the rest. */
private const val PREVIEW = 2

@Composable
private fun WaitingSection(waiting: Attention.Waiting, now: Long?) {
    val navigator = LocalApp.current.navigator
    SectionHeading("Waiting jobs", "${waiting.total}")
    if (waiting.total == 0L) {
        PlainRow(Glyph.check, Tone.blue) { Text("No job is waiting.", style = Type.rowTitle) }
        return
    }
    ClassBar(waiting.byClass, Modifier.padding(horizontal = 16.dp, vertical = 14.dp))
    Hairline()
    waiting.jobs.take(PREVIEW).forEach { JobRow(it, now) }
    LinkRow("All ${waiting.total} waiting jobs") { navigator.open(Deeplink(Destination.jobs)) }
}
