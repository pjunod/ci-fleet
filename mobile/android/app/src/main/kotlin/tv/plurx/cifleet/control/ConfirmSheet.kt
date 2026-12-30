package tv.plurx.cifleet.control

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.selection.toggleable
import androidx.compose.material3.Checkbox
import androidx.compose.material3.CheckboxDefaults
import androidx.compose.ui.semantics.Role
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilterChip
import androidx.compose.material3.FilterChipDefaults
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.OutlinedTextFieldDefaults
import androidx.compose.material3.Text
import androidx.compose.material3.rememberModalBottomSheetState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardCapitalization
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import tv.plurx.cifleet.LocalApp
import tv.plurx.cifleet.core.control.ControlEvent
import tv.plurx.cifleet.core.control.ControlMachine
import tv.plurx.cifleet.core.control.ControlOutcome
import tv.plurx.cifleet.core.control.ControlRefusal
import tv.plurx.cifleet.core.control.ControlDoubt
import tv.plurx.cifleet.core.control.ControlState
import tv.plurx.cifleet.core.model.get
import tv.plurx.cifleet.core.model.string
import tv.plurx.cifleet.core.nav.Deeplink
import tv.plurx.cifleet.core.nav.Destination
import tv.plurx.cifleet.core.nav.Route
import tv.plurx.cifleet.core.text.Format
import tv.plurx.cifleet.theme.ButtonKind
import tv.plurx.cifleet.theme.CodeText
import tv.plurx.cifleet.theme.FactRow
import tv.plurx.cifleet.theme.FleetButton
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.GlyphMark
import tv.plurx.cifleet.theme.Hairline
import tv.plurx.cifleet.theme.Palette
import tv.plurx.cifleet.theme.PlainRow
import tv.plurx.cifleet.theme.Tone
import tv.plurx.cifleet.theme.Type
import tv.plurx.cifleet.theme.mono

private val inset = 24.dp

