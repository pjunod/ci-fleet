import Foundation

/// `GET /api/actions/<id>/watched`: one action as the lock screen words it now (cifleet/attention.py
/// `watched`). The app follows its own Live Activity with it while it is open; ci-fleet-notifier
/// pushes the same words when it is not.
public struct WatchedAction: Codable, Equatable, Sendable {
    public var actionID: String?
    /// `in_flight`, `confirmed` or `ended`.
    public var phase: String
    public var title: String?
    public var body: String?
    public var activity: ActionActivityAttributes.ContentState

    enum CodingKeys: String, CodingKey {
        case phase, title, body, activity
        case actionID = "action_id"
    }
}
