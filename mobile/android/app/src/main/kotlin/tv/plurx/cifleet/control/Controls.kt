package tv.plurx.cifleet.control

import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import kotlinx.coroutines.CoroutineScope
import tv.plurx.cifleet.core.control.ControlEvent
import tv.plurx.cifleet.core.control.ControlOutcome
import tv.plurx.cifleet.core.control.InputRefusal
import tv.plurx.cifleet.core.control.ControlRequest
import tv.plurx.cifleet.core.control.ControlRunner
import tv.plurx.cifleet.core.control.ControlState
import tv.plurx.cifleet.core.control.PendingControl
import tv.plurx.cifleet.theme.ButtonKind
import tv.plurx.cifleet.theme.FleetIcon
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.Tone

/** What a confirm sheet shows before a control is sent, and the requests its buttons make. */
class ConfirmSpec(
    /** "Drain runner 61?" */
    val title: String,
    /** One paragraph on what the control does; backticks set identifiers in the monospaced face. */
    val explanation: String,
    val facts: List<Fact> = emptyList(),
    val notes: List<Note> = emptyList(),
    /** What the control needs besides a reason: who receives the role, how much room. */
    val fields: List<Field> = emptyList(),
    val reasonLabel: String = "Reason (optional, recorded in the audit log)",
    /** What the person gets back, under the buttons. */
    val footnote: String,
    /**
     * The first is drawn first and full width. Where the control cannot be undone, `keep` is the
     * filled button and the control itself is drawn as a caution.
     */
    val choices: List<Choice>,
    /** "Keep the run": the safe way out, drawn as the primary button. */
    val keep: String? = null,
    /** A kept control whose outcome is unknown, opened again. */
    val resuming: PendingControl? = null,
    /** How this control's acceptance reads; null words it from the record the collector returned. */
    val told: ((ControlOutcome) -> Told?)? = null,
    /** False where the collector records no reason for this control. */
    val asksReason: Boolean = true,
    /** The parts that follow what is ticked, from the fields' values; they replace the fixed ones. */
    val live: ((Map<String, String>) -> Live)? = null,
    /** "Cancel": a button under the choices that closes the sheet. */
    val dismiss: String? = null,
    /** Called when the collector has answered, yes or no: the screen behind reads again. */
    val answered: (() -> Unit)? = null,
) {
    class Live(
        val explanation: String,
        val facts: List<Fact>,
        /** Why the choice cannot be pressed; null when it can. */
        val blocked: String?,
        /** The first choice's words. */
        val confirm: String,
        val reasonRequired: Boolean,
    )

    class Fact(val name: String, val value: String, val glyph: Glyph? = null, val tone: Tone = Tone.neutral)

    /** A consequence worth its own row: what an approval overrides, what is not yet drained. */
    class Note(val glyph: Glyph, val tone: Tone, val title: String, val detail: String)

    /** Something the person fills in besides the reason. */
    class Field(val id: String, val label: String, val kind: Kind, val initial: String = "") {
        sealed interface Kind {
            /** Typed. `numeric` puts up the number pad; `mono` sets identifiers in the monospaced face. */
            class Text(val placeholder: String, val mono: Boolean = false, val numeric: Boolean = false) : Kind

            /** A tick box with a line under its label; its value is "1" or "". */
            class Check(val detail: String) : Kind

            /** One of a few, drawn as a row of chips: (value, title). */
            class Options(val options: List<Pair<String, String>>) : Kind
        }
    }

    /** What the collector's yes means for this control, in words: "Cordoned", and what that changes. */
    class Told(val title: String, val detail: String, val glyph: Glyph = Glyph.check, val tone: Tone = Tone.blue)

    class Choice(
        val title: String,
        val icon: FleetIcon? = null,
        val kind: ButtonKind = ButtonKind.primary,
        val needsReason: Boolean = false,
        /**
         * For a sheet with fields: the request for the reason and what was filled in, or what is
         * wrong with it (thrown as an `InputRefusal`). Used instead of `make`. It comes before
         * `make` so that a trailing lambda is still the `make` of the controls without fields.
         */
        val fill: ((String, Map<String, String>) -> ControlRequest)? = null,
        /** The request for the reason typed; null when what it would quote is no longer there. */
        val make: (String) -> ControlRequest? = { null },
    )
}

/** The one control in progress and its sheet. Every control on every screen goes through `ask`. */
class Controls(private val scope: CoroutineScope) {
    var sheet by mutableStateOf<ConfirmSpec?>(null)
        private set
    var runner by mutableStateOf<ControlRunner?>(null)
        private set

    /** What the runner in progress was asked to do, for the sheet's wording. */
    var chosen by mutableStateOf<String?>(null)
        private set

    /** Puts a control's sheet up. A kept control opens as it was left: sent, with no answer. */
    fun ask(spec: ConfirmSpec, account: Account) {
        val kept = spec.resuming
        runner = kept?.let { ControlRunner(it.request, account.client, account.vault, account.pending, scope, resuming = it) }
        chosen = kept?.request?.title
        sheet = spec
    }

    /** The person chose: make the request and carry it through the machine. */
    /** Returns what stops it from being sent, as a sentence, or null when it went. */
    fun run(choice: ConfirmSpec.Choice, reason: String, values: Map<String, String> = emptyMap(), account: Account): String? {
        val typed = reason.trim()
        val fill = choice.fill
        val request = if (fill != null) {
            try {
                fill(typed, values.mapValues { it.value.trim() })
            } catch (refusal: InputRefusal) {
                return refusal.message
            }
        } else {
            choice.make(typed) ?: return "What this would act on is no longer there. Close and read the screen again."
        }
        val made = ControlRunner(request, account.client, account.vault, account.pending, scope)
        runner = made
        chosen = choice.title
        made.send(ControlEvent.Confirm)
        return null
    }

    fun close() {
        runner?.let { if (it.state.value is ControlState.Confirming) it.send(ControlEvent.Cancel) }
        sheet = null
        runner = null
        chosen = null
    }
}
