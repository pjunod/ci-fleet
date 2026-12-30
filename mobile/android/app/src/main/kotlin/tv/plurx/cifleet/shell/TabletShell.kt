package tv.plurx.cifleet.shell

import androidx.activity.compose.BackHandler
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.DrawerValue
import androidx.compose.material3.ModalDrawerSheet
import androidx.compose.material3.ModalNavigationDrawer
import androidx.compose.material3.Text
import androidx.compose.material3.rememberDrawerState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.key
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.selected
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.launch
import tv.plurx.cifleet.AppState
import tv.plurx.cifleet.core.model.Attention
import tv.plurx.cifleet.core.nav.Deeplink
import tv.plurx.cifleet.core.nav.Destination
import tv.plurx.cifleet.core.nav.MoreList
import tv.plurx.cifleet.core.nav.Place
import tv.plurx.cifleet.core.nav.Route
import tv.plurx.cifleet.fleet.FleetRootScreen
import tv.plurx.cifleet.operations.OperationsPane
import tv.plurx.cifleet.releases.ReleasesList
import tv.plurx.cifleet.theme.FleetIcon
import tv.plurx.cifleet.theme.FleetIconMark
import tv.plurx.cifleet.theme.Hairline
import tv.plurx.cifleet.theme.LocalInset
import tv.plurx.cifleet.theme.Palette
import tv.plurx.cifleet.theme.Type
import tv.plurx.cifleet.theme.mono

/** The renderings' tablet at 1280 dp wide: the rail, the list beside it, and the rest for the detail. */
private object TabletMetrics {
    val rail = 80.dp
    val list = 400.dp
}

/** The places the rail carries (png/AndroidTabletOps.png); More follows them, and holds the rest. */
private val railPlaces = listOf(Place.now, Place.fleet, Place.jobs, Place.operations, Place.coordination)

/** What waits for a person at a place. Waiting jobs are counted on Jobs itself, not on the rail. */
private fun Place.badge(counts: Attention.Counts?): Long = if (this == Place.jobs) 0 else count(counts) ?: 0

private val Place.icon: FleetIcon
    get() = when (this) {
        Place.operations -> FleetIcon.operations
        else -> destination.icon
    }

/** The rail's word under a mark. */
private val Place.short: String get() = if (this == Place.operations) "Ops" else destination.short

/**
 * The tablet shell (png/AndroidTabletOps.png): a navigation rail, and beside it the place's screen.
 * Operations, Releases and Fleet are a list with what it has chosen next to it; every other place is one
 * pane that pushes as a phone's destination does. Panes are added, not features: each screen is the
 * phone's, and a link opens the same route on both.
 */
@Composable
internal fun TabletShell(app: AppState) {
    val navigator = app.navigator
    val path = navigator.path(navigator.destination)
    val place = Place.of(navigator.destination, path)
    val counts = app.session?.fleet?.attention?.collect()?.value?.counts
    val drawer = rememberDrawerState(DrawerValue.Closed)
    val scope = rememberCoroutineScope()
    fun go(link: Deeplink) {
        navigator.open(link)
        scope.launch { drawer.close() }
    }
    ModalNavigationDrawer(
        drawerContent = { PlacesSheet(place, navigator.destination == Destination.more && place == null, counts, ::go) },
        drawerState = drawer,
        // It opens from the rail's menu mark; a swipe from the edge belongs to the system's back.
        gesturesEnabled = drawer.isOpen,
        scrimColor = Palette.scrim,
    ) {
        Row(Modifier.fillMaxSize().background(Palette.canvas)) {
            Rail(
                place = place,
                more = navigator.destination == Destination.more && place != Place.operations,
                counts = counts,
                menu = { scope.launch { drawer.open() } },
                choose = { chosen ->
                    // Choosing the place already shown returns to its root, as a navigation bar does.
                    if (chosen.list == null) navigator.choose(chosen.destination) else navigator.open(chosen.link)
                },
                account = { navigator.open(Deeplink(Destination.more)) },
            )
            Box(Modifier.weight(1f).fillMaxHeight().navigationBarsPadding()) {
                when {
                    place == Place.operations -> ListDetail(path, base = 1) { OperationsPane() }
                    place == Place.releases -> ListDetail(path, base = 1) { ReleasesList() }
                    navigator.destination == Destination.fleet -> ListDetail(path, base = 0) { FleetRootScreen() }
                    else -> {
                        BackHandler(enabled = path.isNotEmpty()) { navigator.pop() }
                        when (val route = path.lastOrNull()) {
                            null -> RootFor(navigator.destination)
                            else -> key(route) { Pushed(route) }
                        }
                    }
                }
            }
        }
    }
}