/**
 * The modal bottom sheet every control goes through (png/AndroidRequest.png): what it will do, to
 * what, as whom, and then, in the same place, what the collector answered. Nothing is sent before a
 * button here is pressed, and the token is read only then.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ConfirmSheetHost() {
    val app = LocalApp.current
    val controls = app.controls
    val spec = controls.sheet ?: return
    val account = app.session?.account ?: return
    val runner = controls.runner
    val state = runner?.state?.collectAsStateWithLifecycle()?.value ?: ControlState.Confirming
    val inProgress = state is ControlState.Authorizing || state is ControlState.Sending ||
        state is ControlState.WaitingToRetry || state is ControlState.Identifying
    val progress by androidx.compose.runtime.rememberUpdatedState(inProgress)
    // While a control is on the wire the sheet stays: where it was sent from is where its answer lands.
    val sheet = rememberModalBottomSheetState(skipPartiallyExpanded = true, confirmValueChange = { !progress })

    LaunchedEffect(state) {
        if (state is ControlState.Accepted || state is ControlState.Refused) spec.answered?.invoke()
        account.refreshUnanswered()
        // A journaled control has a screen of its own: the sheet gives way to it.
        val action = (state as? ControlState.Accepted)?.outcome?.actionID
        if (action != null) {
            controls.close()
            app.navigator.push(Route.Action(action))
        }
    }

    ModalBottomSheet(
        onDismissRequest = { controls.close() },
        sheetState = sheet,
        shape = RoundedCornerShape(topStart = 28.dp, topEnd = 28.dp),
        containerColor = Palette.bar,
        contentColor = Palette.text,
        scrimColor = Palette.scrim,
        dragHandle = {
            Box(Modifier.padding(top = 16.dp, bottom = 14.dp).size(32.dp, 4.dp).background(Palette.tertiary, RoundedCornerShape(2.dp)))
        },
    ) {
        Column(Modifier.fillMaxWidth().verticalScroll(rememberScrollState()).imePadding().navigationBarsPadding().padding(bottom = 20.dp)) {
            // The question while it is one; once sent, what was sent.
            val asked = if (state is ControlState.Confirming || state is ControlState.Cancelled) spec.title else runner?.request?.title ?: spec.title
            Text(asked, Modifier.padding(start = inset, end = inset, bottom = 4.dp).semantics { heading() }.testTag("confirm.title"), style = Type.sheetTitle)
            when (state) {
                ControlState.Confirming, ControlState.Cancelled -> key(spec) { Form(spec, account, busy = null) }
                is ControlState.Authorizing -> key(spec) { Form(spec, account, "Waiting for you to confirm it is you.") }
                is ControlState.Sending -> key(spec) {
                    Form(
                        spec, account,
                        if (state.attempt == 1) "Sending." else "Sending again with the same request ID (attempt ${state.attempt} of ${ControlMachine.lastAttempt(state.attempt)}).",
                    )
                }
                is ControlState.WaitingToRetry -> key(spec) {
                    Form(
                        spec, account,
                        "No answer. Attempt ${state.attempt + 1} of ${ControlMachine.lastAttempt(state.attempt)} goes with the same request ID, " +
                            "so it cannot be carried out twice.",
                    )
                }
                is ControlState.Identifying -> key(spec) { Form(spec, account, "The collector refused. Asking it why.") }
                is ControlState.Accepted -> Accepted(state.outcome, spec)
                is ControlState.Refused -> Refused(state.refusal, account)
                is ControlState.Unknown -> Unknown(state.attempts, state.doubt)
            }
        }
    }
}

// Before it is sent

@Composable
private fun ColumnScope.Form(spec: ConfirmSpec, account: Account, busy: String?) {
    val app = LocalApp.current
    val controls = app.controls
    var reason by remember { mutableStateOf("") }
    var missing by remember { mutableStateOf<String?>(null) }
    var values by remember { mutableStateOf(spec.fields.associate { it.id to it.initial }) }
    /** What is wrong with a field, said above the fields. */
    var invalid by remember { mutableStateOf<String?>(null) }
    val focus = remember { FocusRequester() }
    val focusManager = LocalFocusManager.current

    val live = spec.live?.invoke(values)
    val explanation = live?.explanation ?: spec.explanation
    if (explanation.isNotEmpty()) {
        CodeText(explanation, Modifier.padding(start = inset, end = inset, top = 6.dp, bottom = 14.dp), style = Type.paragraph)
    }
    for (field in spec.fields) {
        val kind = field.kind as? ConfirmSpec.Field.Kind.Check ?: continue
        CheckRow(field, kind, values[field.id] == "1", busy == null) { on ->
            values = values + (field.id to if (on) "1" else "")
            invalid = null
        }
    }
    Hairline()
    for (fact in live?.facts ?: spec.facts) {
        FactRow(fact.name, fact.value, inset, if (fact.tone == Tone.neutral) Palette.text else fact.tone.text, fact.glyph, fact.tone)
    }
    for (note in spec.notes) {
        PlainRow(note.glyph, note.tone, Modifier.semantics(mergeDescendants = true) {}, inset = inset) {
            CodeText(note.title, style = Type.rowTitle)
            Text(note.detail, style = Type.detail)
        }
    }
    if (account.who == null) {
        Row(Modifier.padding(horizontal = inset, vertical = 14.dp), horizontalArrangement = Arrangement.spacedBy(10.dp)) {
            GlyphMark(Glyph.triangle, Tone.orange, 12.dp, Modifier.padding(top = 3.dp))
            Text("Controls are signed with your own Forgejo token. This device keeps none for this collector.", style = Type.detail)
        }
        FleetButton(
            "Sign in", {
                controls.close()
                app.navigator.open(Deeplink(Destination.more))
            },
            Modifier.fillMaxWidth().padding(horizontal = inset), ButtonKind.primary, height = 48.dp,
        )
        return
    }
    Fields(spec, values, invalid, busy == null) { id, value ->
        values = values + (id to value)
        invalid = null
    }
    live?.blocked?.let {
        Text(it, Modifier.padding(start = inset, end = inset, top = 12.dp).testTag("confirm.blocked"), style = Type.detail, color = Palette.orangeText)
    }
    val reasonLabel = if (live?.reasonRequired == true) "Reason (required, recorded in the journal)" else spec.reasonLabel
    if (spec.asksReason) Column(Modifier.padding(start = inset, end = inset, top = 14.dp, bottom = 6.dp)) {
        Text(missing ?: reasonLabel, Modifier.padding(bottom = 4.dp), style = Type.legend, color = if (missing == null) Palette.blueText else Palette.orangeText)
        OutlinedTextField(
            value = reason,
            onValueChange = {
                reason = it
                missing = null
            },
            modifier = Modifier.fillMaxWidth().height(56.dp).focusRequester(focus).testTag("confirm.reason"),
            enabled = busy == null,
            textStyle = Type.rowTitle.copy(fontWeight = androidx.compose.ui.text.font.FontWeight.Normal),
            placeholder = { Text("Reason", style = Type.rowTitle.copy(fontWeight = androidx.compose.ui.text.font.FontWeight.Normal), color = Palette.tertiary) },
            isError = missing != null,
            singleLine = true,
            keyboardOptions = KeyboardOptions(imeAction = ImeAction.Done),
            keyboardActions = KeyboardActions(onDone = { focusManager.clearFocus() }),
            shape = RoundedCornerShape(4.dp),
            colors = fieldColors(),
        )
    }
    if (busy != null) {
        Row(
            Modifier.padding(horizontal = inset, vertical = 14.dp).semantics(mergeDescendants = true) {}.testTag("confirm.progress"),
            verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(10.dp),
        ) {
            CircularProgressIndicator(Modifier.size(18.dp), color = Palette.violet, strokeWidth = 2.dp)
            Text(busy, style = Type.detail, color = Palette.violetText)
        }
    } else {
        @Composable
        fun choice(choice: ConfirmSpec.Choice, kind: ButtonKind, modifier: Modifier) {
            val first = choice === spec.choices.firstOrNull()
            FleetButton(
                if (first) live?.confirm ?: choice.title else choice.title, {
                    if ((choice.needsReason || live?.reasonRequired == true) && reason.isBlank()) {
                        missing = "A reason is required for this; it is recorded with it."
                        focus.requestFocus()
                    } else {
                        missing = null
                        focusManager.clearFocus()
                        val stopped = controls.run(choice, reason, values, account)
                        if (spec.fields.isEmpty()) missing = stopped else invalid = stopped
                    }
                },
                modifier.testTag("confirm.choice.${choice.title}"), kind, choice.icon, 48.dp,
                enabled = live?.blocked == null,
            )
        }
        Column(Modifier.padding(start = inset, end = inset, top = 10.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            spec.keep?.let { FleetButton(it, { controls.close() }, Modifier.fillMaxWidth(), ButtonKind.primary, height = 48.dp) }
            spec.choices.firstOrNull()?.let { choice(it, if (spec.keep == null) it.kind else ButtonKind.caution, Modifier.fillMaxWidth()) }
            val rest = spec.choices.drop(1)
            if (rest.isNotEmpty()) {
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) { rest.forEach { choice(it, it.kind, Modifier.weight(1f)) } }
            }
            spec.dismiss?.let { FleetButton(it, { controls.close() }, Modifier.fillMaxWidth(), ButtonKind.tonal, height = 48.dp) }
        }
    }
    if (spec.footnote.isNotEmpty()) {
        Text(spec.footnote, Modifier.fillMaxWidth().padding(start = inset, end = inset, top = 10.dp), style = Type.legend, textAlign = TextAlign.Center)
    }
}

