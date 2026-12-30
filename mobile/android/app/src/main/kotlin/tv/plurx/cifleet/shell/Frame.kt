package tv.plurx.cifleet.shell

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Intent
import androidx.compose.foundation.background
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.ui.platform.LocalContext
import tv.plurx.cifleet.core.nav.url
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.ui.Alignment
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.RowScope
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.WindowInsetsSides
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.only
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.statusBars
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.IconButton
import androidx.compose.material3.PrimaryTabRow
import androidx.compose.material3.Tab
import androidx.compose.material3.TabRowDefaults.tabIndicatorOffset
import androidx.compose.material3.Scaffold
import androidx.compose.material3.SnackbarHostState
import androidx.compose.material3.Text
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.material3.pulltorefresh.PullToRefreshBox
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.compositionLocalOf
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import kotlinx.coroutines.launch
import tv.plurx.cifleet.LocalApp
import tv.plurx.cifleet.core.nav.Deeplink
import tv.plurx.cifleet.core.nav.Destination
import tv.plurx.cifleet.core.state.Feed
import tv.plurx.cifleet.core.state.FeedState
import tv.plurx.cifleet.core.state.Fleet
import tv.plurx.cifleet.core.state.Freshness
import tv.plurx.cifleet.core.state.PolledFeed
import tv.plurx.cifleet.core.text.Span
import tv.plurx.cifleet.theme.Clock
import tv.plurx.cifleet.theme.FleetIcon
import tv.plurx.cifleet.theme.FleetIconMark
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.LinkRow
import tv.plurx.cifleet.theme.Notice
import tv.plurx.cifleet.theme.Palette
import tv.plurx.cifleet.theme.Type

/** The device's clock, in milliseconds, moved once a second: what makes the ages on screen tick. */
val LocalTick = compositionLocalOf { 0L }

@Composable
fun <Value : Any> Feed<Value>.collect(): FeedState<Value> = state.collectAsStateWithLifecycle().value

/** Polls these feeds while this composable is on screen. */
@Composable
fun Watch(feeds: List<PolledFeed>) {
    val scope = rememberCoroutineScope()
    DisposableEffect(feeds) {
        for (feed in feeds) {
            feed.watchers.incrementAndGet()
            if (!feed.hasValue) scope.launch { feed.refresh() }
        }
        onDispose { feeds.forEach { feed -> feed.watchers.updateAndGet { maxOf(0, it - 1) } } }
    }
}

/** The sentence shown above a screen's content when it is not current. */
class StaleNotice private constructor(val glyph: Glyph, val title: String, val detail: String) {
    companion object {
        /**
         * @param held something was read before, and is still shown below.
         * @param sinceAnswer seconds since the collector last answered.
         */
        fun of(freshness: Freshness, held: Boolean, sinceAnswer: Long?): StaleNotice? {
            val known = sinceAnswer?.let { "What is below is what the collector said ${Span.text(it)} ago." }
            return when (val link = freshness.link) {
                Freshness.Link.Live -> null
                Freshness.Link.Connecting ->
                    if (held) null else StaleNotice(Glyph.ring, "Reading the collector", "Nothing has been read yet.")
                Freshness.Link.CollectorStale -> StaleNotice(
                    Glyph.triangle, "The collector's view is stale",
                    "It answers, but the forge has not answered it or its last poll is old. Counts and states may have changed.",
                )
                is Freshness.Link.Stale ->
                    StaleNotice(Glyph.triangle, "No answer for ${link.missed} polls", known ?: "Nothing has been read yet.")
                is Freshness.Link.Unavailable -> StaleNotice(
                    Glyph.diamond, "The collector cannot be reached",
                    listOf(link.reason, known ?: "Nothing has been read, so nothing is shown.").joinToString(" "),
                )
            }
        }
    }
}

/**
 * Said when the collector does not answer and Android has not been told this app may reach the
 * person's own networks: that, and not the collector, is then the likely reason.
 */
