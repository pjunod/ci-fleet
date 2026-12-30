import CIFleetKit
import SwiftUI

/// The renderings' type sizes in the system faces (SF, SF Mono), scaled with Dynamic Type.
enum TextStyle {
    case screenTitle, hostTitle, headline, figure, sheetTitle, lead, rowTitle, link, detail, caption, legend, chip, tab

    var size: CGFloat {
        switch self {
        case .screenTitle: 34
        case .hostTitle: 30
        case .headline: 22
        case .sheetTitle: 20
        case .lead: 17
        case .figure: 28
        case .rowTitle: 17
        case .link: 15
        case .detail: 14
        case .caption: 13
        case .legend: 12
        case .chip: 11
        case .tab: 10.5
        }
    }

    var relativeTo: Font.TextStyle {
        switch self {
        case .screenTitle, .hostTitle: .largeTitle
        case .headline: .title2
        case .sheetTitle, .lead: .title3
        case .figure: .title
        case .rowTitle: .body
        case .link: .subheadline
        case .detail: .subheadline
        case .caption: .footnote
        case .legend: .caption
        case .chip, .tab: .caption2
        }
    }
}

private struct FleetFont: ViewModifier {
    @ScaledMetric private var size: CGFloat
    private let weight: Font.Weight
    private let mono: Bool

    init(_ style: TextStyle, weight: Font.Weight, mono: Bool) {
        _size = ScaledMetric(wrappedValue: style.size, relativeTo: style.relativeTo)
        self.weight = weight
        self.mono = mono
    }

    func body(content: Content) -> some View {
        content.font(.system(size: size, weight: weight, design: mono ? .monospaced : .default))
    }
}

extension View {
    func fleetFont(_ style: TextStyle, weight: Font.Weight = .regular, mono: Bool = false) -> some View {
        modifier(FleetFont(style, weight: weight, mono: mono))
    }
}

/// A sentence from the collector with its backticked identifiers in the monospaced face.
struct CodeText: View {
    private let source: InlineCode
    private let weight: Font.Weight
    private let codeWeight: Font.Weight
    @ScaledMetric private var size: CGFloat

    /// - Parameter codeWeight: the identifiers' weight; a heading sets it to its own.
    init(_ text: String, style: TextStyle, weight: Font.Weight = .regular, codeWeight: Font.Weight = .regular) {
        source = InlineCode(text)
        self.weight = weight
        self.codeWeight = codeWeight
        _size = ScaledMetric(wrappedValue: style.size, relativeTo: style.relativeTo)
    }

    var body: some View {
        Text(attributed).accessibilityLabel(source.plain)
    }

    private var attributed: AttributedString {
        source.segments.reduce(into: AttributedString()) { line, segment in
            var run = AttributedString(segment.text)
            run.font = .system(size: size, weight: segment.isCode ? codeWeight : weight,
                               design: segment.isCode ? .monospaced : .default)
            line.append(run)
        }
    }
}