/**
 * A list with what it has chosen beside it. The route at `base` on the destination's path is the
 * chosen one; what is pushed on it replaces it in the detail pane and goes back to it.
 *
 * @param base how many routes on the path belong to the list itself: one for a list under More.
 */
@Composable
private fun ListDetail(path: List<Route>, base: Int, list: @Composable () -> Unit) {
    val app = tv.plurx.cifleet.LocalApp.current
    val shown = path.drop(base)
    BackHandler(enabled = shown.size > 1) { app.navigator.pop() }
    Row(Modifier.fillMaxSize()) {
        Box(Modifier.width(TabletMetrics.list).fillMaxHeight()) {
            val pane = Pane(Pane.Side.list, root = true, chosen = shown.firstOrNull()) { app.navigator.show(base, it) }
            CompositionLocalProvider(LocalPane provides pane) { list() }
        }
        Box(Modifier.width(1.dp).fillMaxHeight().background(Palette.rule))
        Box(Modifier.weight(1f).fillMaxHeight()) {
            val top = shown.lastOrNull()
            if (top == null) {
                Text("Nothing is chosen.", Modifier.align(Alignment.Center), style = Type.body, color = Palette.secondary)
            } else {
                CompositionLocalProvider(LocalPane provides Pane(Pane.Side.detail, root = shown.size == 1), LocalInset provides 24.dp) {
                    key(top) { Pushed(top) }
                }
            }
        }
    }
}

// The rail

@Composable
private fun Rail(place: Place?, more: Boolean, counts: Attention.Counts?, menu: () -> Unit, choose: (Place) -> Unit, account: () -> Unit) {
    Column(
        Modifier.width(TabletMetrics.rail).fillMaxHeight().background(Palette.bar).statusBarsPadding().navigationBarsPadding()
            .verticalScroll(rememberScrollState()),
        horizontalAlignment = Alignment.CenterHorizontally,
    ) {
        RailMark(FleetIcon.menu, "Every place", "rail.menu", Palette.text, top = 12.dp, onClick = menu)
        Spacer(Modifier.height(20.dp))
        for (entry in railPlaces) {
            RailItem(entry.icon, entry.short, entry.title, "rail.${entry.raw}", entry == place, entry.badge(counts)) { choose(entry) }
        }
        RailItem(FleetIcon.more, "More", "More", "rail.more", more, 0, account)
        Spacer(Modifier.weight(1f))
        RailMark(FleetIcon.account, "Collector and account", "rail.account", Palette.secondary, top = 0.dp, onClick = account)
        Spacer(Modifier.height(12.dp))
    }
}

/** A mark on the rail with no word under it: the menu at its head, the account at its foot. */
@Composable
private fun RailMark(icon: FleetIcon, label: String, tag: String, tint: androidx.compose.ui.graphics.Color, top: Dp, onClick: () -> Unit) {
    Box(
        Modifier.padding(top = top).size(48.dp).clip(CircleShape).clickable(role = Role.Button, onClick = onClick)
            .testTag(tag).semantics { contentDescription = label },
        contentAlignment = Alignment.Center,
    ) { FleetIconMark(icon, tint, 24.dp) }
}

