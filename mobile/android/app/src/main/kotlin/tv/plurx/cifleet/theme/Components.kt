package tv.plurx.cifleet.theme

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.RowScope
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.defaultMinSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.compositionLocalOf
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clipToBounds
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import tv.plurx.cifleet.core.model.Attention
import tv.plurx.cifleet.core.text.Span

/**
 * The collector's clock at a moment on screen: every age is taken against `now`, never the device's
 * time of day.
 */
class Clock(val millis: Long, val now: Long?) {
    /** `14 min` since an instant the collector sent; a dash when either is unknown. */
    fun since(instant: Long?, precise: Boolean = false): String =
        if (now == null || instant == null) "–" else Span.text(now - instant, precise)

    /** `1 h 12 min` until an instant the collector sent. */
    fun until(instant: Long?): String = if (now == null || instant == null) "–" else Span.text(instant - now)
}

// Sections are flat: a heading over a hairline, rows divided by hairlines. No cards.

/** How far a section's content stands from its pane's edge: 16 on a phone and in a list, 24 in a tablet's detail pane. */
val LocalInset = compositionLocalOf { 16.dp }

@Composable
fun Hairline(modifier: Modifier = Modifier) {
    Box(modifier.fillMaxWidth().height(1.dp).background(Palette.rule))
}

@Composable
fun SectionHeading(title: String, trailing: String? = null, top: Dp = 22.dp, inset: Dp = LocalInset.current) {
    Row(
        Modifier.fillMaxWidth().padding(start = inset, end = inset, top = top, bottom = 8.dp),
        horizontalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        Text(title, Modifier.alignByBaseline().weight(1f).semantics { heading() }, style = Type.section)
        if (trailing != null) Text(trailing, Modifier.alignByBaseline(), style = Type.caption, color = Palette.tertiary)
    }
    Hairline()
}

@Composable
fun Chevron(modifier: Modifier = Modifier) {
    FleetIconMark(FleetIcon.chevron, Palette.tertiary, 16.dp, modifier)
}

/** A row's frame: content over a hairline, at least a touch target tall. */
@Composable
fun RowFrame(
    modifier: Modifier = Modifier,
    minHeight: Dp = 60.dp,
    inset: Dp = LocalInset.current,
    align: Alignment.Vertical = Alignment.Top,
    content: @Composable RowScope.() -> Unit,
) {
    Column(modifier) {
        Row(
            Modifier.fillMaxWidth().heightIn(min = minHeight - 1.dp).padding(horizontal = inset, vertical = 10.dp),
            horizontalArrangement = Arrangement.spacedBy(12.dp),
            verticalAlignment = align,
            content = content,
        )
        Hairline()
    }
}

/** The 18-wide column a row's mark sits in, a little below the title's cap. */
@Composable
fun RowMark(glyph: Glyph, tone: Tone, top: Dp = 4.dp) {
    Box(Modifier.width(18.dp).padding(top = top), contentAlignment = Alignment.TopCenter) { GlyphMark(glyph, tone) }
}

/** A row that leads somewhere: the mark, the lines, a trailing value, the chevron. */
@Composable
fun NavigationRow(
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
    glyph: Glyph? = null,
    tone: Tone = Tone.neutral,
    minHeight: Dp = 60.dp,
    chevron: Boolean = true,
    trailing: @Composable (RowScope.() -> Unit)? = null,
    lines: @Composable ColumnScope.() -> Unit,
) {
    RowFrame(modifier.clickable(role = Role.Button, onClick = onClick), minHeight = minHeight) {
        if (glyph != null) RowMark(glyph, tone)
        Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(2.dp), content = lines)
        trailing?.invoke(this)
        if (chevron) Chevron(Modifier.padding(top = 2.dp))
    }
}

