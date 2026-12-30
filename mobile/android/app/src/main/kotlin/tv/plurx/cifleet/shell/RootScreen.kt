package tv.plurx.cifleet.shell

import androidx.activity.compose.BackHandler
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.defaultMinSize
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.ui.Alignment
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.NavigationBarItemDefaults
import androidx.compose.material3.Text
import androidx.compose.material3.adaptive.navigationsuite.NavigationSuiteDefaults
import androidx.compose.material3.adaptive.navigationsuite.NavigationSuiteScaffold
import androidx.compose.material3.adaptive.navigationsuite.NavigationSuiteType
import androidx.compose.material3.darkColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.produceState
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.delay
import tv.plurx.cifleet.AppState
import tv.plurx.cifleet.LocalApp
import tv.plurx.cifleet.control.ActionScreen
import tv.plurx.cifleet.control.ConfirmSheetHost
import tv.plurx.cifleet.coordination.CoordinationScreen
import tv.plurx.cifleet.coordination.RequestScreen
import tv.plurx.cifleet.core.nav.Destination
import tv.plurx.cifleet.core.nav.Route
import tv.plurx.cifleet.fleet.FleetRootScreen
import tv.plurx.cifleet.fleet.HostScreen
import tv.plurx.cifleet.incident.IncidentScreen
import tv.plurx.cifleet.incident.JournalScreen
import tv.plurx.cifleet.jobs.JobsScreen
import tv.plurx.cifleet.jobs.WaitingJobScreen
import tv.plurx.cifleet.more.MoreListScreen
import tv.plurx.cifleet.more.DevicesScreen
import tv.plurx.cifleet.more.MoreScreen
import tv.plurx.cifleet.more.NotificationsScreen
import tv.plurx.cifleet.now.NowScreen
import tv.plurx.cifleet.releases.ReleaseScreen
import tv.plurx.cifleet.theme.FleetIcon
import tv.plurx.cifleet.theme.FleetIconMark
import tv.plurx.cifleet.theme.Palette
import tv.plurx.cifleet.theme.Type

private val scheme = darkColorScheme(
    primary = Palette.blue, onPrimary = Palette.canvas, secondary = Palette.blueText, tertiary = Palette.violet,
    background = Palette.canvas, onBackground = Palette.text, surface = Palette.canvas, onSurface = Palette.text,
    surfaceVariant = Palette.bar, onSurfaceVariant = Palette.secondary, surfaceContainer = Palette.bar,
    surfaceContainerLow = Palette.bar, surfaceContainerHigh = Palette.bar, surfaceContainerHighest = Palette.tonal,
    outline = Palette.outline, outlineVariant = Palette.rule, error = Palette.orange, onError = Palette.canvas,
    secondaryContainer = Palette.selected, onSecondaryContainer = Palette.text, scrim = Palette.scrim,
    inverseSurface = Palette.inverse, inverseOnSurface = Palette.canvas, inversePrimary = Palette.inverseAction,
)

internal val Destination.icon: FleetIcon
    get() = when (this) {
        Destination.now -> FleetIcon.now
        Destination.fleet -> FleetIcon.fleet
        Destination.jobs -> FleetIcon.jobs
        Destination.coordination -> FleetIcon.coordination
        Destination.more -> FleetIcon.more
    }

/** The navigation bar's word: the renderings shorten Coordination to fit five. */
internal val Destination.short: String get() = if (this == Destination.coordination) "Coord" else title

/** A destination's own screen. */
@Composable
internal fun RootFor(destination: Destination) {
    when (destination) {
        Destination.now -> NowScreen()
        Destination.fleet -> FleetRootScreen()
        Destination.jobs -> JobsScreen()
        Destination.coordination -> CoordinationScreen()
        Destination.more -> MoreScreen()
    }
}

/** The screen a route names, wherever it is shown: pushed on a phone, in a pane on a tablet. */
@Composable
internal fun Pushed(route: Route) {
    when (route) {
        is Route.Host -> HostScreen(route.name)
        is Route.Job -> WaitingJobScreen(route.id)
        is Route.Incident -> IncidentScreen(route.id)
        is Route.Action -> ActionScreen(route.id)
        is Route.Journal -> JournalScreen(route.id)
        is Route.Request -> RequestScreen(route.id)
        is Route.List -> MoreListScreen(route.list)
        is Route.Release -> ReleaseScreen(route.app)
        Route.Notifications -> NotificationsScreen()
        Route.Devices -> DevicesScreen()
    }
}

