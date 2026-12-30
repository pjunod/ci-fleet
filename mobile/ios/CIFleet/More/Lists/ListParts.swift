import CIFleetKit
import SwiftUI

/// One line at the top of a list: what was read and how old it is.
struct ReadLine: View {
    let text: String

    var body: some View {
        Text(text)
            .fleetFont(.detail)
            .foregroundStyle(Palette.secondary)
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, 16)
            .padding(.vertical, 12)
    }
}

/// A name and a value in the monospaced face: counts, identifiers and durations.
struct Fact: View {
    let name: String
    let value: String
    var mono = true

    var body: some View {
        FactRow(name: name) { Text(value).fleetFont(.link, mono: mono) }
    }
}

/// A count as the collector sent it; a dash when it did not.
func count(_ value: Int?) -> String { value.map(String.init) ?? "–" }

/// An item row: a mark, a title, detail lines and a trailing figure.
struct ItemRow: View {
    var glyph: Glyph = .ring
    var tone: Tone = .neutral
    let title: String
    var mono = false
    var details: [String] = []
    var trailing: String?

    var body: some View {
        RowFrame {
            GlyphMark(glyph: glyph, tone: tone).frame(width: 18).padding(.top, 4)
            VStack(alignment: .leading, spacing: 2) {
                Text(title).fleetFont(.rowTitle, weight: .medium, mono: mono)
                ForEach(Array(details.enumerated()), id: \.offset) { _, line in
                    Text(line).fleetFont(.detail).foregroundStyle(Palette.secondary)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            if let trailing {
                Text(trailing).fleetFont(.detail, mono: true).foregroundStyle(Palette.secondary)
            }
        }
        .accessibilityElement(children: .combine)
    }
}