/** The reason field's colours, which every field in the sheet shares. */
@Composable
private fun fieldColors() = OutlinedTextFieldDefaults.colors(
    focusedBorderColor = Palette.blue, unfocusedBorderColor = Palette.outline, errorBorderColor = Palette.orange,
    disabledBorderColor = Palette.outline, cursorColor = Palette.blueText, focusedTextColor = Palette.text,
    unfocusedTextColor = Palette.text, disabledTextColor = Palette.secondary, errorCursorColor = Palette.orangeText,
)

/** What the control needs besides a reason, each under its label. */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun Fields(spec: ConfirmSpec, values: Map<String, String>, invalid: String?, enabled: Boolean, set: (String, String) -> Unit) {
    val focusManager = LocalFocusManager.current
    if (invalid != null) {
        Text(invalid, Modifier.padding(start = inset, end = inset, top = 12.dp).testTag("confirm.invalid"), style = Type.legend, color = Palette.orangeText)
    }
    for (field in spec.fields) {
        // Tick boxes are drawn with the facts, above: they say what would be done.
        if (field.kind is ConfirmSpec.Field.Kind.Check) continue
        Column(Modifier.padding(start = inset, end = inset, top = 12.dp)) {
            Text(field.label, Modifier.padding(bottom = 4.dp), style = Type.legend, color = Palette.blueText)
            when (val kind = field.kind) {
                is ConfirmSpec.Field.Kind.Check -> Unit
                is ConfirmSpec.Field.Kind.Text -> {
                    val style = Type.rowTitle.copy(fontWeight = FontWeight.Normal).let { if (kind.mono) it.mono else it }
                    OutlinedTextField(
                        value = values[field.id] ?: "",
                        onValueChange = { set(field.id, it) },
                        modifier = Modifier.fillMaxWidth().height(56.dp).testTag("confirm.field.${field.id}"),
                        enabled = enabled,
                        textStyle = style,
                        placeholder = { Text(kind.placeholder, style = style, color = Palette.tertiary) },
                        singleLine = true,
                        keyboardOptions = KeyboardOptions(
                            capitalization = KeyboardCapitalization.None, autoCorrectEnabled = false,
                            keyboardType = if (kind.numeric) KeyboardType.Decimal else KeyboardType.Ascii, imeAction = ImeAction.Done,
                        ),
                        keyboardActions = KeyboardActions(onDone = { focusManager.clearFocus() }),
                        shape = RoundedCornerShape(4.dp),
                        colors = fieldColors(),
                    )
                }
                is ConfirmSpec.Field.Kind.Options -> Row(
                    Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()).testTag("confirm.field.${field.id}"),
                    horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically,
                ) {
                    for ((value, title) in kind.options) {
                        val selected = (values[field.id] ?: "") == value
                        FilterChip(
                            selected = selected,
                            onClick = { set(field.id, value) },
                            enabled = enabled,
                            label = { Text(title, style = Type.button, color = if (selected) Palette.text else Palette.secondary) },
                            modifier = Modifier.height(32.dp).testTag("confirm.field.${field.id}.${value.ifEmpty { "none" }}"),
                            shape = RoundedCornerShape(8.dp),
                            colors = FilterChipDefaults.filterChipColors(containerColor = Palette.canvas, selectedContainerColor = Palette.selected),
                            border = if (selected) null else BorderStroke(1.dp, Palette.outline),
                        )
                    }
                }
            }
        }
    }
}

