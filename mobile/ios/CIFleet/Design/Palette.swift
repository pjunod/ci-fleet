import SwiftUI

/// The renderings' palette (docs/mobile/renderings/source). Android names the same tokens in
/// `theme/Palette.kt`. Three accents carry meaning, always with a shape and a word:
/// blue is working or informational, orange needs attention, violet is requested and unconfirmed.
enum Palette {
    static let canvas = Color(hex: 0x10151E)
    static let bar = Color(hex: 0x181E2A)
    static let rule = Color(hex: 0x2A3344)
    /// A bar's empty track and a segmented control's well.
    static let track = Color(hex: 0x232B3B)
    /// The selected segment.
    static let selected = Color(hex: 0x3D4963)
    /// A tonal button's fill, and an outlined button's border.
    static let tonal = Color(hex: 0x2B3550)
    static let outline = Color(hex: 0x3C4960)

    static let text = Color(hex: 0xEEF1FA)
    static let secondary = Color(hex: 0xABB6CA)
    static let tertiary = Color(hex: 0x8F9CB5)

    static let blue = Color(hex: 0x8D9EFF)
    static let blueText = Color(hex: 0xB0BDFF)
    static let orange = Color(hex: 0xE7AD66)
    static let orangeText = Color(hex: 0xF3C78B)
    static let violet = Color(hex: 0xBD9FEA)
    static let violetText = Color(hex: 0xDEC9FF)
}

/// A tone from the collector (`tone` in /api/attention) as its mark and text colours.
enum Tone: String {
    case blue, orange, violet, neutral

    init(_ name: String?) {
        self = name.flatMap(Tone.init(rawValue:)) ?? .neutral
    }

    var mark: Color {
        switch self {
        case .blue: Palette.blue
        case .orange: Palette.orange
        case .violet: Palette.violet
        case .neutral: Palette.tertiary
        }
    }

    var text: Color {
        switch self {
        case .blue: Palette.blueText
        case .orange: Palette.orangeText
        case .violet: Palette.violetText
        case .neutral: Palette.secondary
        }
    }
}

extension Color {
    init(hex: UInt32) {
        self.init(.sRGB, red: Double((hex >> 16) & 0xFF) / 255, green: Double((hex >> 8) & 0xFF) / 255,
                  blue: Double(hex & 0xFF) / 255, opacity: 1)
    }
}
