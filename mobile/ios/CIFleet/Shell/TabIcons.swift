import CIFleetKit
import SwiftUI

/// The renderings' tab icons, drawn from their 24-unit paths so both platforms carry the same marks.
struct TabIcon: View {
    let destination: Destination
    let selected: Bool

    var body: some View {
        Canvas { context, bounds in
            let unit = bounds.width / 24
            let shading = GraphicsContext.Shading.color(selected ? Palette.blueText : Palette.tertiary)
            let style = StrokeStyle(lineWidth: (selected ? 2 : 1.7) * unit, lineCap: .round, lineJoin: .round)
            func point(_ x: CGFloat, _ y: CGFloat) -> CGPoint { CGPoint(x: x * unit, y: y * unit) }
            func line(_ points: [(CGFloat, CGFloat)]) -> Path {
                var path = Path()
                path.addLines(points.map { point($0.0, $0.1) })
                return path
            }
            func circle(_ x: CGFloat, _ y: CGFloat, _ radius: CGFloat) -> Path {
                Path(ellipseIn: CGRect(x: (x - radius) * unit, y: (y - radius) * unit,
                                       width: 2 * radius * unit, height: 2 * radius * unit))
            }
            switch destination {
            case .now:
                context.stroke(line([(3, 12), (7, 12), (9.5, 5), (13.5, 19), (16, 12), (21, 12)]), with: shading, style: style)
            case .fleet:
                for top in [4.0, 14.0] {
                    let box = CGRect(x: 3 * unit, y: top * unit, width: 18 * unit, height: 6 * unit)
                    context.stroke(Path(roundedRect: box, cornerRadius: 1.5 * unit), with: shading, style: style)
                    context.stroke(line([(7, top + 3), (7.01, top + 3)]), with: shading, style: style)
                }
            case .jobs:
                for y in [6.0, 12.0, 18.0] {
                    context.stroke(line([(8, y), (20, y)]), with: shading, style: style)
                    context.stroke(line([(4, y), (4.01, y)]), with: shading, style: style)
                }
            case .coordination:
                for (x, y) in [(6.0, 6.0), (18.0, 6.0), (12.0, 18.0)] {
                    context.stroke(circle(x, y, 2.5), with: shading, style: style)
                }
                var links = Path()
                links.move(to: point(6, 8.5))
                links.addLine(to: point(6, 10.5))
                links.addArc(tangent1End: point(6, 13.5), tangent2End: point(9, 13.5), radius: 3 * unit)
                links.addLine(to: point(15, 13.5))
                links.addArc(tangent1End: point(18, 13.5), tangent2End: point(18, 10.5), radius: 3 * unit)
                links.addLine(to: point(18, 8.5))
                links.move(to: point(12, 13.5))
                links.addLine(to: point(12, 15.5))
                context.stroke(links, with: shading, style: style)
            case .more:
                for x in [5.0, 12.0, 19.0] {
                    context.stroke(circle(x, 12, 1.4), with: shading, style: style)
                }
            }
        }
        .frame(width: 24, height: 24)
        .accessibilityHidden(true)
    }
}
