package tv.plurx.cifleet.core.text

import java.util.Calendar
import java.util.GregorianCalendar
import java.util.Locale
import java.util.TimeZone
import kotlin.math.abs
import kotlin.math.truncate
import tv.plurx.cifleet.core.model.Holder

/** Swift's `rounded()`: to the nearest whole number, halves away from zero. */
internal fun Double.roundedHalfAwayFromZero(): Double {
    val whole = truncate(this)
    return if (abs(this - whole) >= 0.5) whole + (if (this < 0) -1.0 else 1.0) else whole
}

/** How the screens write the quantities the collector sends: memory, clock times, short ids. */
object Format {
    /** `64 GiB`, `6.8 GiB`: binary gigabytes, one decimal only when it says something. */
    fun gib(bytes: Long, unit: Boolean = true): String = gibOf(bytes.toDouble() / 1_073_741_824, unit)

    /** The same from MiB, as the ledger and the scheduler count memory: dividing, where multiplying up to bytes overflows. */
    fun gibMiB(mib: Long, unit: Boolean = true): String = gibOf(mib.toDouble() / 1024, unit)

    private fun gibOf(value: Double, unit: Boolean): String {
        val rounded = (value * 10).roundedHalfAwayFromZero() / 10
        val text = if (rounded == rounded.roundedHalfAwayFromZero() || rounded >= 100) {
            rounded.roundedHalfAwayFromZero().toLong().toString()
        } else {
            rounded.toString()
        }
        return if (unit) "$text GiB" else text
    }

    /** `mem=32G` from a claim's need in MiB. A change intent needs no room and says nothing. */
    fun need(memoryMiB: Long?, cpus: Long?): String {
        val parts = mutableListOf<String>()
        if (memoryMiB != null && memoryMiB > 0) parts.add("mem=${gibMiB(memoryMiB, unit = false)}G")
        if (cpus != null && cpus > 0) parts.add("cpu=$cpus")
        return parts.joinToString(" ")
    }

    /** A share as a whole percent, `78%`; null when there is no whole to take it of. */
    fun percent(part: Long, of: Long?): String? {
        if (of == null || of <= 0) return null
        return "${(part.toDouble() * 100 / of.toDouble()).roundedHalfAwayFromZero().toLong()}%"
    }

    /**
     * `09:14`, or `09:14:31` with seconds, in the device's time zone: the one place the device's
     * clock setting is used, to say when something happened in the reader's own day.
     */
    fun clock(epoch: Long, seconds: Boolean = false, zone: TimeZone = TimeZone.getDefault()): String {
        val calendar = GregorianCalendar(zone)
        calendar.timeInMillis = epoch * 1000
        val text = String.format(
            Locale.ROOT, "%02d:%02d", calendar.get(Calendar.HOUR_OF_DAY), calendar.get(Calendar.MINUTE),
        )
        return if (seconds) text + String.format(Locale.ROOT, ":%02d", calendar.get(Calendar.SECOND)) else text
    }

    /** `c-81d2`: a claim or intent as the ledger's own messages shorten it. */
    fun shortClaim(id: String): String = "c-" + id.take(4)

    /** `a-52c9b7`: an action, as `/api/attention` shortens it (`short_id`). */
    fun shortAction(id: String): String = "a-" + id.take(6)

    /**
     * The start of a session's ID: eight characters, enough to tell sessions apart. A device's session
     * leads with what it is (`android-301a18d9`, `ios-0a1b2c3d`, `console-…`), so its eight follow that
     * word: cut at eight it would read `android-` for every Android device.
     */
    fun shortSession(session: String): String {
        val word = session.substringBefore("-", "")
        return if (word.all(Char::isLetter) && word.any { it !in "abcdef" } && word.length < session.length - 1) {
            word + "-" + session.drop(word.length + 1).take(8)
        } else {
            session.take(8)
        }
    }

    /** `claude · 7f3a91c2`: who holds something, by harness and the start of its session. */
    fun holder(holder: Holder?): String {
        if (holder == null) return "unknown holder"
        val session = shortSession(holder.session ?: "")
        return if (session.isEmpty()) {
            holder.harness ?: holder.login
        } else {
            "${holder.harness ?: holder.login} · $session"
        }
    }

    /** `example/api` as `plurx`: a repository without its owner, where the row is short. */
    fun shortRepo(repo: String?): String =
        (repo ?: "").split("/").filter { it.isNotEmpty() }.lastOrNull() ?: ""

    /** A runner's pool as the collector names pools: its labels without `self-hosted`. */
    fun pool(labels: List<String>?): String =
        (labels ?: emptyList()).filter { it != "self-hosted" }.joinToString(" · ")
}
