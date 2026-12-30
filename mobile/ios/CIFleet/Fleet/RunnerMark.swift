import CIFleetKit
import SwiftUI

extension RunnerState {
    var glyph: Glyph {
        switch self {
        case .drainRequested: .dashedRing
        case .drained: .pause
        case .offline: .slashed
        case .busy: .dot
        case .idle: .ring
        }
    }

    var tone: Tone {
        switch self {
        case .drainRequested: .violet
        case .drained, .offline: .neutral
        case .busy, .idle: .blue
        }
    }
}

extension Attention.HostState {
    /// The name shown: the collector's cloud host is the overflow pool, not a machine.
    var shown: String { cloud == true ? "\(name.uppercased()) overflow" : name }
}
