import CoreGraphics

/// How the iPad's Fleet detail lays out for the width the split view leaves it (the window less the
/// system's sidebar, about 330 points while it is shown). The renderings are 1180 points wide, which
/// leaves 850; a Stage Manager or Split View window can leave far less.
///
/// Three columns need the host list (310), a first host column of at least 300 and the aside (232),
/// plus the two hairlines between them: 310 + 1 + 300 + 1 + 232 = 844. The list and the host in one
/// column need the list and a single column of at least 320, the narrowest the phone's screens are
/// drawn for: 310 + 1 + 320 = 631. Below that the list stands alone and a chosen host is pushed over
/// it, as on a phone.
public struct PadFleetLayout: Equatable, Sendable {
    public enum Mode: Equatable, Sendable {
        /// The host list alone; a host is pushed over it.
        case pushed
        /// The list with the chosen host's detail beside it.
        case beside
    }

    public let mode: Mode
    /// The list's width when beside.
    public let list: CGFloat
    /// The host detail's second column, or nil when its sections run in one column.
    public let aside: CGFloat?

    public static let narrowList: CGFloat = 310
    public static let narrowAside: CGFloat = 232
    /// The renderings' own widths, used when there is room for them (a hidden sidebar).
    public static let wideList: CGFloat = 341
    public static let wideAside: CGFloat = 251
    public static let hostColumn: CGFloat = 300
    public static let singleColumn: CGFloat = 320

    /// 631: the list and one host column.
    public static let besideMinimum = narrowList + 1 + singleColumn
    /// 844: the list, and a host in two columns.
    public static let twoColumnMinimum = narrowList + 1 + hostColumn + 1 + narrowAside
    /// 894: the renderings' widths.
    public static let renderedMinimum = wideList + 1 + hostColumn + 1 + wideAside

    public static func resolve(width: CGFloat) -> PadFleetLayout {
        if width >= renderedMinimum { return .init(mode: .beside, list: wideList, aside: wideAside) }
        if width >= twoColumnMinimum { return .init(mode: .beside, list: narrowList, aside: narrowAside) }
        if width >= besideMinimum { return .init(mode: .beside, list: narrowList, aside: nil) }
        return .init(mode: .pushed, list: narrowList, aside: nil)
    }
}
