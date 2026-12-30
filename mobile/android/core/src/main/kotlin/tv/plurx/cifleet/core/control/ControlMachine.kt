package tv.plurx.cifleet.core.control

import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import tv.plurx.cifleet.core.model.get
import tv.plurx.cifleet.core.model.string

/**
 * Where one control is between the person's tap and the collector's answer.
 *
 * The machine never says a control was carried out. `Accepted` means the collector recorded the
 * request and answered; what the owning tool then did is the journal's to say ([ActionPhase]).
 */
sealed interface ControlState {
    /** The confirm sheet is up; nothing has left the device. */
    data object Confirming : ControlState

    /**
     * The vault was asked for the token: the biometric prompt is up. `sent` attempts went before this
     * prompt and got no answer: none on the first ask, some when the person asks again from `Unknown`.
     */
    data class Authorizing(val sent: Int = 0) : ControlState

    /** Attempt `attempt` is on the wire. */
    data class Sending(val attempt: Int) : ControlState

    /** The connection dropped without an answer; the same request goes again shortly. */
    data class WaitingToRetry(val attempt: Int) : ControlState

    /** The collector said 403; it is being asked which of its two reasons applies. */
    data class Identifying(val message: String) : ControlState

    /** The collector answered yes. */
    data class Accepted(val outcome: ControlOutcome) : ControlState

    /** The collector answered no, or nothing was sent. */
    data class Refused(val refusal: ControlRefusal) : ControlState

    /** Sent `attempts` times with no answer that settles it: it may or may not have been recorded. */
    data class Unknown(val attempts: Int, val doubt: ControlDoubt = ControlDoubt.NoAnswer) : ControlState

    /** The person closed the sheet before anything was sent. */
    data object Cancelled : ControlState
}

/** Why the outcome of a control that was sent is not known. */
sealed interface ControlDoubt {
    /** The connection dropped or timed out on every attempt. */
    data object NoAnswer : ControlDoubt

    /** The collector answered that it could not say what it recorded (5xx), in its words. */
    data class Said(val message: String) : ControlDoubt

    /**
     * Something answered yes without the collector's JSON: a sign-in page of the network the device
     * is on, or another machine at that address. Nothing says the collector saw the request.
     */
    data class NotTheCollector(val status: Int) : ControlDoubt

    /**
     * The person asked again and nothing went: the prompt was not passed, or the token is gone. The
     * earlier attempts are as unanswered as they were.
     */
    data class NotAskedAgain(val reason: String) : ControlDoubt
}

/** What the collector said when it said yes. */
data class ControlOutcome(
    /** The journal's ID for the control; a coordination write has none. */
    val actionID: String? = null,
    /** The collector's own sentence: "queued for host2". */
    val result: String? = null,
    /** The collector had this request already and did not carry it out again. */
    val replayed: Boolean = false,
    /**
     * The record a coordination write returns, as it stands after the write: the request, the
     * hold, or the controller role.
     */
    val record: JsonElement? = null,
)

/** Why a control did not go through. In every case but `SettledBefore` and `Uncertain` nothing was done. */
sealed interface ControlRefusal {
    /** No token is kept on this device, or the collector did not accept it (401). */
    data class NotSignedIn(val message: String?) : ControlRefusal

    /** The person did not pass the biometric prompt, so the token was never read. */
    data class NotAuthenticated(val message: String) : ControlRefusal

    /** The token's account may not operate the fleet. */
    data class ReadOnly(val message: String) : ControlRefusal

    /** The collector takes no control from this device's address. */
    data class Address(val message: String) : ControlRefusal

    /** The collector recorded the request and refused it (409); `actionID` is its journal entry. */
    data class Conflict(val message: String, val actionID: String?) : ControlRefusal

    /**
     * The collector recorded the request and cannot say whether it took effect (the forge or the
     * owner never answered it). It is not sent again; `actionID` is its journal entry.
     */
    data class Uncertain(val message: String, val actionID: String?) : ControlRefusal

    /** A retry was refused after an attempt whose answer was lost: that attempt may be what did it. */
    data class SettledBefore(val message: String) : ControlRefusal

    /** Any other refusal, with the collector's status and words. */
    data class Rejected(val status: Int, val message: String) : ControlRefusal
}

