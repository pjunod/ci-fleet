package tv.plurx.cifleet.core.state

import tv.plurx.cifleet.core.net.CollectorError

/**
 * How far the screen can be trusted, from the outcomes of the polls.
 *
 * A screen is never shown as healthy on silence: one missed poll is tolerated, the second marks
 * what is shown as stale, and a connection that cannot be made marks the collector unavailable
 * at once. What was last read stays visible, dated, in every state.
 */
data class Freshness(val link: Link = Link.Connecting, val missed: Int = 0) {
    sealed interface Link {
        /** Nothing has answered yet. */
        data object Connecting : Link

        /** The last poll answered and the collector's own snapshot is fresh. */
        data object Live : Link

        /** The collector answers, but its snapshot is old or the forge is not answering it. */
        data object CollectorStale : Link

        /** This many polls in a row got no usable answer. */
        data class Stale(val missed: Int) : Link

        /** No connection can be made. */
        data class Unavailable(val reason: String) : Link
    }

    val isLive: Boolean get() = link == Link.Live

    fun answered(fresh: Boolean): Freshness = Freshness(if (fresh) Link.Live else Link.CollectorStale, 0)

    /** @param reading what was being read, for the sentence shown when the collector does not serve it. */
    fun failed(error: CollectorError, reading: String = "what needs you"): Freshness {
        val missed = missed + 1
        val next = when (error) {
            is CollectorError.Unreachable -> Link.Unavailable(error.reason)
            is CollectorError.NotServed -> Link.Unavailable("This collector does not serve $reading yet.")
            else -> when {
                missed >= MISSES_BEFORE_STALE -> Link.Stale(missed)
                // It was unreachable and now only times out: still nothing to show as current.
                link is Link.Unavailable -> Link.Stale(missed)
                else -> link
            }
        }
        return Freshness(next, missed)
    }

    companion object {
        const val MISSES_BEFORE_STALE = 2
    }
}
