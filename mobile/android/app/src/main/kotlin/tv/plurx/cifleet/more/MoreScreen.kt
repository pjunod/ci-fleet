package tv.plurx.cifleet.more

import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.WindowInsetsSides
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.only
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.statusBars
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.OutlinedTextFieldDefaults
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardCapitalization
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.launch
import tv.plurx.cifleet.LocalApp
import tv.plurx.cifleet.control.Account
import tv.plurx.cifleet.core.control.Operator
import tv.plurx.cifleet.core.net.CollectorEndpoint
import tv.plurx.cifleet.core.nav.MoreList
import tv.plurx.cifleet.core.nav.Route
import tv.plurx.cifleet.shell.FleetBar
import tv.plurx.cifleet.shell.LocalNetworkNotice
import tv.plurx.cifleet.shell.LocalTick
import tv.plurx.cifleet.shell.StaleNotice
import tv.plurx.cifleet.shell.collect
import tv.plurx.cifleet.theme.ButtonKind
import tv.plurx.cifleet.theme.FactRow
import tv.plurx.cifleet.theme.FleetButton
import tv.plurx.cifleet.theme.Glyph
import tv.plurx.cifleet.theme.Hairline
import tv.plurx.cifleet.theme.NavigationRow
import tv.plurx.cifleet.theme.Notice
import tv.plurx.cifleet.theme.Palette
import tv.plurx.cifleet.theme.PlainRow
import tv.plurx.cifleet.theme.SectionHeading
import tv.plurx.cifleet.theme.Tone
import tv.plurx.cifleet.theme.Type
import tv.plurx.cifleet.theme.mono

/** What each list holds, in the collector's own terms. */
private fun summary(list: MoreList): String = when (list) {
    MoreList.capacity -> "Pools, physical hosts behind them, and overflow"
    MoreList.prs -> "Open pull requests and their checks"
    MoreList.releases -> "The apps' test builds: what waits, who has it, build now"
    MoreList.operations -> "Open incidents and what Operations can see"
    MoreList.lane -> "The merge lane: mode, batches, last 24 hours"
    MoreList.scheduler -> "Firecracker workers and leased-VM attempts"
    MoreList.failures -> "Failed jobs by cause, last 7 days"
    MoreList.catalog -> "Jobs and images the fleet is declared to run"
}

/**
 * More: the read lists that are not a destination of their own, the collector's address, and who
 * is signed in to it. It is where the collector is set, so it is not framed by `ScreenFrame`, which
 * has nothing to show until one is.
 */
@Composable
fun MoreScreen() {
    val app = LocalApp.current
    val scope = rememberCoroutineScope()
    val focus = LocalFocusManager.current
    // The text being edited; it starts again from the kept address whenever that changes.
    var draft by remember(app.address) { mutableStateOf(app.address) }
    var refusal by remember { mutableStateOf<String?>(null) }

    fun save() {
        scope.launch {
            val refused = app.setAddress(draft)
            if (refused == null) {
                refusal = null
                focus.clearFocus()
            } else {
                refusal = if (refused == CollectorEndpoint.Invalid.needsHTTPS) {
                    "Plain HTTP is for an address on your own network (10.x, 172.16–31.x, 192.168.x or a tailnet 100.64–127.x). Anything else is HTTPS."
                } else {
                    "That is not a collector address. Give its origin, like https://host:8443."
                }
            }
        }
    }

    Scaffold(
        topBar = { FleetBar("More") },
        containerColor = Palette.canvas,
        contentColor = Palette.text,
        contentWindowInsets = WindowInsets.statusBars.only(WindowInsetsSides.Top),
    ) { padding ->
        Column(Modifier.padding(padding).fillMaxSize().verticalScroll(rememberScrollState())) {
            CollectorNotice()
            SectionHeading("Fleet", top = 8.dp)
            for (list in MoreList.entries) {
                NavigationRow({ app.navigator.push(Route.List(list)) }, Modifier.testTag("more.${list.raw}")) {
                    Text(list.title, style = Type.rowTitle)
                    Text(summary(list), style = Type.detail)
                }
            }
            SectionHeading("Push")
            NavigationRow({ app.navigator.push(Route.Notifications) }, Modifier.testTag("more.notifications")) {
                Text("Notifications", style = Type.rowTitle)
                Text("This device, whether push is delivering, and what is sent", style = Type.detail)
            }
            NavigationRow({ app.navigator.push(Route.Devices) }, Modifier.testTag("more.devices")) {
                Text("Devices", style = Type.rowTitle)
                Text("Every device registered for push, and the way to remove one", style = Type.detail)
            }
            SectionHeading("Collector")
            Column(Modifier.padding(horizontal = 16.dp, vertical = 12.dp)) {
                OutlinedTextField(
                    value = draft,
                    onValueChange = { draft = it },
                    modifier = Modifier.fillMaxWidth().height(56.dp).testTag("more.address"),
                    textStyle = Type.rowTitle.mono.copy(fontWeight = FontWeight.Normal),
                    placeholder = { Text("https://collector.example.ts.net:8443", style = Type.rowTitle.mono.copy(fontWeight = FontWeight.Normal), color = Palette.tertiary) },
                    singleLine = true,
                    keyboardOptions = KeyboardOptions(
                        capitalization = KeyboardCapitalization.None, autoCorrectEnabled = false,
                        keyboardType = KeyboardType.Uri, imeAction = ImeAction.Done,
                    ),
                    keyboardActions = KeyboardActions(onDone = { save() }),
                    shape = RoundedCornerShape(4.dp),
                    colors = fieldColors(),
                )
                Text(
                    refusal ?: if (app.session?.endpoint?.carriesToken == false) {
                        // Said before anyone tries to sign in: the collector takes no token this way.
                        "Reads only at this address: the collector takes a token over HTTPS or on its LAN, not over plain HTTP on a tailnet."
                    } else {
                        "HTTPS, or HTTP to a LAN or tailnet address. Reads need no sign-in."
                    },
                    Modifier.padding(top = 8.dp), style = Type.detail,
                    color = if (refusal == null) Palette.secondary else Palette.orangeText,
                )
            }
            Hairline()
            FleetButton(
                "Use this collector", { save() }, Modifier.padding(horizontal = 8.dp).testTag("more.address.save"),
                ButtonKind.text, enabled = draft != app.address,
            )
            Hairline()
            app.session?.account?.let { OperatorSection(it) }
        }
    }
}

