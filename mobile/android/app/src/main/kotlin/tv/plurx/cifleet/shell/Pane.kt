package tv.plurx.cifleet.shell

import androidx.compose.runtime.compositionLocalOf
import tv.plurx.cifleet.core.nav.Route

/**
 * Where a screen stands on a tablet, when it stands beside another: a list, or the detail of what
 * the list has chosen. On a phone there is no pane and every screen is pushed.
 */
class Pane(
    val side: Side,
    /** The first screen of its pane: it has no way back, and a detail lays itself out across the pane. */
    val root: Boolean,
    /** What the list has open beside it. */
    val chosen: Route? = null,
    /** Opens what a list's row names beside the list. */
    val open: (Route) -> Unit = {},
) {
    enum class Side { list, detail }
}

val LocalPane = compositionLocalOf<Pane?> { null }

/** The window is as wide as a tablet's (840 dp or more): the shell is a rail and panes. */
val LocalWide = compositionLocalOf { false }
