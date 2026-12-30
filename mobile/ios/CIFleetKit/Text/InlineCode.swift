import Foundation

/// A sentence from the collector, split at its backticks: identifiers the collector wraps in
/// backticks are set in a monospaced face. That is the only markup the attention model uses.
public struct InlineCode: Equatable, Sendable {
    public struct Segment: Equatable, Sendable {
        public var text: String
        public var isCode: Bool

        public init(_ text: String, isCode: Bool = false) {
            self.text = text
            self.isCode = isCode
        }
    }

    public var segments: [Segment]

    public init(_ source: String) {
        let parts = source.split(separator: "`", omittingEmptySubsequences: false)
        // An unpaired backtick is text, not the start of a span that swallows the rest.
        guard parts.count % 2 == 1 else {
            segments = [Segment(source)]
            return
        }
        segments = parts.enumerated().compactMap { index, part in
            part.isEmpty ? nil : Segment(String(part), isCode: index % 2 == 1)
        }
    }

    /// The sentence without markup, for VoiceOver and anywhere a face cannot change.
    public var plain: String { segments.map(\.text).joined() }
}
