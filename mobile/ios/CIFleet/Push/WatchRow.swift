import CIFleetKit
import SwiftUI

/// "Tell me when it is confirmed" (png/IOSInFlight.png): a Live Activity on the lock screen while the
/// action is in flight, then one notification when the collector confirms it or it ends.
struct WatchRow: View {
    @Environment(PushCenter.self) private var push
    let actionID: String
    let fleet: Fleet
    /// Whether the action is still in flight: one that has ended has nothing left to tell.
    let open: Bool
    @State private var working = false

    var body: some View {
        let watching = push.isWatching(actionID)
        Button {
            guard !working else { return }
            working = true
            Task {
                let offset = fleet.attention.collectorNow(at: .now).map { Int(Date.now.timeIntervalSince1970) - $0 } ?? 0
                if watching {
                    await push.unwatch(actionID)
                } else {
                    await push.watch(actionID, fleet: fleet, offset: offset)
                }
                working = false
            }
        } label: {
            RowFrame {
                GlyphMark(glyph: watching ? .dashedRing : .ring, tone: watching ? .violet : .neutral).frame(width: 18).padding(.top, 4)
                VStack(alignment: .leading, spacing: 2) {
                    Text("Tell me when it is confirmed").fleetFont(.rowTitle, weight: .medium)
                    Text(detail(watching)).fleetFont(.detail)
                        .foregroundStyle(push.notes[actionID] == nil ? Palette.secondary : Palette.orangeText)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                Image(systemName: watching ? "checkmark.square.fill" : "square").font(.system(size: 22))
                    .foregroundStyle(watching ? Palette.blue : Palette.outline).padding(.top, 2)
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityElement(children: .combine)
        .accessibilityAddTraits(watching ? [.isSelected] : [])
        .accessibilityIdentifier("action.watch")
    }

    private func detail(_ watching: Bool) -> String {
        if let note = push.notes[actionID] { return note }
        if !open, !watching { return "It has ended; there is nothing left to wait for." }
        return "Live Activity on the lock screen, then one notification"
    }
}
