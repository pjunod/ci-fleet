package tv.plurx.cifleet.theme

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.size
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.PathEffect
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.StrokeJoin
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp

/**
 * The status marks. A state is always a shape and a word; colour repeats it and never carries it
 * alone. The names are the ones /api/attention sends (`glyph`), plus the ones only the app draws.
 */
enum class Glyph(val raw: String, /** What the shape says, for TalkBack. */ val spoken: String) {
    /** Working, live. */
    dot("dot", "live"),

    /** Present, nothing to do: queued or busy. */
    ring("ring", "waiting"),

    /** Requested and not confirmed. */
    dashedRing("dashed_ring", "requested, not confirmed"),

    /** Needs a person; work is held. */
    diamond("diamond", "needs attention"),

    /** A warning: something is not reporting or not as declared. */
    triangle("triangle", "warning"),

    /** Held by something else, or paused. */
    pause("pause", "held"),

    /** Confirmed. */
    check("check", "confirmed"),

    /** Offline: present and not working. */
    slashed("slashed", "offline"),

    /** Only follows other work: nothing to do. */
    dash("dash", "follows other work");

    companion object {
        operator fun invoke(name: String?): Glyph = entries.firstOrNull { it.raw == name } ?: ring
    }
}

/** One mark, drawn on the renderings' 16-unit grid. */
@Composable
fun GlyphMark(glyph: Glyph, tone: Tone, size: Dp = 14.dp, modifier: Modifier = Modifier) {
    Canvas(modifier.size(size)) {
        val unit = this.size.width / 16f
        val color = tone.mark
        val stroke = Stroke(width = 2 * unit, join = StrokeJoin.Round)
        fun point(x: Float, y: Float) = Offset(x * unit, y * unit)
        fun lines(points: List<Offset>, close: Boolean = false) = Path().apply {
            moveTo(points[0].x, points[0].y)
            points.drop(1).forEach { lineTo(it.x, it.y) }
            if (close) close()
        }
        when (glyph) {
            Glyph.dot -> drawCircle(color, radius = 6 * unit)
            Glyph.ring -> drawCircle(color, radius = 5.5f * unit, style = stroke)
            Glyph.dashedRing -> drawCircle(
                color, radius = 5.5f * unit,
                style = Stroke(width = 2 * unit, pathEffect = PathEffect.dashPathEffect(floatArrayOf(3 * unit, 2.6f * unit))),
            )
            Glyph.diamond -> drawPath(lines(listOf(point(8f, 0.8f), point(15.2f, 8f), point(8f, 15.2f), point(0.8f, 8f)), close = true), color)
            Glyph.triangle -> drawPath(lines(listOf(point(8f, 2.2f), point(14.3f, 13.5f), point(1.7f, 13.5f)), close = true), color, style = stroke)
            Glyph.pause -> {
                drawRect(color, point(3f, 2.5f), Size(3.6f * unit, 11 * unit))
                drawRect(color, point(9.4f, 2.5f), Size(3.6f * unit, 11 * unit))
            }
            Glyph.slashed -> {
                drawCircle(color, radius = 5.5f * unit, style = stroke)
                drawLine(color, point(4.4f, 11.6f), point(11.6f, 4.4f), strokeWidth = 2 * unit)
            }
            Glyph.check -> drawPath(
                lines(listOf(point(2.5f, 8.5f), point(6f, 12f), point(13.5f, 4f))), color,
                style = Stroke(width = 2.2f * unit, cap = StrokeCap.Round, join = StrokeJoin.Round),
            )
            Glyph.dash -> drawLine(Palette.outline, point(4f, 8f), point(12f, 8f), strokeWidth = 2 * unit, cap = StrokeCap.Round)
        }
    }
}

/** A mark with its word: "● collector live", "△ agents 5 of 6". */
@Composable
fun GlyphLabel(
    glyph: Glyph,
    tone: Tone,
    text: String,
    modifier: Modifier = Modifier,
    style: TextStyle = Type.status,
    size: Dp = 11.dp,
) {
    Row(
        modifier.clearAndSetSemantics { contentDescription = "$text, ${glyph.spoken}" },
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(6.dp),
    ) {
        GlyphMark(glyph, tone, size)
        Text(text, style = style, color = tone.text, maxLines = 1, softWrap = false)
    }
}
