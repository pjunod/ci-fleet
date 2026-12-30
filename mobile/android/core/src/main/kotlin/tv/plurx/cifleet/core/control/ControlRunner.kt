package tv.plurx.cifleet.core.control

import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import tv.plurx.cifleet.core.net.CollectorError

/**
 * Carries one control through [ControlMachine]: it asks the vault, sends, waits and retries as the
 * machine says, and holds the token only from the prompt to the answer.
 *
 * @param resuming a control kept from an earlier run whose outcome is unknown.
 * @param prompt what the biometric prompt says: "Drain runner 61".
 */
class ControlRunner(
    val request: ControlRequest,
    private val client: ControlClient,
    private val vault: TokenVault,
    private val pending: PendingControlStore,
    private val scope: CoroutineScope,
    resuming: PendingControl? = null,
    prompt: String? = null,
    private val clock: () -> Long = System::currentTimeMillis,
    private val sleep: suspend (Long) -> Unit = { delay(it) },
) {
    private val reason = prompt ?: request.title
    private val held = MutableStateFlow<ControlState>(
        resuming?.let { ControlState.Unknown(it.attempts) } ?: ControlState.Confirming,
    )
    val state: StateFlow<ControlState> = held.asStateFlow()

    /** Every state it has been in, oldest first. */
    val history: List<ControlState> get() = synchronized(past) { past.toList() }
    private val past = mutableListOf(held.value)

    private var token: String? = null
    private var firstSent: Long? = resuming?.sentAt
    private var work: Job? = null
    private var waiting: Job? = null

    /** The person's part: `Confirm` or `Cancel`. A cancel ends a wait before a retry at once. */
    @Synchronized
    fun send(event: ControlEvent) {
        val wait = waiting
        if (event is ControlEvent.Cancel && wait != null) {
            // The wait reports the cancel itself; sending it a second time would give up on the request.
            wait.cancel()
            return
        }
        val before = work
        work = scope.launch {
            before?.join()
            apply(event)
        }
    }

    /** Waits until nothing is in progress (tests). */
    suspend fun settle() {
        while (true) {
            val current = synchronized(this) { work } ?: return
            current.join()
            if (synchronized(this) { work } === current) return
        }
    }

    private suspend fun apply(event: ControlEvent) {
        val step = ControlMachine.reduce(held.value, event)
        if (step.state != held.value) {
            synchronized(past) { past.add(step.state) }
            held.value = step.state
        }
        for (effect in step.effects) {
            perform(effect)?.let { apply(it) }
        }
    }

    private suspend fun perform(effect: ControlEffect): ControlEvent? = when (effect) {
        ControlEffect.Remember -> {
            val sent = firstSent ?: clock().also { firstSent = it }
            pending.put(PendingControl(request, sent, 1))
            null
        }
        ControlEffect.Forget -> {
            pending.remove(request.id)
            null
        }
        ControlEffect.ReleaseToken -> {
            token = null
            null
        }
        ControlEffect.ReadToken -> try {
            token = vault.read(reason)
            ControlEvent.TokenReleased
        } catch (_: VaultError.Empty) {
            ControlEvent.TokenMissing
        } catch (error: VaultError.Denied) {
            ControlEvent.TokenDenied(error.reason)
        } catch (_: VaultError) {
            ControlEvent.TokenDenied("The Keystore could not release the token.")
        }
        is ControlEffect.Send -> {
            val token = token
            if (token == null) {
                ControlEvent.ConnectionLost
            } else {
                val sent = firstSent
                if (effect.attempt > 1 && sent != null) pending.put(PendingControl(request, sent, effect.attempt))
                try {
                    ControlEvent.Answered(client.send(request, token))
                } catch (_: CollectorError) {
                    ControlEvent.ConnectionLost
                }
            }
        }
        is ControlEffect.Retry -> {
            // The wait is its own job so that a cancel from the person ends it without ending this one.
            val wait = scope.launch { sleep(effect.afterSeconds * 1000L) }
            synchronized(this) { waiting = wait }
            wait.join()
            synchronized(this) { waiting = null }
            if (wait.isCancelled) ControlEvent.Cancel else ControlEvent.RetryDue
        }
        ControlEffect.Identify -> {
            val who = token?.let {
                try {
                    client.whoami(it)
                } catch (error: CancellationException) {
                    throw error
                } catch (_: Exception) {
                    null
                }
            }
            ControlEvent.Identified(who?.canWrite, who?.addressAllowed)
        }
    }
}
