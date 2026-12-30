import ActivityKit
import CIFleetKit
import SwiftUI
import WidgetKit

@main
struct CIFleetActivityBundle: WidgetBundle {
    var body: some Widget {
        ActionLiveActivity()
    }
}

/// The Live Activity for one control in flight (png/IOSLockScreen.png): what was asked, that it is
/// requested and not confirmed, and the job the runner is still busy with. It shows what the
/// collector last said and counts time itself; it never says an action is done on its own.
struct ActionLiveActivity: Widget {
    var body: some WidgetConfiguration {
        ActivityConfiguration(for: ActionActivityAttributes.self) { context in
            LockScreenActivity(state: context.state, stale: context.isStale)
                .widgetURL(context.attributes.link)
                .activityBackgroundTint(Palette.bar)
                .activitySystemActionForegroundColor(Palette.text)
        } dynamicIsland: { context in
            let mark = ActivityMark(state: context.state)
            return DynamicIsland {
                DynamicIslandExpandedRegion(.leading) {
                    GlyphMark(glyph: mark.glyph, tone: mark.tone, size: 22).padding(.leading, 4)
                }
                DynamicIslandExpandedRegion(.center) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(context.state.title).font(.system(size: 16, weight: .semibold)).lineLimit(1)
                        Text(context.state.state).font(.system(size: 13)).foregroundStyle(mark.tone.text).lineLimit(1)
                    }
                }
                DynamicIslandExpandedRegion(.bottom) {
                    JobProgress(state: context.state, stale: context.isStale)
                }
            } compactLeading: {
                GlyphMark(glyph: mark.glyph, tone: mark.tone, size: 16)
            } compactTrailing: {
                Text(context.attributes.shortID).font(.system(size: 12, design: .monospaced)).foregroundStyle(mark.tone.text)
            } minimal: {
                GlyphMark(glyph: mark.glyph, tone: mark.tone, size: 16)
            }
            .widgetURL(context.attributes.link)
            .keylineTint(mark.tone.mark)
        }
    }
}

/// The mark and tone for the three phases: requested and unconfirmed, confirmed, ended otherwise.
struct ActivityMark {
    let glyph: Glyph
    let tone: Tone

    init(state: ActionActivityAttributes.ContentState) {
        (glyph, tone) = state.isConfirmed ? (.check, .blue) : state.isFinal ? (.triangle, .orange) : (.dashedRing, .violet)
    }
}

struct LockScreenActivity: View {
    let state: ActionActivityAttributes.ContentState
    let stale: Bool

    var body: some View {
        let mark = ActivityMark(state: state)
        VStack(alignment: .leading, spacing: 12) {
            HStack(alignment: .firstTextBaseline) {
                Text("ci-fleet_").font(.system(size: 14, weight: .semibold, design: .monospaced))
                // A counting text takes all the width it is offered, so it is told which end to sit at.
                age.font(.system(size: 14)).foregroundStyle(Palette.secondary)
                    .multilineTextAlignment(.trailing).frame(maxWidth: .infinity, alignment: .trailing)
            }
            HStack(alignment: .center, spacing: 14) {
                GlyphMark(glyph: mark.glyph, tone: mark.tone, size: 24)
                VStack(alignment: .leading, spacing: 2) {
                    Text(state.title).font(.system(size: 18, weight: .semibold)).lineLimit(1).minimumScaleFactor(0.8)
                    Text(state.state).font(.system(size: 15)).foregroundStyle(mark.tone.text).lineLimit(1).minimumScaleFactor(0.8)
                }
            }
            .accessibilityElement(children: .combine)
            .accessibilityLabel("\(state.title). \(state.state)")
            JobProgress(state: state, stale: stale)
        }
        .foregroundStyle(Palette.text)
        .padding(.horizontal, 18)
        .padding(.vertical, 16)
    }

    /// "Live · 2 min", counted by the system from when the control was requested.
    private var age: Text {
        guard !state.isFinal else { return Text("Ended") }
        guard let requested = state.requested else { return Text("Live") }
        return Text("Live · ") + CountedTime.since(requested)
    }
}

/// A time the system keeps counting on the lock screen without the app running, in the short unit
/// form ("2 min", "1 hr, 5 min"). `Text(.currentDate, format: .offset(to:))` has no width option and
/// spells units out; a `TimeDataSource` range read with `Date.ComponentsFormatStyle` is as
/// self-updating and takes `.abbreviated`.
enum CountedTime {
    private static let fields: Set<Date.ComponentsFormatStyle.Field> = [.hour, .minute]

    /// Time elapsed since `date`.
    static func since(_ date: Date) -> Text {
        Text(.dateRange(startingAt: date), format: .components(style: .abbreviated, fields: fields))
    }

    /// Time left until `date`.
    static func until(_ date: Date) -> Text {
        Text(.dateRange(endingAt: date), format: .components(style: .abbreviated, fields: fields))
    }
}

/// "heavy-test running 11 min · p50 ends in about 6 min" over its bar: the job a drain waits for.
/// The times count on their own; once the job is past its usual time the activity is stale, and
/// the line stops promising an end.
struct JobProgress: View {
    let state: ActionActivityAttributes.ContentState
    let stale: Bool

    var body: some View {
        if !state.isFinal, let job = state.job {
            VStack(spacing: 8) {
                // The system counts these itself ("11 min"); the line may shrink a little to hold both halves.
                HStack(alignment: .firstTextBaseline, spacing: 6) {
                    (Text("\(job.name) running ") + CountedTime.since(job.started))
                        .lineLimit(1).minimumScaleFactor(0.7)
                    Spacer(minLength: 2)
                    if let end = job.usualEnd {
                        if stale || end <= .now {
                            Text("past its usual time (p50)").lineLimit(1).minimumScaleFactor(0.7)
                        } else {
                            (Text("p50 ends in about ") + CountedTime.until(end)).lineLimit(1).minimumScaleFactor(0.7)
                                .multilineTextAlignment(.trailing)
                        }
                    }
                }
                .font(.system(size: 13))
                .foregroundStyle(Palette.secondary)
                if let end = job.usualEnd, end > job.started {
                    ProgressView(timerInterval: job.started...end, countsDown: false, label: { EmptyView() },
                                 currentValueLabel: { EmptyView() })
                        .progressViewStyle(.linear)
                        .tint(Palette.violet)
                        .accessibilityHidden(true)
                }
            }
        }
    }
}
