import SwiftUI

/// The status marks. A state is always a shape and a word; colour repeats it and never carries it
/// alone. The names are the ones /api/attention sends (`glyph`), plus the two only the app draws.
enum Glyph: String {
    /// Working, live.
    case dot
    /// Present, nothing to do: queued or busy.
    case ring
    /// Requested and not confirmed.
    case dashedRing = "dashed_ring"
    /// Needs a person; work is held.
    case diamond
    /// A warning: something is not reporting or not as declared.
    case triangle
    /// Held by something else, or paused.
    case pause
    /// Confirmed.
    case check
    /// Offline: present and not working.
    case slashed
    /// Follows other work: a row that waits behind something, or has nothing to mark.
    case dash

    init(_ name: String?) {
        self = name.flatMap(Glyph.init(rawValue:)) ?? .ring
    }

    /// What the shape says, for VoiceOver.
    var spoken: String {
        switch self {
        case .dot: "live"
        case .ring: "waiting"
        case .dashedRing: "requested, not confirmed"
        case .diamond: "needs attention"
        case .triangle: "warning"
        case .pause: "held"
        case .check: "confirmed"
        case .slashed: "offline"
        case .dash: "follows other work"
        }
    }
}

/// One mark, drawn on the renderings' 16-unit grid.
struct GlyphMark: View {
    let glyph: Glyph
    let tone: Tone
    var size: CGFloat = 14

    var body: some View {
        Canvas { context, bounds in
            let unit = bounds.width / 16
            let stroke = StrokeStyle(lineWidth: 2 * unit, lineJoin: .round)
            func point(_ x: CGFloat, _ y: CGFloat) -> CGPoint { CGPoint(x: x * unit, y: y * unit) }
            func circle(_ radius: CGFloat) -> Path {
                Path(ellipseIn: CGRect(x: (8 - radius) * unit, y: (8 - radius) * unit,
                                       width: 2 * radius * unit, height: 2 * radius * unit))
            }
            let color = GraphicsContext.Shading.color(tone.mark)
            switch glyph {
            case .dot:
                context.fill(circle(6), with: color)
            case .ring:
                context.stroke(circle(5.5), with: color, style: stroke)
            case .dashedRing:
                context.stroke(circle(5.5), with: color,
                               style: StrokeStyle(lineWidth: 2 * unit, dash: [3 * unit, 2.6 * unit]))
            case .diamond:
                var path = Path()
                path.addLines([point(8, 0.8), point(15.2, 8), point(8, 15.2), point(0.8, 8)])
                path.closeSubpath()
                context.fill(path, with: color)
            case .triangle:
                var path = Path()
                path.addLines([point(8, 2.2), point(14.3, 13.5), point(1.7, 13.5)])
                path.closeSubpath()
                context.stroke(path, with: color, style: stroke)
            case .pause:
                context.fill(Path(CGRect(x: 3.5 * unit, y: 2.5 * unit, width: 3 * unit, height: 11 * unit)), with: color)
                context.fill(Path(CGRect(x: 9.5 * unit, y: 2.5 * unit, width: 3 * unit, height: 11 * unit)), with: color)
            case .slashed:
                context.stroke(circle(5.5), with: color, style: stroke)
                var path = Path()
                path.addLines([point(4.4, 11.6), point(11.6, 4.4)])
                context.stroke(path, with: color, style: stroke)
            case .dash:
                var path = Path()
                path.addLines([point(4, 8), point(12, 8)])
                context.stroke(path, with: .color(Palette.tertiary), style: StrokeStyle(lineWidth: 2 * unit, lineCap: .round))
            case .check:
                var path = Path()
                path.addLines([point(2.5, 8.5), point(6.5, 12.5), point(13.5, 4)])
                context.stroke(path, with: color, style: StrokeStyle(lineWidth: 2 * unit, lineCap: .round, lineJoin: .round))
            }
        }
        .frame(width: size, height: size)
        .accessibilityHidden(true)
    }
}

/// A mark with its word: "● collector live", "△ agents 5 of 6".
struct GlyphLabel: View {
    let glyph: Glyph
    let tone: Tone
    let text: String

    var body: some View {
        HStack(spacing: 6) {
            GlyphMark(glyph: glyph, tone: tone, size: 11)
            Text(text).fleetFont(.caption, weight: .medium).foregroundStyle(tone.text)
        }
        .fixedSize()
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("\(text), \(glyph.spoken)")
    }
}