/** The collector's answer to a write, as far as the machine reads it. */
data class ControlAnswer(val status: Int, val body: JsonElement? = null) {
    /**
     * The collector's own words. A refused admission says why in `reason`, and for a claim on
     * whichever host fits, each host's reason beside it.
     */
    val message: String
        get() {
            (body["error"].string ?: body["result"].string)?.let { return it }
            val reason = body["reason"].string ?: return "The collector answered $status."
            val hosts = body["hosts"] as? JsonArray ?: return reason
            val each = hosts.mapNotNull { row -> row["host"].string?.let { host -> row["reason"].string?.let { "$host: $it" } } }
            return if (each.isEmpty()) reason else reason + " (" + each.joinToString("; ") + ")"
        }
}

sealed interface ControlEvent {
    /** The person pressed the confirming button (or, from `Unknown`, asked again). */
    data object Confirm : ControlEvent
    data object Cancel : ControlEvent
    data object TokenReleased : ControlEvent

    /** No token is stored for this collector. */
    data object TokenMissing : ControlEvent

    /** The prompt was cancelled or failed. */
    data class TokenDenied(val reason: String) : ControlEvent
    data class Answered(val answer: ControlAnswer) : ControlEvent

    /** No answer: the connection dropped or timed out. */
    data object ConnectionLost : ControlEvent
    data object RetryDue : ControlEvent

    /** What `/api/whoami` said after a 403; null when it could not be asked. */
    data class Identified(val canWrite: Boolean?, val addressAllowed: Boolean?) : ControlEvent
}

/** What the runner must do after a transition. */
sealed interface ControlEffect {
    /** Keep the request on the device before it is first sent, so it survives the app. */
    data object Remember : ControlEffect

    /** Drop the kept request: the collector gave a definite answer. */
    data object Forget : ControlEffect

    /** Ask the vault for the token (this is the biometric prompt). */
    data object ReadToken : ControlEffect
    data class Send(val attempt: Int) : ControlEffect
    data class Retry(val afterSeconds: Int) : ControlEffect

    /** Ask `/api/whoami` which reason a 403 has. */
    data object Identify : ControlEffect

    /** Drop the token from memory. */
    data object ReleaseToken : ControlEffect
}

/**
 * The control state machine: a pure function from a state and an event to the next state and what
 * to do. It is the iOS machine (`ControlMachine.swift`) row for row; `ControlMachineTest` carries the
 * same table as `ControlMachineTests`.
 *
 * One request ID lives for the whole machine. Every attempt sends it, so the collector carries the
 * control out at most once however many times the connection drops.
 */
object ControlMachine {
    /** Attempts in one round, before the outcome is called unknown and the person is asked. */
    const val maxAttempts = 3

    /** Seconds before the second and the third attempt of a round. */
    val retryDelays = listOf(1, 3)

    /** What `Unknown` says when the person asked again and this device keeps no token any more. */
    const val noToken = "This device keeps no token for this collector any more."

    /**
     * The attempt that ends the round `attempt` is in. Attempts are counted across rounds, so that
     * asking again from `Unknown` goes on from the attempts already made: 1 to 3, then 4 to 6.
     */
    fun lastAttempt(attempt: Int): Int = (attempt + maxAttempts - 1) / maxAttempts * maxAttempts

    data class Step(val state: ControlState, val effects: List<ControlEffect> = emptyList())

    private val done = listOf(ControlEffect.Forget, ControlEffect.ReleaseToken)

