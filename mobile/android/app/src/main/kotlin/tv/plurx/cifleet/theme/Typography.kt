package tv.plurx.cifleet.theme

import androidx.compose.material3.LocalTextStyle
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.withStyle
import androidx.compose.ui.unit.em
import androidx.compose.ui.unit.sp
import tv.plurx.cifleet.core.text.InlineCode

/**
 * The renderings' type sizes in the system faces (Roboto and the system monospace), in sp so they
 * follow the person's font size.
 */
object Type {
    private fun style(size: Int, weight: FontWeight = FontWeight.Normal, line: Float = 1.35f) =
        TextStyle(fontSize = size.sp, fontWeight = weight, lineHeight = (size * line).sp, color = Palette.text)

    /** The top app bar's title, and the line under it on a pushed screen. */
    val title = style(22).copy(lineHeight = 28.sp)
    val subtitle = style(12).copy(color = Palette.secondary)

    /** A sheet's question and an action's state. */
    val sheetTitle = style(24).copy(lineHeight = 32.sp)
    val headline = style(24).copy(lineHeight = 30.sp)
    val figure = style(28, FontWeight.Medium, 1.1f).copy(fontFamily = FontFamily.Monospace)
    val section = style(14, FontWeight.Medium).copy(color = Palette.blueText, letterSpacing = 0.01.em)
    val rowTitle = style(16, FontWeight.Medium)
    val runner = style(16, FontWeight.SemiBold)

    /** A fact row and a wide button. */
    val body = style(15)
    val button = style(14, FontWeight.Medium)
    val detail = style(14).copy(color = Palette.secondary)
    val paragraph = style(14, line = 1.5f).copy(color = Palette.secondary)
    val status = style(13, FontWeight.Medium)
    val caption = style(13).copy(color = Palette.secondary)
    val legend = style(12).copy(color = Palette.secondary)
    val chip = style(11, FontWeight.Medium).copy(fontFamily = FontFamily.Monospace, letterSpacing = 0.04.em)
    val tab = style(12, FontWeight.Medium)
}

val TextStyle.mono: TextStyle get() = copy(fontFamily = FontFamily.Monospace)

/** A sentence from the collector with its backticked identifiers in the monospaced face. */
fun codeString(text: String, codeWeight: FontWeight = FontWeight.Normal): AnnotatedString = buildAnnotatedString {
    for (segment in InlineCode(text).segments) {
        if (segment.isCode) {
            withStyle(SpanStyle(fontFamily = FontFamily.Monospace, fontWeight = codeWeight)) { append(segment.text) }
        } else {
            append(segment.text)
        }
    }
}

@Composable
fun CodeText(
    text: String,
    modifier: Modifier = Modifier,
    style: TextStyle = LocalTextStyle.current,
    color: Color = Color.Unspecified,
) {
    val plain = InlineCode(text).plain
    Text(codeString(text), modifier.semantics { contentDescription = plain }, style = style, color = color)
}
