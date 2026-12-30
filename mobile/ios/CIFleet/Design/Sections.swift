import SwiftUI

/// Sections are flat: a small caps heading over a hairline, rows divided by hairlines. No cards.
struct Hairline: View {
    var body: some View {
        Rectangle().fill(Palette.rule).frame(height: 1).accessibilityHidden(true)
    }
}

struct SectionHeading: View {
    let title: String
    var trailing: String?

    var body: some View {
        VStack(spacing: 0) {
            HStack(alignment: .firstTextBaseline, spacing: 12) {
                Text(title.uppercased())
                    .fleetFont(.caption, weight: .semibold)
                    .tracking(0.78)
                    .accessibilityAddTraits(.isHeader)
                    .accessibilityLabel(title)
                Spacer(minLength: 0)
                if let trailing {
                    Text(trailing).fleetFont(.caption)
                }
            }
            .foregroundStyle(Palette.tertiary)
            .padding(.horizontal, 16)
            .padding(.top, 22)
            .padding(.bottom, 8)
            Hairline()
        }
    }
}

struct Chevron: View {
    var body: some View {
        Image(systemName: "chevron.right")
            .font(.system(size: 13, weight: .medium))
            .foregroundStyle(Palette.tertiary)
            .frame(width: 16, height: 22)
            .accessibilityHidden(true)
    }
}

/// A row's frame: content over a hairline, at least a touch target tall.
struct RowFrame<Content: View>: View {
    var minHeight: CGFloat = 60
    @ViewBuilder var content: Content

    var body: some View {
        VStack(spacing: 0) {
            HStack(alignment: .top, spacing: 12) { content }
                .padding(.horizontal, 16)
                .padding(.vertical, 10)
                .frame(maxWidth: .infinity, minHeight: minHeight - 1, alignment: .topLeading)
            Hairline()
        }
    }
}