    /** An event the state does not take leaves it where it is, with nothing to do. */
    fun reduce(state: ControlState, event: ControlEvent): Step = when {
        state is ControlState.Confirming && event is ControlEvent.Confirm ->
            Step(ControlState.Authorizing(), listOf(ControlEffect.ReadToken))
        // Asked again: the attempts already made still count, because any of them may have arrived.
        state is ControlState.Unknown && event is ControlEvent.Confirm ->
            Step(ControlState.Authorizing(state.attempts), listOf(ControlEffect.ReadToken))
        state is ControlState.Confirming && event is ControlEvent.Cancel -> Step(ControlState.Cancelled)
        // Given up on by the person; the collector may still hold it, and the journal will say.
        state is ControlState.Unknown && event is ControlEvent.Cancel ->
            Step(ControlState.Cancelled, listOf(ControlEffect.Forget))

        state is ControlState.Authorizing && event is ControlEvent.TokenReleased ->
            if (state.sent == 0) {
                Step(ControlState.Sending(1), listOf(ControlEffect.Remember, ControlEffect.Send(1)))
            } else {
                Step(ControlState.Sending(state.sent + 1), listOf(ControlEffect.Send(state.sent + 1)))
            }
        // Nothing went this time. When attempts went before, they are still unanswered: the control
        // stays unknown and kept, and is not called "not sent".
        state is ControlState.Authorizing && event is ControlEvent.TokenMissing ->
            if (state.sent == 0) {
                Step(ControlState.Refused(ControlRefusal.NotSignedIn(null)))
            } else {
                Step(ControlState.Unknown(state.sent, ControlDoubt.NotAskedAgain(noToken)))
            }
        state is ControlState.Authorizing && event is ControlEvent.TokenDenied ->
            if (state.sent == 0) {
                Step(ControlState.Refused(ControlRefusal.NotAuthenticated(event.reason)))
            } else {
                Step(ControlState.Unknown(state.sent, ControlDoubt.NotAskedAgain(event.reason)))
            }

        state is ControlState.Sending && event is ControlEvent.ConnectionLost ->
            if (state.attempt < lastAttempt(state.attempt)) {
                val delay = retryDelays[(state.attempt - 1) % maxAttempts]
                Step(ControlState.WaitingToRetry(state.attempt), listOf(ControlEffect.Retry(delay)))
            } else {
                Step(ControlState.Unknown(state.attempt), listOf(ControlEffect.ReleaseToken))
            }
        state is ControlState.WaitingToRetry && event is ControlEvent.RetryDue ->
            Step(ControlState.Sending(state.attempt + 1), listOf(ControlEffect.Send(state.attempt + 1)))
        // Attempt `attempt` may have arrived: stopping the retries does not undo it.
        state is ControlState.WaitingToRetry && event is ControlEvent.Cancel ->
            Step(ControlState.Unknown(state.attempt), listOf(ControlEffect.ReleaseToken))

        state is ControlState.Sending && event is ControlEvent.Answered -> answered(event.answer, state.attempt)

        state is ControlState.Identifying && event is ControlEvent.Identified -> when {
            event.addressAllowed == false -> Step(ControlState.Refused(ControlRefusal.Address(state.message)), done)
            event.canWrite == false -> Step(ControlState.Refused(ControlRefusal.ReadOnly(state.message)), done)
            else -> Step(ControlState.Refused(ControlRefusal.Rejected(403, state.message)), done)
        }

        else -> Step(state)
    }

    private fun answered(answer: ControlAnswer, attempt: Int): Step = when (answer.status) {
        // Every yes of the collector's is a JSON object. A yes without one came from something else,
        // and says nothing about what the collector recorded; the request stays kept.
        in 200..299 -> if (answer.body !is JsonObject) {
            Step(ControlState.Unknown(attempt, ControlDoubt.NotTheCollector(answer.status)), listOf(ControlEffect.ReleaseToken))
        } else {
            Step(
                ControlState.Accepted(
                    ControlOutcome(
                        actionID = answer.body["action_id"].string,
                        // A change that overlaps holds is filed, not admitted; `reason` says what it waits for.
                        result = answer.body["result"].string
                            ?: if (answer.body["pending"] == JsonPrimitive(true)) answer.body["reason"].string else null,
                        replayed = answer.body["replayed"] == JsonPrimitive(true) || answer.body["created"] == JsonPrimitive(false),
                        // What the write left: the request, the hold, or the controller role as it now stands.
                        record = answer.body["request"] ?: answer.body["claim"] ?: answer.body["role"],
                    ),
                ),
                done,
            )
        }
        401 -> Step(ControlState.Refused(ControlRefusal.NotSignedIn(answer.message)), done)
        403 -> Step(ControlState.Identifying(answer.message), listOf(ControlEffect.Identify))
        409 -> {
            val actionID = answer.body["action_id"].string
            when {
                answer.body["uncertain"] == JsonPrimitive(true) ->
                    Step(ControlState.Refused(ControlRefusal.Uncertain(answer.message, actionID)), done)
                actionID != null -> Step(ControlState.Refused(ControlRefusal.Conflict(answer.message, actionID)), done)
                // Admission said no: nothing was recorded on this attempt or an earlier one.
                answer.body["granted"] == JsonPrimitive(false) ->
                    Step(ControlState.Refused(ControlRefusal.Conflict(answer.message, null)), done)
                // No journal entry names this request, so a refused retry cannot be told from the
                // answer to a first attempt that did arrive.
                attempt > 1 -> Step(ControlState.Refused(ControlRefusal.SettledBefore(answer.message)), done)
                else -> Step(ControlState.Refused(ControlRefusal.Conflict(answer.message, null)), done)
            }
        }
        // The collector could not say what it recorded; the request stays kept.
        in 500..599 -> Step(ControlState.Unknown(attempt, ControlDoubt.Said(answer.message)), listOf(ControlEffect.ReleaseToken))
        else -> Step(ControlState.Refused(ControlRefusal.Rejected(answer.status, answer.message)), done)
    }
}
