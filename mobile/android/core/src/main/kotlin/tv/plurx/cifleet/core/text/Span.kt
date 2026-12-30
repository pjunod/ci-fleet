package tv.plurx.cifleet.core.text

/**
 * Durations as the collector's sentences write them (`cifleet/attention.py` `span`):
 * `4 s`, `14 min`, `2 min 12 s` when precise, `1 h 12 min`.
 */
object Span {
    fun text(seconds: Long, precise: Boolean = false): String {
        val total = maxOf(0L, seconds)
        if (total < 60) return "$total s"
        val minutes = total / 60
        val rest = total % 60
        if (minutes < 60) return if (precise && rest != 0L) "$minutes min $rest s" else "$minutes min"
        val hours = minutes / 60
        val left = minutes % 60
        return if (left != 0L) "$hours h $left min" else "$hours h"
    }
}