/** A place on the rail: its mark in a pill when chosen, its count at the pill's corner, its word under it. */
@Composable
private fun RailItem(icon: FleetIcon, word: String, title: String, tag: String, chosen: Boolean, count: Long, onClick: () -> Unit) {
    Column(
        Modifier.fillMaxWidth().height(68.dp).clickable(role = Role.Tab, onClick = onClick).testTag(tag).semantics(mergeDescendants = true) {
            contentDescription = if (count > 0) "$title, $count waiting for you" else title
            selected = chosen
        },
        horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.Center,
    ) {
        Box(Modifier.size(width = 56.dp, height = 32.dp), contentAlignment = Alignment.Center) {
            Box(Modifier.fillMaxSize().background(if (chosen) Palette.selected else androidx.compose.ui.graphics.Color.Transparent, CircleShape))
            FleetIconMark(icon, if (chosen) Palette.text else Palette.secondary, 22.dp)
            if (count > 0) CountBadge(count, Modifier.align(Alignment.TopEnd).offset(x = (-2).dp, y = (-4).dp))
        }
        Text(
            word, Modifier.padding(top = 4.dp),
            style = Type.tab.copy(fontWeight = if (chosen) FontWeight.Bold else FontWeight.Medium),
            color = if (chosen) Palette.text else Palette.secondary,
        )
    }
}

// Every place, behind the rail's menu

/**
 * Every place by name, with what waits at each: the rail's five, and beside them Capacity, pull
 * requests and the rest of More's lists (the iPad's sidebar holds the same list).
 */
@Composable
private fun PlacesSheet(place: Place?, account: Boolean, counts: Attention.Counts?, go: (Deeplink) -> Unit) {
    ModalDrawerSheet(
        drawerShape = RoundedCornerShape(topEnd = 16.dp, bottomEnd = 16.dp),
        drawerContainerColor = Palette.bar, drawerContentColor = Palette.text,
        modifier = Modifier.width(300.dp).testTag("places"),
    ) {
        Column(Modifier.fillMaxHeight().verticalScroll(rememberScrollState()).padding(horizontal = 12.dp)) {
            Text(
                "ci-fleet", Modifier.padding(start = 12.dp, top = 20.dp, bottom = 16.dp).semantics { heading() },
                style = Type.title.copy(fontFamily = FontFamily.Monospace, fontWeight = FontWeight.Bold, fontSize = 20.sp),
            )
            for (entry in Place.primary) PlaceRow(entry, entry == place, counts) { go(entry.link) }
            Text(
                "MORE", Modifier.padding(start = 12.dp, top = 20.dp, bottom = 8.dp).semantics { heading() },
                style = Type.caption.copy(fontWeight = FontWeight.SemiBold, letterSpacing = 0.78.sp), color = Palette.tertiary,
            )
            for (entry in Place.more) PlaceRow(entry, entry == place, counts) { go(entry.link) }
            Spacer(Modifier.weight(1f))
            Hairline(Modifier.padding(top = 12.dp))
            Box(
                Modifier.fillMaxWidth().height(52.dp).clip(RoundedCornerShape(9.dp)).clickable(role = Role.Button) { go(Deeplink(Destination.more)) }
                    .padding(horizontal = 12.dp).testTag("places.account"),
                contentAlignment = Alignment.CenterStart,
            ) { Text("Collector and account", style = Type.body, color = if (account) Palette.blueText else Palette.secondary) }
        }
    }
}

@Composable
private fun PlaceRow(place: Place, chosen: Boolean, counts: Attention.Counts?, onClick: () -> Unit) {
    val count = place.count(counts) ?: 0
    Row(
        Modifier.fillMaxWidth().height(48.dp).clip(RoundedCornerShape(9.dp))
            .background(if (chosen) Palette.tonal else androidx.compose.ui.graphics.Color.Transparent)
            .clickable(role = Role.Tab, onClick = onClick).padding(horizontal = 12.dp).testTag("places.${place.raw}")
            .semantics(mergeDescendants = true) {
                contentDescription = if (count > 0) "${place.title}, $count waiting for you" else place.title
                selected = chosen
            },
        verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        Text(place.title, Modifier.weight(1f), style = Type.rowTitle.copy(fontWeight = if (chosen) FontWeight.SemiBold else FontWeight.Normal), maxLines = 1)
        if (count > 0) Text("$count", style = Type.body.mono.copy(fontWeight = FontWeight.Medium), color = Palette.orangeText)
    }
}
