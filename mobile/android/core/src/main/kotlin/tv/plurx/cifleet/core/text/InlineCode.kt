package tv.plurx.cifleet.core.text

/**
 * A sentence from the collector, split at its backticks: identifiers the collector wraps in
 * backticks are set in a monospaced face. That is the only markup the attention model uses.
 */
data class InlineCode(val segments: List<Segment>) {
    data class Segment(val text: String, val isCode: Boolean = false)

    /** The sentence without markup, for VoiceOver and anywhere a face cannot change. */
    val plain: String get() = segments.joinToString("") { it.text }

    companion object {
        /** Splits [source] at its backticks. */
        operator fun invoke(source: String): InlineCode {
            val parts = source.split("`")
            // An unpaired backtick is text, not the start of a span that swallows the rest.
            if (parts.size % 2 != 1) return InlineCode(listOf(Segment(source)))
            return InlineCode(
                parts.mapIndexedNotNull { index, part ->
                    if (part.isEmpty()) null else Segment(part, isCode = index % 2 == 1)
                },
            )
        }
    }
}