@Composable
fun LocalNetworkNotice(freshness: Freshness) {
    val app = LocalApp.current
    if (app.localNetwork || freshness.link !is Freshness.Link.Stale && freshness.link !is Freshness.Link.Unavailable) return
    Notice(
        Glyph.triangle, "Android is keeping this app off your network",
        "A collector on a LAN or tailnet address is reached only once you allow access to devices on the local network.",
        modifier = Modifier.testTag("screen.localnetwork"),
    )
    LinkRow("Allow local network access") { app.requestLocalNetwork() }
}

/** A top app bar action. One whose destination is not built yet says so to TalkBack and does nothing. */
@Composable
fun BarAction(icon: FleetIcon, label: String, onClick: () -> Unit = {}) {
    IconButton(onClick, Modifier.semantics { contentDescription = label }) { FleetIconMark(icon, Palette.text) }
}

/**
 * The overflow menu at a pushed screen's bar end: copies the screen's identifier (`noun`: "host name",
 * "job ID", "incident ID") and shares its deep link, as the iPhone's "⋯" does.
 */
@Composable
fun IdentifierMenu(noun: String, id: String, link: Deeplink) {
    val context = LocalContext.current
    var open by remember { mutableStateOf(false) }
    Box {
        BarAction(FleetIcon.overflow, "Share or copy $noun") { open = true }
        DropdownMenu(open, { open = false }, containerColor = Palette.tonal) {
            DropdownMenuItem({ Text("Copy $noun", style = Type.body) }, {
                open = false
                context.getSystemService(ClipboardManager::class.java)?.setPrimaryClip(ClipData.newPlainText(noun, id))
            })
            DropdownMenuItem({ Text("Share link", style = Type.body) }, {
                open = false
                val send = Intent(Intent.ACTION_SEND).setType("text/plain").putExtra(Intent.EXTRA_TEXT, link.url)
                context.startActivity(Intent.createChooser(send, null).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
            })
        }
    }
}

/** The small top app bar: a destination's name, or a pushed screen's title over one line about it. */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun FleetBar(
    title: String,
    subtitle: String? = null,
    mono: Boolean = false,
    back: Boolean = false,
    actions: @Composable RowScope.() -> Unit = {},
) {
    val navigator = LocalApp.current.navigator
    TopAppBar(
        title = {
            Column {
                Text(
                    title, Modifier.semantics { heading() },
                    style = if (mono) Type.title.copy(fontFamily = androidx.compose.ui.text.font.FontFamily.Monospace, fontWeight = androidx.compose.ui.text.font.FontWeight.Medium) else Type.title,
                    maxLines = 1, overflow = TextOverflow.Ellipsis,
                )
                if (subtitle != null) Text(subtitle, style = Type.subtitle, maxLines = 1, overflow = TextOverflow.Ellipsis)
            }
        },
        // A pane's first screen has nothing behind it to go back to.
        navigationIcon = { if (back && LocalPane.current?.root != true) BarAction(FleetIcon.back, "Back") { navigator.pop() } },
        actions = actions,
        colors = TopAppBarDefaults.topAppBarColors(containerColor = Palette.canvas, scrolledContainerColor = Palette.canvas),
        windowInsets = WindowInsets.statusBars,
    )
}

/**
 * The frame every screen shares: it watches the feeds the screen reads, says when the collector's
 * view is not current and which reads have no value, and dims what is shown when it is old. A screen
 * never reads as healthy on silence.
 *
 * @param needs the feeds this screen shows, besides the attention view.
 * @param pinned what stays under the bar while the rest scrolls: tabs, filter chips.
 * @param footer what stays above the navigation bar: a receipt.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ScreenFrame(
    bar: @Composable (Fleet?, Clock) -> Unit,
    needs: (Fleet) -> List<PolledFeed> = { emptyList() },
    snackbar: SnackbarHostState? = null,
    pinned: @Composable ColumnScope.(Fleet, Clock) -> Unit = { _, _ -> },
    footer: @Composable ColumnScope.(Fleet, Clock) -> Unit = { _, _ -> },
    content: @Composable ColumnScope.(Fleet, Clock) -> Unit,
) {
    val app = LocalApp.current
    val fleet = app.session?.fleet
    val tick = LocalTick.current
    val attention = fleet?.attention?.collect()
    val clock = Clock(tick, attention?.collectorNow(tick))
    val feeds = remember(fleet) { fleet?.let(needs) ?: emptyList() }
    Watch(feeds)
    val scope = rememberCoroutineScope()
    var refreshing by remember { mutableStateOf(false) }
    Scaffold(
        topBar = { bar(fleet, clock) },
        snackbarHost = { if (snackbar != null) FleetSnackbarHost(snackbar) },
        containerColor = Palette.canvas,
        contentColor = Palette.text,
        contentWindowInsets = WindowInsets.statusBars.only(WindowInsetsSides.Top),
    ) { padding ->
        Column(Modifier.padding(padding).fillMaxSize()) {
            if (fleet == null || attention == null) {
                if (app.ready) {
                    Notice(Glyph.triangle, "No collector is set", "Give the collector's address to see the fleet.")
                    LinkRow("Set the collector") { app.navigator.open(Deeplink(Destination.more)) }
                }
                return@Column
            }
            pinned(fleet, clock)
            PullToRefreshBox(
                isRefreshing = refreshing,
                onRefresh = {
                    scope.launch {
                        refreshing = true
                        fleet.refreshWatched()
                        refreshing = false
                    }
                },
                modifier = Modifier.weight(1f),
            ) {
                Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState())) {
                    // Beside a list, the list says it: the detail is dimmed and does not repeat the sentence.
                    if (LocalPane.current?.side != Pane.Side.detail) {
                        StaleNotice.of(attention.freshness, attention.value != null, attention.sinceAnswer(tick))?.let {
                            Notice(it.glyph, it.title, it.detail, modifier = Modifier.testTag("screen.notice"))
                        }
                        LocalNetworkNotice(attention.freshness)
                    }
                    // A read that has never answered is named: its section below is empty because it is unread.
                    val unread = feeds.filter { !it.hasValue && it.freshness.missed > 0 }
                    if (attention.freshness.isLive && unread.isNotEmpty()) {
                        Notice(
                            Glyph.triangle, "Not everything could be read",
                            "The collector did not answer for ${unread.joinToString(", ") { it.name }}. " +
                                "What is missing below is unread, not empty.",
                        )
                    }
                    // What is shown is the last thing read. When that is no longer current it stays, dimmed.
                    Column(Modifier.fillMaxWidth().alpha(if (attention.freshness.isLive) 1f else 0.55f)) { content(fleet, clock) }
                }
            }
            footer(fleet, clock)
        }
    }
}

/**
 * A root destination's segments as Material tabs (png/AndroidQueue.png): the chosen one in blue over
 * a short rounded indicator, a hairline under the row.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun <Segment : Enum<Segment>> SegmentTabs(
    segments: List<Segment>,
    selected: Segment,
    title: (Segment) -> String,
    tag: String,
    choose: (Segment) -> Unit,
) {
    PrimaryTabRow(
        selectedTabIndex = selected.ordinal,
        containerColor = Palette.canvas,
        contentColor = Palette.blueText,
        indicator = {
            Box(
                Modifier.tabIndicatorOffset(selected.ordinal, matchContentSize = false).fillMaxWidth().height(3.dp),
                contentAlignment = Alignment.Center,
            ) {
                Box(Modifier.width(44.dp).height(3.dp).background(Palette.blue, RoundedCornerShape(topStart = 3.dp, topEnd = 3.dp)))
            }
        },
        divider = { HorizontalDivider(color = Palette.rule) },
    ) {
        for (entry in segments) {
            // The tab's own slot, without Material's side padding: four words fit a phone's width.
            Tab(
                selected = entry == selected,
                onClick = { choose(entry) },
                modifier = Modifier.height(48.dp).testTag("$tag.${entry.name}"),
            ) {
                Text(
                    title(entry), Modifier.padding(horizontal = 4.dp), style = Type.section,
                    color = if (entry == selected) Palette.blueText else Palette.secondary, maxLines = 1, overflow = TextOverflow.Ellipsis,
                )
            }
        }
    }
}
