package tv.plurx.cifleet.theme

import androidx.compose.ui.graphics.Color

/**
 * The renderings' palette (docs/mobile/renderings/source). iOS names the same tokens in
 * `Design/Palette.swift`. Three accents carry meaning, always with a shape and a word:
 * blue is working or informational, orange needs attention, violet is requested and unconfirmed.
 */
object Palette {
    val canvas = Color(0xFF10151E)
    val bar = Color(0xFF181E2A)
    val rule = Color(0xFF2A3344)

    /** A bar's empty track. */
    val track = Color(0xFF232B3B)

    /** The selected destination's pill and the selected filter chip. */
    val selected = Color(0xFF33406A)

    /** A tonal button's fill, and an outlined button's border. */
    val tonal = Color(0xFF2B3550)
    val outline = Color(0xFF3C4960)

    val text = Color(0xFFEEF1FA)
    val secondary = Color(0xFFABB6CA)
    val tertiary = Color(0xFF8F9CB5)

    val blue = Color(0xFF8D9EFF)
    val blueText = Color(0xFFB0BDFF)
    val orange = Color(0xFFE7AD66)
    val orangeText = Color(0xFFF3C78B)
    val violet = Color(0xFFBD9FEA)
    val violetText = Color(0xFFDEC9FF)

    /** What dims the screen under a sheet. */
    val scrim = Color(0x9E05080D)

    /** The snackbar: the one light surface, with its action in a blue that reads on it. */
    val inverse = Color(0xFFEEF1FA)
    val inverseAction = Color(0xFF3548BB)
}

/** A tone from the collector (`tone` in /api/attention) as its mark and text colours. */
enum class Tone(val mark: Color, val text: Color) {
    blue(Palette.blue, Palette.blueText),
    orange(Palette.orange, Palette.orangeText),
    violet(Palette.violet, Palette.violetText),
    neutral(Palette.tertiary, Palette.secondary);

    companion object {
        operator fun invoke(name: String?): Tone = entries.firstOrNull { it.name == name } ?: neutral
    }
}
