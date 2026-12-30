package tv.plurx.cifleet.core.state

import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch

/**
 * Runs `tick` every `interval` while visible, and not at all while hidden.
 *
 * The app is visible while its activity is started (`MainActivity` says so from `onStart` and `onStop`);
 * a hidden app makes no requests. Becoming visible
 * polls at once, so a screen opened after an hour does not show an hour-old view for five seconds.
 */
class Poller(
    private val scope: CoroutineScope,
    val intervalMillis: Long = 5_000,
    private val sleep: suspend (Long) -> Unit = { delay(it) },
    private val tick: suspend () -> Unit,
) {
    private var job: Job? = null

    val isRunning: Boolean get() = job != null

    @Synchronized
    fun setVisible(visible: Boolean) {
        if (visible && job == null) {
            job = scope.launch {
                while (isActive) {
                    tick()
                    sleep(intervalMillis)
                }
            }
        } else if (!visible) {
            job?.cancel()
            job = null
        }
    }
}
