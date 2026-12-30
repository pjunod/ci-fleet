import CIFleetKit
import SwiftUI

/// The renderings' tab bar: flat, a hairline above, a count on the destinations that hold
/// something for a person. The count is orange with dark figures, never red.
struct TabBar: View {
    @Binding var selection: Destination
    let badges: [Destination: Int]

    var body: some View {
        VStack(spacing: 0) {
            Hairline()
            HStack(spacing: 0) {
                ForEach(Destination.allCases) { destination in
                    Button {
                        selection = destination
                    } label: {
                        item(destination)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel(label(destination))
                    .accessibilityAddTraits(selection == destination ? [.isSelected] : [])
                    .accessibilityIdentifier("tab.\(destination.rawValue)")
                }
            }
            .padding(.horizontal, 4)
        }
        .background(Palette.bar.ignoresSafeArea(edges: .bottom))
        .accessibilityElement(children: .contain)
        .accessibilityAddTraits(.isTabBar)
    }

    private func item(_ destination: Destination) -> some View {
        let selected = selection == destination
        return VStack(spacing: 3) {
            TabIcon(destination: destination, selected: selected)
                .overlay(alignment: .topLeading) {
                    if let count = badges[destination], count > 0 {
                        Text("\(count)")
                            .font(.system(size: 12, weight: .bold))
                            .foregroundStyle(Palette.canvas)
                            .padding(.horizontal, 5)
                            .frame(minWidth: 18, minHeight: 18)
                            .background(Palette.orange, in: Capsule())
                            .offset(x: 18, y: -6)
                    }
                }
            Text(destination.title)
                .fleetFont(.tab, weight: .medium)
                .foregroundStyle(selected ? Palette.blueText : Palette.tertiary)
                .lineLimit(1)
                .fixedSize()
        }
        .padding(.top, 8)
        .frame(maxWidth: .infinity, minHeight: 50, alignment: .top)
        .contentShape(Rectangle())
    }

    private func label(_ destination: Destination) -> String {
        guard let count = badges[destination], count > 0 else { return destination.title }
        return "\(destination.title), \(count) waiting for you"
    }
}