/** The collector's state for a screen that reads nothing else: said when it is not current, silent when it is. */
@Composable
private fun CollectorNotice() {
    val attention = LocalApp.current.session?.fleet?.attention?.collect() ?: return
    val tick = LocalTick.current
    StaleNotice.of(attention.freshness, attention.value != null, attention.sinceAnswer(tick))?.let {
        Notice(it.glyph, it.title, it.detail, modifier = Modifier.testTag("screen.notice"))
    }
    LocalNetworkNotice(attention.freshness)
}

@Composable
private fun fieldColors() = OutlinedTextFieldDefaults.colors(
    focusedBorderColor = Palette.blue, unfocusedBorderColor = Palette.outline, errorBorderColor = Palette.orange,
    disabledBorderColor = Palette.outline, cursorColor = Palette.blueText, focusedTextColor = Palette.text,
    unfocusedTextColor = Palette.text, disabledTextColor = Palette.secondary, errorCursorColor = Palette.orangeText,
)

/**
 * Sign-in: the operator's own Forgejo token, checked with the collector and then sealed with a
 * Keystore key, which asks the person every time it is read.
 */
@Composable
private fun OperatorSection(account: Account) {
    val app = LocalApp.current
    val scope = rememberCoroutineScope()
    val focus = LocalFocusManager.current
    // Held only while it is typed and checked: never saved with the screen's state, logged or tagged.
    var token by remember { mutableStateOf("") }
    var message by remember { mutableStateOf<String?>(null) }
    var failed by remember { mutableStateOf(false) }
    var working by remember { mutableStateOf(false) }
    val who = account.who

    fun signIn() {
        if (working || token.isEmpty()) return
        working = true
        focus.clearFocus()
        scope.launch {
            val entered = token
            val problem = try {
                account.signIn(entered)
            } finally {
                token = ""
            }
            message = problem
            failed = problem != null
            working = false
        }
    }

    SectionHeading("Operator", trailing = if (who == null) "not signed in" else "signed in")
    if (who != null) {
        val standing = who.canWrite && who.addressAllowed != false
        PlainRow(
            if (standing) Glyph.dot else Glyph.triangle, if (standing) Tone.blue else Tone.orange,
            Modifier.semantics(mergeDescendants = true) {}.testTag("more.operator"),
        ) {
            Text(who.login, style = Type.rowTitle)
            Text(standing(who), style = Type.detail)
        }
        FactRow("Coordination session") { Text(account.device.session, style = Type.body.mono) }
        FleetButton(
            if (working) "Signing out" else "Sign out",
            {
                working = true
                scope.launch {
                    // The device's registration goes first, with its own token; then what it showed and followed.
                    val out = account.signOut(app.push.registrar(account))
                    app.push.signedOut()
                    failed = !out.deviceRemoved
                    message = out.words
                    working = false
                }
            },
            Modifier.padding(horizontal = 8.dp).testTag("more.signout"), ButtonKind.text, enabled = !working,
        )
        Hairline()
    } else {
        Column(Modifier.padding(horizontal = 16.dp, vertical = 12.dp)) {
            OutlinedTextField(
                value = token,
                onValueChange = { token = it },
                modifier = Modifier.fillMaxWidth().height(56.dp).testTag("more.token"),
                enabled = !working,
                textStyle = Type.rowTitle.mono.copy(fontWeight = FontWeight.Normal),
                placeholder = { Text("Forgejo token", style = Type.rowTitle.copy(fontWeight = FontWeight.Normal), color = Palette.tertiary) },
                singleLine = true,
                visualTransformation = PasswordVisualTransformation(),
                keyboardOptions = KeyboardOptions(
                    capitalization = KeyboardCapitalization.None, autoCorrectEnabled = false,
                    keyboardType = KeyboardType.Password, imeAction = ImeAction.Go,
                ),
                keyboardActions = KeyboardActions(onGo = { signIn() }),
                shape = RoundedCornerShape(4.dp),
                colors = fieldColors(),
            )
            Text(
                message ?: ("Controls are signed with your own token: one per device, made in Forgejo. " +
                    "The token is sealed with a key in this device's Keystore and asked for with your fingerprint, " +
                    "face or screen lock before every control."),
                Modifier.padding(top = 8.dp), style = Type.detail,
                color = if (failed) Palette.orangeText else Palette.secondary,
            )
        }
        Hairline()
        FleetButton(
            if (working) "Checking the token" else "Sign in", { signIn() },
            Modifier.padding(horizontal = 8.dp).testTag("more.signin"), ButtonKind.text, enabled = !working && token.isNotEmpty(),
        )
        Hairline()
    }
}

private fun standing(who: Operator): String {
    val parts = mutableListOf(if (who.canWrite) "May operate the ${who.org ?: "fleet"} fleet" else "Read-only: controls will be refused")
    who.address?.let { parts.add(if (who.addressAllowed == false) "controls are not accepted from $it" else "seen at $it") }
    return parts.joinToString(" · ")
}
