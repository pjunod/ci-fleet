package tv.plurx.cifleet.control

import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import tv.plurx.cifleet.LocalApp
import tv.plurx.cifleet.theme.ButtonKind
import tv.plurx.cifleet.theme.FleetButton
import tv.plurx.cifleet.theme.FleetIcon

/**
 * A control's button on a screen: pressing it puts up the sheet `spec` describes. The button is
 * live whether or not anyone is signed in; the sheet says what is missing. Nothing is sent from the
 * button itself.
 */
@Composable
fun ControlOffer(
    title: String,
    modifier: Modifier = Modifier,
    icon: FleetIcon? = null,
    kind: ButtonKind = ButtonKind.tonal,
    height: Dp = 44.dp,
    spec: (Account) -> ConfirmSpec?,
) {
    val app = LocalApp.current
    FleetButton(
        title, {
            val account = app.session?.account
            if (account != null) spec(account)?.let { app.controls.ask(it, account) }
        },
        modifier, kind, icon, height,
    )
}
