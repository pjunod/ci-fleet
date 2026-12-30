import CIFleetKit
import SwiftUI

/// A waiting job: its name and class, where it is from and why it waits, how long, and the way to
/// the screen that explains it.
struct JobRow: View {
    @Environment(Navigator.self) private var navigator
    let job: Attention.Job
    let now: Int?

    var body: some View {
        Button {
            navigator.push(.job(job.jobID))
        } label: {
            row.contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }

    private var row: some View {
        RowFrame(minHeight: 64) {
            VStack(alignment: .leading, spacing: 2) {
                ViewThatFits(in: .horizontal) {
                    HStack(spacing: 10) { name; chip }
                    VStack(alignment: .leading, spacing: 4) { name; chip }
                }
                Text(line).fleetFont(.detail).foregroundStyle(Palette.secondary)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            if let now, let since = job.since {
                Text(Span.text(now - since)).fleetFont(.detail, mono: true).foregroundStyle(Palette.secondary)
                    .padding(.top, 2)
            }
            Chevron()
        }
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier("now.job")
    }

    private var name: some View {
        Text(job.name).fleetFont(.rowTitle, mono: true).lineLimit(1)
    }

    private var chip: some View {
        Chip(text: job.label ?? job.kind, glyph: Glyph(job.glyph), tone: Tone(job.tone))
    }

    private var line: String {
        [[job.repo, job.pr].compactMap(\.self).joined(separator: " "), job.why ?? ""]
            .filter { !$0.isEmpty }.joined(separator: " · ")
    }
}