/** A platform to build or leave out: the whole row ticks it. */
@Composable
private fun CheckRow(field: ConfirmSpec.Field, kind: ConfirmSpec.Field.Kind.Check, on: Boolean, enabled: Boolean, set: (Boolean) -> Unit) {
    Row(
        Modifier.fillMaxWidth().toggleable(on, enabled = enabled, role = Role.Checkbox, onValueChange = set)
            .padding(horizontal = inset, vertical = 6.dp).testTag("confirm.field.${field.id}"),
        horizontalArrangement = Arrangement.spacedBy(16.dp), verticalAlignment = Alignment.CenterVertically,
    ) {
        Checkbox(
            on, onCheckedChange = null, enabled = enabled,
            colors = CheckboxDefaults.colors(checkedColor = Palette.blue, checkmarkColor = Palette.canvas, uncheckedColor = Palette.outline),
        )
        Column {
            Text(field.label, style = Type.body)
            Text(kind.detail, style = Type.caption)
        }
    }
}

// What the collector answered

/** The collector's answer, as a mark, a word and a sentence. */
@Composable
private fun Answer(glyph: Glyph, tone: Tone, title: String, detail: String) {
    Row(
        Modifier.fillMaxWidth().padding(start = inset, end = inset, top = 8.dp, bottom = 16.dp).semantics(mergeDescendants = true) {}
            .testTag("confirm.answer"),
        horizontalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        GlyphMark(glyph, tone, 26.dp, Modifier.padding(top = 2.dp))
        Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
            Text(title, style = Type.headline, color = tone.text)
            Text(detail, style = Type.paragraph)
        }
    }
}

@Composable
private fun SheetButton(title: String, kind: ButtonKind, tag: String? = null, onClick: () -> Unit) {
    FleetButton(title, onClick, Modifier.fillMaxWidth().padding(horizontal = inset).then(if (tag != null) Modifier.testTag(tag) else Modifier), kind, height = 48.dp)
}

@Composable
private fun Accepted(outcome: ControlOutcome, spec: ConfirmSpec) {
    val controls = LocalApp.current.controls
    val again = if (outcome.replayed) "The collector had this request already and did not carry it out again." else ""
    val told = spec.told?.invoke(outcome)
    if (told != null) {
        Answer(told.glyph, told.tone, told.title, listOf(again, told.detail).filter(String::isNotEmpty).joinToString(" "))
    } else {
        val state = outcome.record["state"].string
        Answer(
            Glyph.check, Tone.blue, state?.replaceFirstChar(Char::uppercase) ?: "Recorded",
            listOf(again, outcome.result ?: "", decided(outcome.record), overrode(outcome.record))
                .filter(String::isNotEmpty).joinToString(" "),
        )
    }
    SheetButton("Done", ButtonKind.primary) { controls.close() }
}

/** "Decided by operator as a person, harness human." from the record the collector returned. */
private fun decided(record: JsonElement?): String {
    val by = record["decided_by"]
    val login = by["login"].string
    if (login == null) return record["ended_by"].string?.let { "Ended by $it." } ?: ""
    val role = if (by["as"].string == "controller") " as the controller" else ""
    return "Decided by $login$role, harness ${by["harness"].string ?: "unknown"}. The ledger holds the record and the reason."
}