/** A row that states something and leads nowhere. */
@Composable
fun PlainRow(
    glyph: Glyph?,
    tone: Tone = Tone.neutral,
    modifier: Modifier = Modifier,
    minHeight: Dp = 60.dp,
    inset: Dp = LocalInset.current,
    trailing: @Composable (RowScope.() -> Unit)? = null,
    lines: @Composable ColumnScope.() -> Unit,
) {
    RowFrame(modifier, minHeight = minHeight, inset = inset) {
        if (glyph != null) RowMark(glyph, tone)
        Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(2.dp), content = lines)
        trailing?.invoke(this)
    }
}

/** A small outlined label in capitals with its mark: "◆ OFFLINE ONLY". */
@Composable
fun Chip(text: String, glyph: Glyph? = null, tone: Tone = Tone.neutral, modifier: Modifier = Modifier) {
    val color = if (tone == Tone.neutral) Palette.tertiary else tone.text
    Row(
        modifier
            .border(1.dp, color, RoundedCornerShape(4.dp))
            .padding(horizontal = 6.dp, vertical = 2.dp)
            .clearAndSetSemantics { contentDescription = glyph?.let { "$text, ${it.spoken}" } ?: text },
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(5.dp),
    ) {
        if (glyph != null) GlyphMark(glyph, tone, 9.dp)
        Text(text.uppercase(), style = Type.chip, color = color, maxLines = 1, softWrap = false)
    }
}

/** A state as its mark and its word, at the size a row's title line takes. */
@Composable
fun StateWord(glyph: Glyph, tone: Tone, text: String, modifier: Modifier = Modifier, style: TextStyle = Type.status, size: Dp = 11.dp) {
    GlyphLabel(glyph, tone, text, modifier, style, size)
}

/** A name and its value on one line, the value to the right. */
@Composable
fun FactRow(name: String, inset: Dp = LocalInset.current, value: @Composable () -> Unit) {
    Row(
        Modifier.fillMaxWidth().padding(horizontal = inset, vertical = 11.dp).semantics(mergeDescendants = true) {},
        horizontalArrangement = Arrangement.spacedBy(16.dp),
    ) {
        Text(name, Modifier.alignByBaseline(), style = Type.body, color = Palette.secondary)
        Box(Modifier.weight(1f).alignByBaseline(), contentAlignment = Alignment.TopEnd) { value() }
    }
    Hairline()
}

@Composable
fun FactRow(name: String, value: String, inset: Dp = LocalInset.current, color: Color = Palette.text, glyph: Glyph? = null, tone: Tone = Tone.neutral) {
    FactRow(name, inset) {
        Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
            if (glyph != null) GlyphMark(glyph, tone, 11.dp)
            CodeText(value, style = Type.body.copy(textAlign = TextAlign.End), color = color)
        }
    }
}

/** One sentence about the screen itself: stale, unread, or nothing to show. */
@Composable
fun Notice(glyph: Glyph, title: String, detail: String, tone: Tone = Tone.orange, modifier: Modifier = Modifier) {
    Column(modifier.semantics(mergeDescendants = true) {}) {
        Hairline()
        PlainRow(glyph, tone) {
            Text(title, style = Type.rowTitle)
            Text(detail, style = Type.detail)
        }
    }
}

/** A flat row that says a section holds nothing, with the mark that says whether that is good. */
@Composable
fun EmptyRow(text: String, glyph: Glyph = Glyph.check, tone: Tone = Tone.blue) {
    RowFrame(minHeight = 44.dp) {
        RowMark(glyph, tone, top = 3.dp)
        Text(text, style = Type.body, color = Palette.secondary)
    }
}

@Composable
fun LinkRow(title: String, onClick: () -> Unit) {
    Box(
        Modifier.fillMaxWidth().heightIn(min = 48.dp).clickable(role = Role.Button, onClick = onClick).padding(horizontal = LocalInset.current),
        contentAlignment = Alignment.CenterStart,
    ) { Text(title, style = Type.body, color = Palette.blueText) }
    Hairline()
}

// Buttons

/** The weights of button the renderings use. All are pills. */
enum class ButtonKind { primary, caution, tonal, outline, text }

