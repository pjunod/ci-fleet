package tv.plurx.cifleet.shell

import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import tv.plurx.cifleet.core.nav.Deeplink
import tv.plurx.cifleet.core.nav.Destination
import tv.plurx.cifleet.core.nav.Route

/**
 * Where the app is: the chosen destination, what is pushed on each, and each root's segment.
 * Taps, links and the launch intent all move it through `open`.
 */
class Navigator {
    var destination by mutableStateOf(Destination.now)
    private val paths = mutableStateMapOf<Destination, List<Route>>()
    private val segments = mutableStateMapOf<Destination, String>()

    fun open(link: Deeplink) {
        destination = link.destination
        paths[link.destination] = link.path
        link.segment?.let { segments[link.destination] = it }
    }

    /** Pushes a screen on the destination now shown. */
    fun push(route: Route) {
        paths[destination] = path(destination) + route
    }

    /**
     * Shows a screen beside a list: it replaces whatever stood at `depth` on the destination now
     * shown, and what was pushed on that.
     */
    fun show(depth: Int, route: Route) {
        paths[destination] = path(destination).take(depth) + route
    }

    /** Goes back one screen; false when the destination's root is already shown. */
    fun pop(): Boolean {
        val path = path(destination)
        if (path.isEmpty()) return false
        paths[destination] = path.dropLast(1)
        return true
    }

    /** Choosing the destination already shown returns to its root, as a navigation bar does. */
    fun choose(next: Destination) {
        if (next == destination) paths[next] = emptyList() else destination = next
    }

    fun path(destination: Destination): List<Route> = paths[destination] ?: emptyList()

    /** A root's segment, kept across visits. */
    fun segment(destination: Destination): String? = segments[destination]

    fun setSegment(destination: Destination, segment: String) {
        segments[destination] = segment
    }
}
