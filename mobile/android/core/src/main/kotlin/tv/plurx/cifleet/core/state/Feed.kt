package tv.plurx.cifleet.core.state

import java.util.concurrent.atomic.AtomicInteger
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import tv.plurx.cifleet.core.net.CollectorError
import tv.plurx.cifleet.core.net.Reading

/** A feed the poller can refresh without knowing what it reads. */
interface PolledFeed {
    /** What it reads, as a person would say it: "the fleet snapshot". */
    val name: String

    /** How many visible screens show it. A feed nobody watches is not polled. */
    val watchers: AtomicInteger
    val freshness: Freshness
    val hasValue: Boolean
    suspend fun refresh()
}

/** What a feed holds at one moment: the last value read, when, and how far to trust it. */
data class FeedState<Value>(
    val value: Value? = null,
    val freshness: Freshness = Freshness(),
    /** The collector's clock at the last answer. */
    val answeredCollector: Long? = null,
    /** The device's clock (milliseconds) at that moment. */
    val answeredDevice: Long? = null,
    val generated: Long? = null,
    val polls: Int = 0,
) {
    /**
     * The collector's clock now: its last answer plus the time since, so no age depends on the
     * device's idea of the time of day.
     */
    fun collectorNow(atMillis: Long): Long? {
        val collector = answeredCollector ?: return null
        val device = answeredDevice ?: return null
        return collector + maxOf(0, (atMillis - device) / 1000)
    }

    /** Seconds since the collector built what is shown. */
    fun age(atMillis: Long): Long? {
        val now = collectorNow(atMillis) ?: return null
        val generated = generated ?: return null
        return maxOf(0, now - generated)
    }

    /** Seconds since the collector last answered this device. */
    fun sinceAnswer(atMillis: Long): Long? = answeredDevice?.let { maxOf(0, (atMillis - it) / 1000) }
}

/**
 * One collector read, kept current.
 *
 * What was read stays when a later poll fails, so a screen shows it dated and dimmed instead of
 * going blank; `freshness` says which of the two it is.
 *
 * @param isFresh whether the value itself says the collector's view is current (`fresh` on the
 *   attention view and the snapshot); a read that carries no such word is as fresh as its answer.
 */
class Feed<Value : Any>(
    override val name: String,
    private val clock: () -> Long = System::currentTimeMillis,
    private val isFresh: (Value) -> Boolean = { true },
    private val load: suspend () -> Reading<Value>,
) : PolledFeed {
    private val held = MutableStateFlow(FeedState<Value>())
    val state: StateFlow<FeedState<Value>> = held.asStateFlow()

    override val watchers = AtomicInteger(0)
    override val freshness: Freshness get() = held.value.freshness
    override val hasValue: Boolean get() = held.value.value != null
    val value: Value? get() = held.value.value

    override suspend fun refresh() {
        try {
            val reading = load()
            val now = reading.now ?: reading.generated
            held.update { before ->
                before.copy(
                    value = reading.value,
                    generated = reading.generated,
                    answeredCollector = now ?: before.answeredCollector,
                    answeredDevice = if (now != null) clock() else before.answeredDevice,
                    freshness = before.freshness.answered(isFresh(reading.value)),
                    polls = before.polls + 1,
                )
            }
        } catch (error: CollectorError) {
            held.update { it.copy(freshness = it.freshness.failed(error, reading = name), polls = it.polls + 1) }
        }
    }
}