@Composable
fun FleetButton(
    title: String,
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
    kind: ButtonKind = ButtonKind.tonal,
    icon: FleetIcon? = null,
    height: Dp = 44.dp,
    enabled: Boolean = true,
) {
    val content: @Composable RowScope.() -> Unit = {
        val tint = when (kind) {
            ButtonKind.primary, ButtonKind.caution -> Palette.canvas
            ButtonKind.tonal -> Palette.text
            else -> Palette.blueText
        }.let { if (enabled) it else it.copy(alpha = 0.45f) }
        if (icon != null) {
            FleetIconMark(icon, tint, 18.dp)
            Spacer(Modifier.width(8.dp))
        }
        Text(
            title, style = if (height >= 44.dp && kind != ButtonKind.primary && kind != ButtonKind.caution) Type.body.copy(fontWeight = androidx.compose.ui.text.font.FontWeight.Medium) else Type.button,
            color = tint, maxLines = 1, overflow = TextOverflow.Ellipsis,
        )
    }
    val sized = modifier.height(height).defaultMinSize(minWidth = 44.dp).testTag("control.$title")
    // Room inside the edge; a label that is centred in a wide button never reaches it.
    val padding = PaddingValues(horizontal = 16.dp)
    when (kind) {
        ButtonKind.primary, ButtonKind.caution, ButtonKind.tonal -> Button(
            onClick, sized, enabled, CircleShape,
            ButtonDefaults.buttonColors(
                containerColor = when (kind) {
                    ButtonKind.primary -> Palette.blue
                    ButtonKind.caution -> Palette.orange
                    else -> Palette.tonal
                },
                disabledContainerColor = Palette.tonal.copy(alpha = 0.5f),
            ),
            contentPadding = padding, content = content,
        )
        ButtonKind.outline -> OutlinedButton(
            onClick, sized, enabled, CircleShape, border = BorderStroke(1.dp, Palette.outline), contentPadding = padding, content = content,
        )
        ButtonKind.text -> TextButton(onClick, sized, enabled, CircleShape, contentPadding = padding, content = content)
    }
}

// Bars

/** Diagonal stripes: the fill for what is promised and not measured, and for what clears on its own. */
fun Modifier.hatch(color: Color): Modifier = clipToBounds().drawBehind {
    val step = 5.dp.toPx()
    val width = 3.dp.toPx() * 0.7071f
    var x = -size.height
    while (x < size.width + size.height) {
        drawLine(color, Offset(x, size.height), Offset(x + size.height, 0f), strokeWidth = width * 1.4142f)
        x += step * 1.4142f
    }
}

/**
 * The waiting jobs by class, one segment each: solid orange needs a person, hatched blue clears
 * on its own, grey only follows other jobs. The legend under it carries the words.
 */
@OptIn(ExperimentalLayoutApi::class)
@Composable
fun ClassBar(classes: List<Attention.ClassCount>, modifier: Modifier = Modifier) {
    Column(modifier) {
        Row(Modifier.fillMaxWidth().height(8.dp).clearAndSetSemantics {}, horizontalArrangement = Arrangement.spacedBy(2.dp)) {
            for (entry in classes.filter { it.count > 0 }) {
                val tone = Tone(entry.tone)
                Box(
                    Modifier.weight(entry.count.toFloat()).height(8.dp)
                        .then(if (tone == Tone.blue) Modifier.hatch(tone.mark) else Modifier.background(tone.mark)),
                )
            }
        }
        FlowRow(Modifier.padding(top = 8.dp), horizontalArrangement = Arrangement.spacedBy(14.dp)) {
            for (entry in classes) {
                Row(Modifier.semantics(mergeDescendants = true) {}, horizontalArrangement = Arrangement.spacedBy(4.dp)) {
                    Text("${entry.count}", style = Type.legend.mono, color = Palette.text)
                    Text(entry.label, style = Type.legend)
                }
            }
        }
    }
}

/** A square of a bar's fill beside its word. */
@Composable
fun Swatch(color: Color, hatched: Boolean = false) {
    Box(Modifier.width(9.dp).height(9.dp).then(if (hatched) Modifier.hatch(color) else Modifier.background(color)))
}