/** "It overrode claim c-81d2; what runs under it keeps running." */
private fun overrode(record: JsonElement?): String {
    val ids = (record["outcome"]["overrode"] as? JsonArray)?.takeIf { it.isNotEmpty() } ?: return ""
    return "It overrode ${ids.mapNotNull { it.string }.joinToString(", ") { Format.shortClaim(it) }}; " +
        "what runs under ${if (ids.size == 1) "it" else "them"} keeps running."
}

@Composable
private fun Refused(refusal: ControlRefusal, account: Account) {
    val app = LocalApp.current
    val controls = app.controls
    when (refusal) {
        is ControlRefusal.NotSignedIn -> {
            Answer(
                Glyph.triangle, Tone.orange, "Not signed in",
                (refusal.message?.let { "The collector says: $it. " } ?: "This device keeps no token for this collector. ") +
                    "Nothing was sent that could be carried out.",
            )
            SheetButton("Sign in", ButtonKind.primary) {
                controls.close()
                app.navigator.open(Deeplink(Destination.more))
            }
        }
        is ControlRefusal.NotAuthenticated ->
            Answer(Glyph.triangle, Tone.orange, "Not sent", "${refusal.message} The token was not read, so nothing was sent.")
        is ControlRefusal.ReadOnly ->
            Answer(Glyph.triangle, Tone.orange, "This account is read-only", "The collector says: ${refusal.message}. Nothing was done.")
        is ControlRefusal.Address -> Answer(
            Glyph.triangle, Tone.orange, "Refused from this address",
            "The collector says: ${refusal.message}. It takes controls only from its control networks" +
                (account.who?.address?.let { "; it sees this device at $it" } ?: "") + ". Nothing was done.",
        )
        is ControlRefusal.Conflict -> {
            Answer(
                Glyph.diamond, Tone.orange, "Refused",
                "The collector says: ${refusal.message}. Nothing was done" +
                    (refusal.actionID?.let { "; the refusal is journaled as ${Format.shortAction(it)}." } ?: "."),
            )
            refusal.actionID?.let { action ->
                SheetButton("Open its journal entry", ButtonKind.tonal) {
                    controls.close()
                    app.navigator.push(Route.Journal(action))
                }
            }
        }
        is ControlRefusal.Uncertain -> {
            Answer(
                Glyph.dashedRing, Tone.violet, "Outcome uncertain",
                "The collector says: ${refusal.message}. It recorded the request" +
                    (refusal.actionID?.let { " as ${Format.shortAction(it)}" } ?: "") +
                    " and cannot say whether it took effect. Do not send it again; read what is known first.",
            )
            refusal.actionID?.let { action ->
                SheetButton("Open the action", ButtonKind.tonal) {
                    controls.close()
                    app.navigator.push(Route.Action(action))
                }
            }
        }
        is ControlRefusal.SettledBefore -> Answer(
            Glyph.dashedRing, Tone.violet, "Already settled",
            "An earlier attempt got no answer, and now the collector says: ${refusal.message}. That attempt may be " +
                "what settled it. The record on the screen behind says how it stands.",
        )
        is ControlRefusal.Rejected ->
            Answer(Glyph.triangle, Tone.orange, "Refused (${refusal.status})", "The collector says: ${refusal.message}. Nothing was done.")
    }
    SheetButton("Close", ButtonKind.text) { controls.close() }
}

@Composable
private fun Unknown(attempts: Int, doubt: ControlDoubt) {
    val controls = LocalApp.current.controls
    val count = "$attempts ${if (attempts == 1) "attempt" else "attempts"}"
    // What is not known, and why: the same sentences as the iOS sheet.
    val why = when (doubt) {
        ControlDoubt.NoAnswer -> "$count got no answer."
        is ControlDoubt.Said -> "The collector says: ${doubt.message}."
        is ControlDoubt.NotTheCollector ->
            "Something answered ${doubt.status} without the collector's JSON, so it may not have been the collector: " +
                "a sign-in page of this network, or another machine at its address."
        is ControlDoubt.NotAskedAgain -> "${doubt.reason} Nothing was sent this time. The $count sent before got no answer."
    }
    Answer(
        Glyph.dashedRing, Tone.violet, if (doubt is ControlDoubt.NotAskedAgain) "Not sent again, outcome unknown" else "Sent, outcome unknown",
        "$why The collector may have recorded it. Asking again sends the same request ID, so it is carried out at " +
            "most once; it is kept on this device until the collector answers.",
    )
    SheetButton("Ask again", ButtonKind.primary, "confirm.again") { controls.runner?.send(ControlEvent.Confirm) }
    SheetButton("Close and keep it", ButtonKind.text) { controls.close() }
}