/** The narrowest window that gets the tablet's rail and panes: Material's expanded width. */
private val wideFrom = 840.dp

/**
 * The shell. A window as wide as a tablet's gets the rail and panes (TabletShell.kt); a narrower one,
 * a phone or a tablet's window split small, gets the navigation bar and one screen at a time. One
 * `Fleet` holds every read; it polls only while the activity is started, and only what the visible
 * screen watches.
 */
@Composable
fun RootScreen(app: AppState) {
    val tick by produceState(System.currentTimeMillis()) {
        while (true) {
            delay(1000)
            value = System.currentTimeMillis()
        }
    }
    // The in-flight list is the signed-in operator's own, so the reads are made again as them.
    LaunchedEffect(app.session?.account?.who?.login) { app.operatorChanged() }
    CompositionLocalProvider(LocalApp provides app, LocalTick provides tick) {
        MaterialTheme(colorScheme = scheme) {
            BoxWithConstraints {
                // Wide and tall enough for the rail's seven marks: a phone on its side is still a phone.
                val wide = maxWidth >= wideFrom && maxHeight >= 520.dp
                CompositionLocalProvider(LocalWide provides wide) {
                    if (wide) TabletShell(app) else PhoneShell(app)
                    ConfirmSheetHost()
                }
            }
        }
    }
}

/** A count on a destination's icon, at the pill's upper right as rendered: orange with dark figures, never red. */
@Composable
internal fun CountBadge(count: Long, modifier: Modifier = Modifier) {
    Box(
        modifier.defaultMinSize(minWidth = 16.dp).height(16.dp).background(Palette.orange, CircleShape).padding(horizontal = 4.dp),
        contentAlignment = Alignment.Center,
    ) { Text("$count", fontSize = 11.sp, lineHeight = 16.sp, fontWeight = FontWeight.Bold, color = Palette.canvas) }
}

/** The phone: the navigation bar with its five destinations, and the screen on top of the chosen one's stack. */
@Composable
private fun PhoneShell(app: AppState) {
    val navigator = app.navigator
    val counts = app.session?.fleet?.attention?.collect()?.value?.counts
    val badges = mapOf(Destination.now to (counts?.attention ?: 0), Destination.coordination to (counts?.requests ?: 0))
    val items = NavigationSuiteDefaults.itemColors(
        navigationBarItemColors = NavigationBarItemDefaults.colors(
            selectedIconColor = Palette.text, selectedTextColor = Palette.text, indicatorColor = Palette.selected,
            unselectedIconColor = Palette.secondary, unselectedTextColor = Palette.secondary,
        ),
    )
    NavigationSuiteScaffold(
        navigationSuiteItems = {
            for (destination in Destination.entries) {
                val selected = navigator.destination == destination
                val count = badges[destination] ?: 0
                item(
                    selected = selected,
                    onClick = { navigator.choose(destination) },
                    icon = {
                        Box {
                            FleetIconMark(destination.icon, if (selected) Palette.text else Palette.secondary, 22.dp)
                            if (count > 0) CountBadge(count, Modifier.offset(x = 19.dp, y = (-9).dp))
                        }
                    },
                    modifier = Modifier.testTag("tab.${destination.raw}").semantics {
                        contentDescription = if (count > 0) "${destination.title}, $count waiting for you" else destination.title
                    },
                    label = {
                        Text(
                            destination.short,
                            style = Type.tab.copy(fontWeight = if (selected) FontWeight.Bold else FontWeight.Medium),
                            color = if (selected) Palette.text else Palette.secondary,
                        )
                    },
                    colors = items,
                )
            }
        },
        // Below the tablet's width this is always the bar: a rail comes only with the tablet's panes.
        layoutType = NavigationSuiteType.NavigationBar,
        navigationSuiteColors = NavigationSuiteDefaults.colors(navigationBarContainerColor = Palette.bar),
        containerColor = Palette.canvas,
        contentColor = Palette.text,
    ) {
        val path = navigator.path(navigator.destination)
        BackHandler(enabled = path.isNotEmpty()) { navigator.pop() }
        when (val route = path.lastOrNull()) {
            null -> RootFor(navigator.destination)
            else -> Pushed(route)
        }
    }
}
