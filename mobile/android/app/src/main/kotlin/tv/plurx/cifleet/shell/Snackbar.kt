package tv.plurx.cifleet.shell

import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Snackbar
import androidx.compose.material3.SnackbarHost
import androidx.compose.material3.SnackbarHostState
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import tv.plurx.cifleet.theme.Palette
import tv.plurx.cifleet.theme.Type

/** The renderings' snackbar: the light surface, its words dark, its action in blue. */
@Composable
fun FleetSnackbarHost(state: SnackbarHostState) {
    SnackbarHost(state) { data ->
        Snackbar(
            modifier = Modifier.padding(start = 16.dp, end = 16.dp, bottom = 12.dp),
            action = data.visuals.actionLabel?.let { label ->
                {
                    TextButton(onClick = { data.performAction() }) {
                        Text(label, style = Type.button.copy(fontWeight = FontWeight.Bold), color = Palette.inverseAction)
                    }
                }
            },
            shape = RoundedCornerShape(4.dp),
            containerColor = Palette.inverse,
            contentColor = Palette.canvas,
        ) { Text(data.visuals.message, style = Type.button.copy(fontWeight = FontWeight.Normal), color = Palette.canvas) }
    }
}
